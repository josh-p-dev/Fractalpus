"""Behavioral tests for scripts/run_live_metabolic_hunt.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.smartscripts.dag import DagPlan, lift_plan  # noqa: E402

SCRIPT_PATH = REPO_ROOT / "scripts" / "run_live_metabolic_hunt.py"
_MODULE_NAME = "_test_loaded_run_live_metabolic_hunt"


def _load_hunt_module() -> ModuleType:
    existing = sys.modules.get(_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_MODULE_NAME, None)
        raise
    return module


def test_module_constants_and_error_hierarchy() -> None:
    mod = _load_hunt_module()

    assert mod.SCHEMA_VERSION == "live_metabolic_hunt.v1"
    assert mod.PORTAL_SCHEMA_VERSION == "smartscript.v2"
    assert mod.DEFAULT_QUERIES
    assert all(isinstance(q, str) and q.strip() for q in mod.DEFAULT_QUERIES)
    assert issubclass(mod.TierBViolationError, ValueError)

    forbidden = set(mod.FORBIDDEN_GH_SUBCOMMANDS)
    for pair in (
        ("pr", "create"),
        ("repo", "fork"),
        ("pr", "merge"),
        ("issue", "comment"),
    ):
        assert pair in forbidden


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bounty: $500 for fixing parser edge case", 500.0),
        ("Reward $1,250 on merge", 1250.0),
        ("Paid issue ($1,250.50)", 1250.5),
        ("USD 750 bounty", 750.0),
        ("500 USD reward", 500.0),
        ("/bounty $300", 300.0),
        ("Free issue $0", None),
        ("", None),
        ("No compensation mentioned", None),
    ],
)
def test_parse_bounty_usd(text: str, expected: float | None) -> None:
    mod = _load_hunt_module()
    assert mod.parse_bounty_usd(text) == expected


@pytest.mark.parametrize(
    ("text", "labels", "expected"),
    [
        ("Sponsored via Algora /bounty $400", (), "algora"),
        ("Check polar.sh pledge", ("help wanted",), "polar"),
        ("Reward posted on opire", (), "opire"),
        ("Fix crash", ("algora",), "algora"),
        ("Fix crash", ("polar",), "polar"),
        ("Fix crash", ("opire",), "opire"),
    ],
)
def test_detect_bounty_platform(text: str, labels: tuple[str, ...], expected: str) -> None:
    mod = _load_hunt_module()
    assert mod.detect_bounty_platform(text, labels) == expected


def test_compute_net_ev_usd_and_clamping() -> None:
    mod = _load_hunt_module()

    assert mod.compute_net_ev_usd(500.0, 0.8, 12.5) == pytest.approx(387.5)
    assert mod.compute_net_ev_usd(400.0, 1.5, 0.0) == pytest.approx(400.0)
    assert mod.compute_net_ev_usd(400.0, -0.2, 5.0) == pytest.approx(-5.0)
    assert mod.compute_net_ev_usd(200.0, 0.5, -10.0) == pytest.approx(100.0)


def test_rank_and_filter_candidates_ev_sort_tiebreak_and_filters() -> None:
    mod = _load_hunt_module()

    raw: list[dict[str, Any]] = [
        {
            "repo": "acme/alpha",
            "issue_number": 10,
            "issue_url": "https://github.com/acme/alpha/issues/10",
            "title": "Low EV high competition",
            "bounty_usd": 300.0,
            "solvability": 0.4,
            "token_cost_usd": 20.0,
            "open_competing_prs": 4,
            "platform": "algora",
        },
        {
            "repo": "acme/beta",
            "issue_number": 21,
            "issue_url": "https://github.com/acme/beta/issues/21",
            "title": "Tie loser more PRs",
            "bounty_usd": 500.0,
            "solvability": 0.6,
            "token_cost_usd": 0.0,
            "open_competing_prs": 2,
            "platform": "polar",
        },
        {
            "repo": "acme/gamma",
            "issue_number": 32,
            "issue_url": "https://github.com/acme/gamma/issues/32",
            "title": "Tie winner fewer PRs",
            "bounty_usd": 500.0,
            "solvability": 0.6,
            "token_cost_usd": 0.0,
            "open_competing_prs": 0,
            "platform": "opire",
        },
        {
            "repo": "acme/delta",
            "issue_number": 43,
            "issue_url": "https://github.com/acme/delta/issues/43",
            "title": "Top EV candidate",
            "bounty_usd": 1000.0,
            "solvability": 0.75,
            "token_cost_usd": 10.0,
            "open_competing_prs": 1,
            "platform": "algora",
        },
    ]

    ranked_all = mod.rank_and_filter_candidates(raw)
    assert len(ranked_all) == len(raw)
    assert ranked_all[0]["issue_url"].endswith("/43")
    assert ranked_all[0]["net_ev_usd"] == pytest.approx(740.0)
    assert ranked_all[1]["issue_url"].endswith("/32")
    assert ranked_all[2]["issue_url"].endswith("/21")
    assert ranked_all[-1]["issue_url"].endswith("/10")

    ev_values = [item["net_ev_usd"] for item in ranked_all]
    assert ev_values == sorted(ev_values, reverse=True)

    filtered = mod.rank_and_filter_candidates(raw, max_competing_prs=1)
    assert filtered
    assert len(filtered) < len(ranked_all)
    assert all(item["open_competing_prs"] <= 1 for item in filtered)

    limited = mod.rank_and_filter_candidates(raw, top=1)
    assert limited
    assert len(limited) <= 1
    assert limited[0]["issue_url"] == ranked_all[0]["issue_url"]


@pytest.mark.parametrize(
    "argv",
    [
        ["gh", "search", "issues", "bounty"],
        ["gh", "api", "repos/org/repo/pulls"],
        ["gh", "api", "-X", "GET", "repos/org/repo/issues"],
        ["gh", "api", "-i", "-XGET", "repos/o/r"],
        ["gh", "api", "--method=GET", "repos/o/r"],
        ["gh", "issue", "view", "42", "--repo", "org/repo"],
        ["gh", "pr", "list", "--repo", "org/repo"],
    ],
)
def test_assert_read_only_gh_command_allows_reads(argv: list[str]) -> None:
    mod = _load_hunt_module()
    mod.assert_read_only_gh_command(argv)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["git", "push", "origin", "main"],
        ["gh", "pr", "create", "--title", "fix"],
        ["gh", "repo", "fork", "org/repo"],
        ["gh", "issue", "comment", "12", "--body", "hi"],
        ["gh", "pr", "merge", "99"],
        ["gh", "api", "-X", "POST", "repos/org/repo/issues"],
        ["gh", "api", "-XPOST", "repos/o/r"],
        ["gh", "api", "-iXPOST", "repos/o/r"],
        ["gh", "api", "-sXDELETE", "repos/o/r"],
        ["gh", "api", "--method=POST", "repos/o/r"],
        ["gh", "api", "--method=DELETE", "repos/org/repo/issues/1"],
        ["gh", "api", "-f", "body=hi", "repos/org/repo/issues/1/comments"],
        ["gh", "api", "-ifbody=hi", "repos/o/r/issues"],
        ["gh", "api", "-iFbody=hi", "repos/o/r/issues"],
        ["gh", "api", "--field", "title=hi", "repos/org/repo/issues"],
        ["gh", "api", "--raw-field", "body=hi", "repos/org/repo/issues"],
        ["gh", "api", "--input", "payload.json", "repos/org/repo/issues"],
        ["gh", "api", "--input=payload.json", "repos/o/r"],
    ],
)
def test_assert_read_only_gh_command_blocks_mutations(argv: list[str]) -> None:
    mod = _load_hunt_module()
    with pytest.raises(mod.TierBViolationError):
        mod.assert_read_only_gh_command(argv)


def test_build_sanitized_subprocess_env_strips_secrets_and_preserves_toolchain() -> None:
    mod = _load_hunt_module()

    secret_val = "fake_" + "secret_" + "value"
    caller_env = {
        "PATH": "/usr/bin:/bin",
        "SYSTEMROOT": "/system",
        "TEMP": "/tmp",
        "HOME": "/home/runner",
        "PYTHONPATH": "/app/src",
        "CARGO_HOME": "/cargo",
        "GOPATH": "/go",
        "GH_TOKEN": secret_val,
        "GITHUB_TOKEN": secret_val,
        "OPENROUTER_API_KEY": secret_val,
        "JEV_API_KEY": secret_val,
        "AWS_SECRET_ACCESS_KEY": secret_val,
        "CUSTOM_API_KEY": secret_val,
        "DB_PASSWORD": secret_val,
        "SERVICE_TOKEN": secret_val,
        "OPENAI_API_KEY": secret_val,
        "DATABASE_URL": "postgres://" + "sample" + "@localhost/db",
    }
    snapshot = dict(caller_env)

    sanitized = mod.build_sanitized_subprocess_env(caller_env)

    assert caller_env == snapshot
    for safe_key in ("PATH", "SYSTEMROOT", "TEMP", "HOME", "PYTHONPATH", "CARGO_HOME", "GOPATH"):
        assert sanitized.get(safe_key) == snapshot[safe_key]

    for secret_key in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "OPENROUTER_API_KEY",
        "JEV_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "CUSTOM_API_KEY",
        "DB_PASSWORD",
        "SERVICE_TOKEN",
        "OPENAI_API_KEY",
        "DATABASE_URL",
    ):
        assert secret_key not in sanitized


def test_build_copy_ready_commands_references_repo_without_executing() -> None:
    mod = _load_hunt_module()

    candidate = {
        "repo": "example-org/example-repo",
        "issue_number": 77,
        "issue_url": "https://github.com/example-org/example-repo/issues/77",
        "title": "Fix timeout handling",
    }
    cmds = mod.build_copy_ready_commands(candidate)

    assert "gh repo fork" in cmds["fork_cmd"]
    assert "example-org/example-repo" in cmds["fork_cmd"]
    assert "git clone" in cmds["clone_cmd"]
    assert "example-repo" in cmds["clone_cmd"]
    assert "gh pr create" in cmds["pr_create_cmd"]
    assert "77" in cmds["pr_create_cmd"] or "example-org/example-repo" in cmds["pr_create_cmd"]
    # P1-1: Never claim local sandbox verification without real test receipts.
    assert "Verified locally in an isolated sandbox before submission." not in cmds["pr_create_cmd"]
    assert "Local sandbox verification: PENDING" in cmds["pr_create_cmd"]

    verified_candidate = dict(candidate)
    verified_candidate["test_before_exit_code"] = 1
    verified_candidate["test_after_exit_code"] = 0
    verified_cmds = mod.build_copy_ready_commands(verified_candidate)
    assert "Verified locally in an isolated sandbox" in verified_cmds["pr_create_cmd"]
    assert "after_exit=0" in verified_cmds["pr_create_cmd"]


def test_build_copy_ready_commands_neutralizes_shell_expansion() -> None:
    mod = _load_hunt_module()

    candidate = {
        "repo": "example-org/example-repo",
        "issue_number": 88,
        "issue_url": "https://github.com/example-org/example-repo/issues/88",
        "title": "Fix $(id) `whoami` $HOME edge case",
    }
    cmds = mod.build_copy_ready_commands(candidate)
    pr_cmd = cmds["pr_create_cmd"]

    assert "$(id)" not in pr_cmd
    assert "`whoami`" not in pr_cmd
    assert "$HOME" not in pr_cmd
    assert "$" not in pr_cmd
    assert "`" not in pr_cmd


def test_harvest_battle_forged_portal_s0_and_s0_plus_s1() -> None:
    mod = _load_hunt_module()

    s0_portal = mod.harvest_battle_forged_portal(
        portal_id="pytest-isolated-runner",
        name="Isolated Pytest Runner",
        description="Run targeted pytest checks in a sanitized subprocess environment.",
        stack="python",
        deterministic_command=["pytest", "-q"],
        inputs={"target": "tests/"},
        outputs={"exit_code": "int"},
        tags=("testing", "python"),
    )
    assert s0_portal["schema_version"] == "smartscript.v2"
    assert s0_portal["plan_id"] == "pytest-isolated-runner"
    assert s0_portal["metadata"]["tier"] == "s0"
    assert s0_portal["nodes"]
    assert s0_portal["metadata"]["safety"]["tier_b_enforced"] is True
    assert s0_portal["metadata"]["safety"]["sanitized_env"] is True
    assert s0_portal["metadata"]["safety"]["read_only_default"] is True
    loaded_s0 = DagPlan.from_dict(s0_portal)
    lifted_s0 = lift_plan(s0_portal)
    assert loaded_s0.plan_id == "pytest-isolated-runner"
    assert loaded_s0.to_dict() == s0_portal
    assert lifted_s0.canonical_hash() == loaded_s0.canonical_hash()

    s1_portal = mod.harvest_battle_forged_portal(
        portal_id="diff-style-gate",
        name="Maintainer Style Diff Gate",
        description="Validate diff scope and optionally run a hosted gate check.",
        stack="python",
        deterministic_command=["git", "diff", "--stat"],
        jev_gate_question={
            "id": "scope_clean",
            "prompt": "Does the diff stay strictly scoped to the issue?",
        },
        tags=("review",),
    )
    assert s1_portal["schema_version"] == "smartscript.v2"
    assert s1_portal["metadata"]["tier"] == "s0_plus_s1"
    assert len(s1_portal["nodes"]) > len(s0_portal["nodes"])
    loaded_s1 = DagPlan.from_dict(s1_portal)
    lifted_s1 = lift_plan(s1_portal)
    assert loaded_s1.plan_id == "diff-style-gate"
    assert loaded_s1.to_dict() == s1_portal
    assert lifted_s1.canonical_hash() == loaded_s1.canonical_hash()


@pytest.mark.parametrize(
    "bad_value",
    [
        "sk-" + "live_" + "example1234567890",
        "ghp_" + "A" * 36,
        "Bear" + "er " + "synthetic_token_value",
        "C:" + "\\Users\\" + "example\\proj",
        "/" + "Users" + "/example/work",
    ],
)
def test_harvest_battle_forged_portal_rejects_secrets_and_local_paths(bad_value: str) -> None:
    mod = _load_hunt_module()

    with pytest.raises(ValueError):
        mod.harvest_battle_forged_portal(
            portal_id="leaky-portal",
            name="Leaky Portal",
            description=f"Contains disallowed content: {bad_value}",
            stack="python",
            deterministic_command=["echo", "ok"],
        )


def test_dry_run_subprocess_end_to_end_outputs_valid_artifacts(tmp_path: Path) -> None:
    sandbox_dir = tmp_path / "sandbox"
    out_queue = tmp_path / "submission_queue.html"
    out_json = tmp_path / "hunt_manifest.json"
    out_portals_dir = tmp_path / "portals"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--dry-run",
            "--sandbox-dir",
            str(sandbox_dir),
            "--out-queue",
            str(out_queue),
            "--out-json",
            str(out_json),
            "--out-portals-dir",
            str(out_portals_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    assert out_json.is_file()
    manifest = json.loads(out_json.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "live_metabolic_hunt.v1"
    assert manifest["mode"] == "dry-run"
    assert manifest["tier_b_rail_enforced"] is True

    candidates = manifest["candidates"]
    assert candidates
    assert all("net_ev_usd" in item for item in candidates)
    ev_scores = [item["net_ev_usd"] for item in candidates]
    assert ev_scores == sorted(ev_scores, reverse=True)

    assert out_queue.is_file()
    html_text = out_queue.read_text(encoding="utf-8")
    assert "gh repo fork" in html_text
    assert "gh pr create" in html_text
    assert "Battle-Forged Portals Harvested" in html_text

    portal_files = sorted(out_portals_dir.glob("*.json"))
    assert portal_files
    for portal_path in portal_files:
        portal = json.loads(portal_path.read_text(encoding="utf-8"))
        assert portal["schema_version"] == "smartscript.v2"
        assert portal["plan_id"]
        assert portal["nodes"]
        assert portal["metadata"]["safety"]["tier_b_enforced"] is True
        assert portal["metadata"]["safety"]["sanitized_env"] is True
        loaded = DagPlan.from_dict(portal)
        lifted = lift_plan(portal)
        assert loaded.to_dict() == portal
        assert lifted.canonical_hash() == loaded.canonical_hash()

    # P2-7: Generated manifest must not leak machine-local absolute paths.
    assert manifest["sandbox_dir"] == "<isolated-sandbox>"
    assert all(not Path(pf).is_absolute() for pf in manifest["portal_files"])
    assert str(tmp_path) not in out_json.read_text(encoding="utf-8")


def test_main_in_process_dry_run_respects_top_and_html_escapes_titles(tmp_path: Path) -> None:
    mod = _load_hunt_module()

    sandbox_dir = tmp_path / "sandbox_top"
    out_queue = tmp_path / "queue_top.html"
    out_json = tmp_path / "manifest_top.json"
    out_portals_dir = tmp_path / "portals_top"

    rc = mod.main(
        [
            "--dry-run",
            "--top",
            "1",
            "--sandbox-dir",
            str(sandbox_dir),
            "--out-queue",
            str(out_queue),
            "--out-json",
            str(out_json),
            "--out-portals-dir",
            str(out_portals_dir),
        ]
    )
    assert rc == 0

    manifest = json.loads(out_json.read_text(encoding="utf-8"))
    assert manifest["candidates"]
    assert len(manifest["candidates"]) <= 1

    xss_title = "<script>alert('xss')</script> Fix parser"
    xss_manifest = {
        "schema_version": "live_metabolic_hunt.v1",
        "mode": "dry-run",
        "tier_b_rail_enforced": True,
        "candidates": [
            {
                "repo": "acme/safe-repo",
                "issue_number": 9,
                "issue_url": "https://github.com/acme/safe-repo/issues/9",
                "title": xss_title,
                "platform": "algora",
                "bounty_usd": 450.0,
                "solvability": 0.8,
                "token_cost_usd": 5.0,
                "net_ev_usd": 355.0,
                "open_competing_prs": 0,
                "copy_ready_commands": {
                    "fork_cmd": "gh repo fork acme/safe-repo",
                    "clone_cmd": "git clone https://github.com/acme/safe-repo.git",
                    "pr_create_cmd": "gh pr create --title '<img src=x onerror=alert(1)>'",
                },
            }
        ],
        "portals": [],
    }
    rendered = mod.render_submission_queue_html(xss_manifest)
    assert "<script>alert('xss')</script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "<img src=x onerror=alert(1)>" not in rendered
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered


def test_real_child_process_receives_secret_stripped_environment() -> None:
    """P1-2 behavioral isolation test: spawn real Python child with sanitized env."""
    mod = _load_hunt_module()
    base_env = dict(os.environ)
    secret_marker = "synthetic_" + "secret_" + "value_999"
    injected_secrets = {
        "OPENROUTER_API_KEY": secret_marker,
        "JEV_API_KEY": secret_marker,
        "GH_TOKEN": secret_marker,
        "GITHUB_TOKEN": secret_marker,
        "AWS_SECRET_ACCESS_KEY": secret_marker,
        "DATABASE_URL": "postgres://" + "user:pass" + "@localhost/db",
    }
    base_env.update(injected_secrets)
    sanitized = mod.build_sanitized_subprocess_env(base_env)

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps(dict(os.environ)))",
        ],
        env=sanitized,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    child_env = json.loads(proc.stdout)
    for key in injected_secrets:
        assert key not in child_env
    assert secret_marker not in proc.stdout
    assert "PATH" in child_env or "Path" in child_env


def test_live_scoring_parses_nested_jev_answers_and_squad_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3 regression: Jev nested answers.solvable_cleanly.noul + Squad calibration."""
    mod = _load_hunt_module()
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic_" + "or_key")

    captured_prompts: list[str] = []

    def _fake_jev_ask_pack(state: Any, questions: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            status="ok",
            answer={"answers": {"solvable_cleanly": {"noul": 0.91}}},
        )

    class _FakeCartridge:
        def __init__(self, **kwargs: Any) -> None:
            captured_prompts.append(str(kwargs.get("system_prompt", "")))

    class _FakeSlot:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeTopology:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def run(self, topology: Any, payload: Any) -> Any:
            return SimpleNamespace(
                ok=True,
                final_output={
                    "solvability_by_issue": {"acme/public-lib#12": 0.71},
                    "notes": "Clean, isolated parser fix.",
                },
            )

    candidates = [
        {
            "repo": "acme/public-lib",
            "issue_number": 12,
            "issue_url": "https://github.com/acme/public-lib/issues/12",
            "title": "Fix edge case",
            "platform": "algora",
            "stack": "python",
            "bounty_usd": 400.0,
            "solvability": 0.55,
            "token_cost_usd": 0.05,
            "open_competing_prs": 0,
            "is_public": True,
            "repository_visibility": "public",
        }
    ]
    repo_mods = {
        "jev_ask_pack": _fake_jev_ask_pack,
        "jev_is_configured": lambda: True,
        "jev_default_model": "jev-1.16.0",
        "AutonomicProcessRunner": _FakeRunner,
        "SquadTopology": _FakeTopology,
        "SquadMemberSlot": _FakeSlot,
        "IndividualCartridge": _FakeCartridge,
        "OPENROUTER_DEEPSEEK_V41_1214_MODEL": "deepseek/deepseek-v4.1-flash-1214",
    }

    substrates = mod._score_with_jev_and_openrouter(candidates, repo_mods)

    assert substrates["hosted_jev"]["status"] == "executed"
    assert substrates["hosted_jev"]["scored_candidates"] == 1
    assert candidates[0]["jev_solvability_score"] == pytest.approx(0.91)
    assert substrates["openrouter_squad"]["status"] == "executed"
    assert substrates["openrouter_squad"]["calibrated_candidates"] == 1
    assert candidates[0]["squad_solvability_score"] == pytest.approx(0.71)
    assert candidates[0]["solvability"] == pytest.approx(0.81)
    assert captured_prompts and "solvability_by_issue" in captured_prompts[0]


