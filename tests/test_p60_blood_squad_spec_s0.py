"""Tests for Pure-Blood S0 squad specialization binary and Python bridge parity."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.specialization import (
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,
)
from fractalpus.squads.catalog import (
    match_lane_to_speciated_squad,
    resolve_squad_spec_s0_binary,
    score_catalog_with_s0,
)
from fractalpus.squads.speciation_engine import (
    resolve_squad_for_task,
    select_complementary_roster,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_s0_cli(
    binary: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


# ---------------------------------------------------------------------------
# 1. Binary discovery & direct CLI execution
# ---------------------------------------------------------------------------


def test_resolve_squad_spec_s0_binary_discovery_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    binary = resolve_squad_spec_s0_binary(repo_root=REPO_ROOT)
    assert binary is not None
    assert binary.is_file()
    assert binary.name in {"squad_spec_s0.exe", "squad_spec_s0"}

    # Explicit path override resolves to that exact binary
    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", str(binary))
    assert resolve_squad_spec_s0_binary(repo_root=REPO_ROOT) == binary.resolve()

    # Disable sentinels force fallback (return None)
    for sentinel in ("disabled", "0", "none", "DISABLED"):
        monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", sentinel)
        assert resolve_squad_spec_s0_binary(repo_root=REPO_ROOT) is None


def test_s0_cli_version_and_subcommands_direct() -> None:
    binary = resolve_squad_spec_s0_binary(repo_root=REPO_ROOT)
    assert binary is not None, "Expected compiled squad_spec_s0 binary in repo"

    # --version
    ver = _run_s0_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "squad_spec_s0" in ver.stdout

    # score_catalog
    score_req = {
        "extensions": [".py"],
        "filenames": ["pyproject.toml"],
        "path_tokens": ["api", "backend"],
        "title_tokens": ["python", "fastapi", "endpoint"],
        "epic_tokens": ["backend"],
        "stack_tokens": ["python"],
        "task_family_norm": "backend_api",
        "candidates": [
            {
                "squad_id": "python-backend-squad",
                "is_specialist_overlay": False,
                "extensions": [".py"],
                "filenames": ["pyproject.toml"],
                "path_tokens": ["api", "backend"],
                "title_tokens": ["python", "fastapi"],
                "stack_tokens": ["python"],
                "task_families": ["backend_api"],
            },
            {
                "squad_id": "rust-systems-squad",
                "is_specialist_overlay": False,
                "extensions": [".rs"],
                "filenames": ["Cargo.toml"],
                "path_tokens": ["crates"],
                "title_tokens": ["rust", "cargo"],
                "stack_tokens": ["rust"],
                "task_families": ["systems"],
            },
        ],
    }
    score_proc = _run_s0_cli(binary, ["score_catalog"], stdin_text=json.dumps(score_req))
    assert score_proc.returncode == 0
    score_data = json.loads(score_proc.stdout)
    assert score_data["ok"] is True
    assert score_data["backend"] == "blood_s0"
    assert score_data["best_squad_id"] == "python-backend-squad"
    assert float(score_data["best_score"]) > 0.0

    # resolve_task
    resolve_req = {
        "query_tokens": ["blood", "compiler", "parser"],
        "owned_globs": ["fractalpus-native/squad_spec_s0/**"],
        "include_shadow": False,
        "squads": [
            {
                "squad_id": "blood-native-squad",
                "state": "ACTIVE",
                "squad_tokens": ["blood", "compiler", "native"],
                "member_globs": ["fractalpus-native/**"],
                "causal_synergy_score": 0.3,
                "squad_pass_rate": 0.9,
            },
            {
                "squad_id": "retired-blood-squad",
                "state": "RETIRED",
                "squad_tokens": ["blood", "compiler", "parser"],
                "member_globs": ["fractalpus-native/squad_spec_s0/**"],
                "causal_synergy_score": 0.5,
                "squad_pass_rate": 1.0,
            },
        ],
    }
    resolve_proc = _run_s0_cli(binary, ["resolve_task"], stdin_text=json.dumps(resolve_req))
    assert resolve_proc.returncode == 0
    resolve_data = json.loads(resolve_proc.stdout)
    assert resolve_data["ok"] is True
    assert resolve_data["backend"] == "blood_s0"
    assert resolve_data["best_squad_id"] == "blood-native-squad"
    assert float(resolve_data["best_score"]) > 0.0

    # select_roster
    roster_req = {
        "required_skills": ["python", "testing"],
        "candidates": [
            {
                "member_id": "m1",
                "role": "builder",
                "skills": ["python"],
                "synergy_tags": ["fast"],
                "owned_globs": ["src/**"],
                "base_fitness": 0.8,
            },
            {
                "member_id": "m2",
                "role": "verifier",
                "skills": ["testing"],
                "synergy_tags": ["fast"],
                "owned_globs": ["tests/**"],
                "base_fitness": 0.7,
            },
        ],
    }
    roster_proc = _run_s0_cli(binary, ["select_roster"], stdin_text=json.dumps(roster_req))
    assert roster_proc.returncode == 0
    roster_data = json.loads(roster_proc.stdout)
    assert roster_data["ok"] is True
    assert roster_data["backend"] == "blood_s0"
    assert [m["member_id"] for m in roster_data["selected"]] == ["m1", "m2"]
    assert roster_data["required_skill_coverage"] == pytest.approx(1.0)


@pytest.mark.parametrize("subcommand", ["score_catalog", "resolve_task", "select_roster"])
def test_s0_cli_invalid_json_returns_structured_error(subcommand: str) -> None:
    binary = resolve_squad_spec_s0_binary(repo_root=REPO_ROOT)
    assert binary is not None

    proc = _run_s0_cli(binary, [subcommand], stdin_text="{not-valid-json")
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["backend"] == "blood_s0"
    assert payload["error_code"] == "INVALID_JSON"
    assert payload["error"]


# ---------------------------------------------------------------------------
# 2. score_catalog_with_s0 & match_lane_to_speciated_squad parity
# ---------------------------------------------------------------------------


_DIVERSE_LANES: list[tuple[str, dict[str, Any], str]] = [
    (
        "python_backend",
        {
            "lane_title": "Implement FastAPI Python backend service and pytest suite",
            "lane_files": ["fractalpus/api/server.py", "pyproject.toml"],
            "owned_globs": ["fractalpus/api/**"],
            "task_family": "python_backend",
            "repo_stack": ["python", "fastapi", "pytest"],
        },
        "python",
    ),
    (
        "rust_systems",
        {
            "lane_title": "Optimize Rust tokio async systems runtime in Cargo workspace",
            "lane_files": ["crates/core/src/lib.rs", "Cargo.toml"],
            "owned_globs": ["crates/core/**"],
            "task_family": "rust_systems",
            "repo_stack": ["rust", "cargo", "tokio"],
        },
        "rust",
    ),
    (
        "typescript_react",
        {
            "lane_title": "Build React TypeScript dashboard components with Vite",
            "lane_files": ["web/src/components/Dashboard.tsx", "package.json"],
            "owned_globs": ["web/src/components/**"],
            "task_family": "frontend_react",
            "repo_stack": ["typescript", "react", "vite"],
        },
        "react",
    ),
    (
        "cloudflare_workers_overlay",
        {
            "lane_title": "Deploy Cloudflare Workers edge router with Wrangler and Durable Objects",
            "lane_files": ["workers/edge/wrangler.toml", "workers/edge/src/index.ts"],
            "owned_globs": ["workers/edge/**"],
            "task_family": "cloudflare_workers",
            "repo_stack": ["cloudflare", "wrangler", "workers"],
        },
        "cloudflare",
    ),
    (
        "security_redteam",
        {
            "lane_title": "Run security redteam penetration audit and auth vulnerability hardening",
            "lane_files": ["security/audit_checks.py"],
            "owned_globs": ["security/**"],
            "task_family": "security_audit",
            "repo_stack": ["security", "owasp", "redteam"],
        },
        "security",
    ),
    (
        "blood_native",
        {
            "lane_title": "Implement Pure-Blood native S0 binary module and blood-lint checks",
            "lane_files": ["fractalpus-native/squad_spec_s0/src/main.blood", "package.blood"],
            "owned_globs": ["fractalpus-native/squad_spec_s0/**"],
            "task_family": "blood_native",
            "repo_stack": ["blood", "blood-native"],
        },
        "blood",
    ),
    (
        "polyglot_fallback",
        {
            "lane_title": "Zyxwvut qrstuv unrelated placeholder note",
            "lane_files": ["notes/misc.xyzunknown"],
            "owned_globs": ["notes/**"],
            "task_family": "unclassified_misc",
            "repo_stack": [],
        },
        "polyglot-swe-squad",
    ),
]


@pytest.mark.parametrize(
    ("case_name", "lane_kwargs", "expected_substr"),
    _DIVERSE_LANES,
    ids=[c[0] for c in _DIVERSE_LANES],
)
def test_match_lane_and_score_catalog_s0_vs_python_parity(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    lane_kwargs: dict[str, Any],
    expected_substr: str,
) -> None:
    # Run with Pure-Blood S0 enabled
    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    s0_match = match_lane_to_speciated_squad(REPO_ROOT, store_squads=(), **lane_kwargs)

    # Run with Python fallback
    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
    py_match = match_lane_to_speciated_squad(REPO_ROOT, store_squads=(), **lane_kwargs)

    assert expected_substr in s0_match["squad_id"], (
        f"case={case_name}: expected '{expected_substr}' in squad_id={s0_match['squad_id']!r}"
    )
    assert s0_match["squad_id"] == py_match["squad_id"]
    assert s0_match["match_score"] == pytest.approx(py_match["match_score"])
    assert s0_match["base_role"] == py_match["base_role"]
    assert s0_match["overlay_id"] == py_match["overlay_id"]


def test_score_catalog_with_s0_reports_blood_s0_and_matches_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = {
        "extensions": {".rs"},
        "filenames": {"Cargo.toml"},
        "path_tokens": {"crates", "src"},
        "title_tokens": {"rust", "tokio", "runtime"},
        "epic_tokens": {"systems"},
        "stack_tokens": {"rust"},
        "task_family_norm": "rust_systems",
        "repo_root": REPO_ROOT,
    }

    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    s0_id, s0_score, s0_backend = score_catalog_with_s0(**query)
    assert s0_backend == "blood_s0"
    assert s0_score > 0.0

    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
    py_id, py_score, py_backend = score_catalog_with_s0(**query)
    assert py_backend == "python_fallback"
    assert s0_id == py_id
    assert s0_score == pytest.approx(py_score)

    # Unmatched input falls back to polyglot-swe-squad with score 1.0 on both backends
    empty_query = {
        "extensions": set(),
        "filenames": set(),
        "path_tokens": set(),
        "title_tokens": {"zzzzunmatchedtoken"},
        "epic_tokens": set(),
        "stack_tokens": set(),
        "task_family_norm": "",
        "repo_root": REPO_ROOT,
    }
    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    s0_fb_id, s0_fb_score, s0_fb_backend = score_catalog_with_s0(**empty_query)
    assert s0_fb_backend == "blood_s0"
    assert s0_fb_id == "polyglot-swe-squad"
    assert s0_fb_score == pytest.approx(1.0)

    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
    py_fb_id, py_fb_score, py_fb_backend = score_catalog_with_s0(**empty_query)
    assert py_fb_backend == "python_fallback"
    assert py_fb_id == s0_fb_id
    assert py_fb_score == pytest.approx(s0_fb_score)


# ---------------------------------------------------------------------------
# 3. resolve_squad_for_task parity with ACTIVE / SHADOW_EVAL / RETIRED squads
# ---------------------------------------------------------------------------


def _make_blueprint(
    *,
    squad_id: str,
    state: str,
    domain_signature: str,
    task_families: tuple[str, ...],
    owned_globs: tuple[str, ...],
    causal_synergy_score: float = 0.2,
    squad_pass_rate: float = 0.85,
) -> SquadBlueprintV1:
    return SquadBlueprintV1(
        squad_id=squad_id,
        version="1.0.0",
        domain_signature=domain_signature,
        task_families=task_families,
        state=state,
        topology_mode="parallel",
        members=(
            SquadMemberV1(
                slot_suffix="lead",
                base_role="builder",
                overlay_id=f"{squad_id}-overlay",
                domain_focus=domain_signature,
                owned_globs=owned_globs,
            ),
        ),
        causal_synergy_score=causal_synergy_score,
        squad_pass_rate=squad_pass_rate,
    )


def test_resolve_squad_for_task_s0_vs_python_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_dir = tmp_path / ".ops" / "specialization"
    store = SpecializationStore(
        store_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=tmp_path,
    )
    active_squad = _make_blueprint(
        squad_id="active-payments-squad",
        state="ACTIVE",
        domain_signature="payments billing stripe ledger",
        task_families=("payments_api",),
        owned_globs=("services/payments/**",),
        causal_synergy_score=0.25,
        squad_pass_rate=0.90,
    )
    shadow_squad = _make_blueprint(
        squad_id="shadow-payments-v2-squad",
        state="SHADOW_EVAL",
        domain_signature="payments billing stripe ledger webhooks checkout",
        task_families=("payments_api", "checkout"),
        owned_globs=("services/payments/webhooks/**", "services/payments/**"),
        causal_synergy_score=0.45,
        squad_pass_rate=0.98,
    )
    retired_squad = _make_blueprint(
        squad_id="retired-payments-squad",
        state="RETIRED",
        domain_signature="payments billing stripe ledger webhooks checkout invoice",
        task_families=("payments_api", "checkout", "invoice"),
        owned_globs=("services/payments/**", "services/payments/webhooks/**"),
        causal_synergy_score=0.5,
        squad_pass_rate=1.0,
    )
    store.save_squads_jsonl([active_squad, shadow_squad, retired_squad])

    cases = [
        # With include_shadow=True, shadow_squad has higher token + synergy score
        (
            "Harden payments webhooks checkout ledger",
            ("services/payments/webhooks/handler.py",),
            ("python", "stripe"),
            True,
            "shadow-payments-v2-squad",
        ),
        # With include_shadow=False, shadow_squad is excluded and active_squad wins (retired ignored)
        (
            "Harden payments webhooks checkout ledger",
            ("services/payments/webhooks/handler.py",),
            ("python", "stripe"),
            False,
            "active-payments-squad",
        ),
        # No token or glob overlap -> None on both backends
        (
            "Unrelated graphics shader pipeline",
            ("shaders/water.glsl",),
            ("vulkan",),
            True,
            None,
        ),
    ]

    for title, globs, stack, include_shadow, expected_id in cases:
        monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
        s0_res = resolve_squad_for_task(
            tmp_path,
            title,
            owned_globs=globs,
            repo_stack=stack,
            include_shadow=include_shadow,
        )

        monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
        py_res = resolve_squad_for_task(
            tmp_path,
            title,
            owned_globs=globs,
            repo_stack=stack,
            include_shadow=include_shadow,
        )

        s0_id = s0_res.squad_id if s0_res is not None else None
        py_id = py_res.squad_id if py_res is not None else None
        assert s0_id == expected_id
        assert s0_id == py_id


# ---------------------------------------------------------------------------
# 4. select_complementary_roster parity, chemistry mechanics, unbounded size
# ---------------------------------------------------------------------------


def test_select_complementary_roster_parity_and_chemistry_mechanics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = [
        # Core builder covering python + api
        {
            "member_id": "builder-py",
            "role": "builder",
            "skills": ["python", "api"],
            "synergy_tags": ["async", "typed"],
            "owned_globs": ["src/api/**"],
            "base_fitness": 0.85,
        },
        # Overlapping glob with builder-py -> must be rejected after builder-py is picked
        {
            "member_id": "builder-py-conflict",
            "role": "builder",
            "skills": ["python", "sql"],
            "synergy_tags": ["async"],
            "owned_globs": ["src/api/routes.py"],
            "base_fitness": 0.90,
        },
        # Distinct role (verifier) + complementary required skill (testing) + synergy tag (typed)
        {
            "member_id": "verifier-qa",
            "role": "verifier",
            "skills": ["testing", "pytest"],
            "synergy_tags": ["typed"],
            "owned_globs": ["tests/**"],
            "base_fitness": 0.80,
        },
        # Same role as builder-py, redundant skills only, no synergy -> penalized
        {
            "member_id": "redundant-clone",
            "role": "builder",
            "skills": ["python", "api"],
            "synergy_tags": [],
            "owned_globs": ["docs/**"],
            "base_fitness": 0.0,
        },
    ]
    required_skills = ["python", "api", "testing"]

    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    s0_out = select_complementary_roster(
        candidates,
        required_skills=required_skills,
        repo_root=REPO_ROOT,
    )
    assert s0_out["ok"] is True
    assert s0_out["backend"] == "blood_s0"

    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
    py_out = select_complementary_roster(
        candidates,
        required_skills=required_skills,
        repo_root=REPO_ROOT,
    )
    assert py_out["ok"] is True
    assert py_out["backend"] == "python_fallback"

    # Exact behavioral parity
    assert s0_out["selected"] == py_out["selected"]
    assert s0_out["total_chemistry_score"] == pytest.approx(py_out["total_chemistry_score"])
    assert s0_out["role_diversity_count"] == py_out["role_diversity_count"]
    assert s0_out["required_skill_coverage"] == pytest.approx(py_out["required_skill_coverage"])

    selected_ids = [item["member_id"] for item in s0_out["selected"]]
    assert "builder-py" in selected_ids
    assert "verifier-qa" in selected_ids
    assert "builder-py-conflict" not in selected_ids
    assert "redundant-clone" not in selected_ids
    assert s0_out["role_diversity_count"] == 2
    assert s0_out["required_skill_coverage"] == pytest.approx(1.0)


def test_select_complementary_roster_unbounded_dynamic_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """12 disjoint candidates covering 12 distinct required skills -> all 12 selected."""
    roles = ["builder", "verifier", "architect", "security"]
    candidates = [
        {
            "member_id": f"specialist-{i:02d}",
            "role": roles[i % len(roles)],
            "skills": [f"skill_{i:02d}"],
            "synergy_tags": ["mesh"],
            "owned_globs": [f"modules/mod_{i:02d}/**"],
            "base_fitness": 0.75,
        }
        for i in range(12)
    ]
    required_skills = [f"skill_{i:02d}" for i in range(12)]

    monkeypatch.delenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", raising=False)
    s0_out = select_complementary_roster(
        candidates,
        required_skills=required_skills,
        repo_root=REPO_ROOT,
    )
    assert s0_out["backend"] == "blood_s0"

    monkeypatch.setenv("FRACTALPUS_SQUAD_SPEC_S0_BIN", "disabled")
    py_out = select_complementary_roster(
        candidates,
        required_skills=required_skills,
        repo_root=REPO_ROOT,
    )
    assert py_out["backend"] == "python_fallback"

    assert len(s0_out["selected"]) == 12
    assert s0_out["selected"] == py_out["selected"]
    assert s0_out["required_skill_coverage"] == pytest.approx(1.0)
    assert s0_out["role_diversity_count"] == 4