def test_competition_gate_fails_closed_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4 regression: rate-limit failure preserves None and fails closed on max_competing_prs=0."""
    mod = _load_hunt_module()

    def _fake_run_readonly_gh(argv: list[str], **kwargs: Any) -> tuple[bool, str, str]:
        endpoint = argv[-1]
        if "is%3Apr" in endpoint:
            return False, "", "HTTP 403: API rate limit exceeded"
        page = {
            "total_count": 1,
            "items": [
                {
                    "html_url": "https://github.com/acme/public-repo/issues/55",
                    "number": 55,
                    "title": "Bounty $300: fix cache bug",
                    "body": "Algora bounty $300",
                    "labels": [{"name": "bounty"}],
                    "repository": {
                        "nameWithOwner": "acme/public-repo",
                        "private": False,
                        "visibility": "public",
                    },
                }
            ],
        }
        return True, json.dumps([page]), ""

    monkeypatch.setattr(mod, "_run_readonly_gh", _fake_run_readonly_gh)

    discovered, errors, _ = mod._discover_live_candidates(
        ['is:issue is:open "algora" "$" language:python'],
        sanitized_env={"PATH": "/usr/bin"},
        repo_mods={},
    )
    assert len(discovered) == 1
    assert discovered[0]["open_competing_prs"] is None
    assert any("rate limit" in e.lower() for e in errors)

    strict_filtered = mod.rank_and_filter_candidates(discovered, max_competing_prs=0)
    assert strict_filtered == []


def test_public_only_discovery_and_scorer_boundary_rejects_private_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6 + P1-5 regression: paginated is:public queries + private repo rejected pre-scorer."""
    mod = _load_hunt_module()
    seen_argvs: list[list[str]] = []

    def _fake_run_readonly_gh(argv: list[str], **kwargs: Any) -> tuple[bool, str, str]:
        seen_argvs.append(list(argv))
        endpoint = argv[-1]
        if "is%3Apr" in endpoint:
            return True, json.dumps({"total_count": 0}), ""
        # Return 18 public items across 2 pages plus 1 private repo item (proves no 15-item cap).
        page1_items = [
            {
                "html_url": f"https://github.com/acme/pub/issues/{i}",
                "number": i,
                "title": f"Bounty $100 issue {i}",
                "body": "Algora bounty $100",
                "labels": [{"name": "bounty"}],
                "repository": {
                    "nameWithOwner": "acme/pub",
                    "private": False,
                    "visibility": "public",
                },
            }
            for i in range(1, 11)
        ]
        page2_items = [
            {
                "html_url": f"https://github.com/acme/pub/issues/{i}",
                "number": i,
                "title": f"Bounty $100 issue {i}",
                "body": "Algora bounty $100",
                "labels": [{"name": "bounty"}],
                "repository": {
                    "nameWithOwner": "acme/pub",
                    "private": False,
                    "visibility": "public",
                },
            }
            for i in range(11, 19)
        ] + [
            {
                "html_url": "https://github.com/priv-org/secret-repo/issues/999",
                "number": 999,
                "title": "Bounty $900 internal fix",
                "body": "Algora bounty $900",
                "labels": [{"name": "bounty"}],
                "repository": {
                    "nameWithOwner": "priv-org/secret-repo",
                    "private": True,
                    "visibility": "private",
                },
            }
        ]
        return True, json.dumps([{"items": page1_items}, {"items": page2_items}]), ""

    monkeypatch.setattr(mod, "_run_readonly_gh", _fake_run_readonly_gh)

    discovered, _, meta = mod._discover_live_candidates(
        ['is:issue is:open "algora" "$" language:python'],
        sanitized_env={"PATH": "/usr/bin"},
        repo_mods={},
    )
    assert len(discovered) == 18
    assert meta["rejected_non_public"] == 1
    assert all(c["repo"] != "priv-org/secret-repo" for c in discovered)
    search_argv = seen_argvs[0]
    assert "--paginate" in search_argv
    assert "--limit" not in search_argv
    assert "is%3Apublic" in search_argv[-1]

    # Direct scorer boundary test: private candidate must never reach hosted Jev.
    scored_repos: list[str] = []

    def _spy_jev(state: Any, questions: Any, **kwargs: Any) -> Any:
        scored_repos.append(str(state.get("repo", "")))
        return SimpleNamespace(status="ok", answer={"answers": {"solvable_cleanly": {"noul": 0.8}}})

    private_cand = {
        "repo": "priv-org/secret-repo",
        "issue_number": 999,
        "title": "Confidential fix",
        "bounty_usd": 900.0,
        "solvability": 0.55,
        "is_public": False,
        "repository_visibility": "private",
    }
    substrates = mod._score_with_jev_and_openrouter(
        [private_cand],
        {"jev_ask_pack": _spy_jev, "jev_is_configured": lambda: True},
    )
    assert scored_repos == []
    assert substrates["public_visibility_guard"]["skipped_non_public"] == 1


def test_contextual_bounty_extraction_ignores_unrelated_sales_figures() -> None:
    """P2-8 regression: $25 bounty mentioning $5000 in affected sales must rank as $25."""
    mod = _load_hunt_module()

    body = (
        "Algora bounty: $25 for fixing checkout rounding.\n"
        "This bug caused $5000 in affected sales last quarter."
    )
    assert mod.parse_bounty_usd(body, title="Fix checkout rounding ($25 bounty)") == 25.0
    assert mod.parse_bounty_usd(body) == 25.0
    assert (
        mod.parse_bounty_usd(
            "This outage cost $12,000 in lost revenue.",
            title="Fix webhook retry",
            labels=("bounty: $75", "algora"),
        )
        == 75.0
    )


def test_live_total_discovery_failure_surfaces_error_and_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-9 regression: total live discovery failure returns exit 1 and renders HTML alert."""
    mod = _load_hunt_module()
    monkeypatch.setenv("NON_SECRET_CUSTOM_VAR_FOR_TEST", "harmless")
    monkeypatch.setenv("SYNTHETIC_TEST_API_KEY", "sk-" + "live_synthetic999")

    def _always_fail(argv: list[str], **kwargs: Any) -> tuple[bool, str, str]:
        fake_path = "C:" + "\\Users\\" + "alice\\tmp\\err.log"
        return False, "", f"HTTP 503: upstream unavailable at {fake_path}"

    monkeypatch.setattr(mod, "_run_readonly_gh", _always_fail)

    out_queue = tmp_path / "queue.html"
    out_json = tmp_path / "manifest.json"
    out_portals = tmp_path / "portals"
    rc = mod.main(
        [
            "--live",
            "--queries",
            'is:issue is:open "algora" "$"',
            "--sandbox-dir",
            str(tmp_path / "sbx"),
            "--out-queue",
            str(out_queue),
            "--out-json",
            str(out_json),
            "--out-portals-dir",
            str(out_portals),
        ]
    )
    assert rc == 1

    manifest = json.loads(out_json.read_text(encoding="utf-8"))
    assert manifest["discovery_status"] == "failed"
    assert manifest["discovery_errors"]
    assert "alice" not in out_json.read_text(encoding="utf-8")
    assert manifest["sanitized_env_stripped_count"] >= 1
    assert manifest["non_allowlisted_env_dropped_count"] >= 1

    html_out = out_queue.read_text(encoding="utf-8")
    assert "LIVE DISCOVERY FAILED" in html_out
    assert "alice" not in html_out
