"""Comprehensive regression tests for Wave 7 polyglot onboarding defaults, Ghost Hands privacy rails,
doctor CRLF/dry-run handling, migrations lockstep, and brownfield /exorcise synergy.

Pure stdlib + pytest only. Zero sys.path mutations, zero unguarded `scripts` imports,
zero network calls, and zero writes to the repository tree.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest

from fractalpus import doctor
from fractalpus import polyglot_onboard as po
from fractalpus import self_host_dogfood as dogfood

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO_ROOT / "templates"
SKILLS_INIT_ORG = REPO_ROOT / "skills" / "init-org" / "SKILL.md"
AGENTS_TEMPLATE = TEMPLATES_DIR / "AGENTS.project.md.tmpl"
MISSION_TEMPLATE = TEMPLATES_DIR / "MISSION.json.tmpl"

TOPOLOGY_CONCURRENCY_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
    "max_workers_per_l2",
)
ALL_CONCURRENCY_KEYS: tuple[str, ...] = (
    *TOPOLOGY_CONCURRENCY_KEYS,
    "default_max_l2_per_l1",
)
GHOST_HANDS_GITIGNORE_PATTERNS: tuple[str, ...] = (
    ".ops/",
    ".ops/captures/",
    "*.cul-capture.png",
    "*.cul-capture.mp4",
)
BANNED_JEV_CLAIMS: tuple[str, ...] = (
    "local jev",
    "$0 jev",
)


def _load_script_module(module_name: str, rel_path: str) -> Any:
    """Load a module under scripts/ via importlib without mutating sys.path."""
    script_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Capture a complete {relative_posix_path: raw_bytes} snapshot of *root*."""
    snap: dict[str, bytes] = {}
    if not root.exists():
        return snap
    for path in sorted(root.rglob("*")):
        if path.is_file():
            snap[path.relative_to(root).as_posix()] = path.read_bytes()
    return snap


def _assert_all_six_unlimited_ops_cfg(ops_cfg: dict[str, Any]) -> None:
    """Assert all 6 concurrency keys in an ops config dict are strictly None."""
    topo = ops_cfg.get("topology")
    planning = ops_cfg.get("planning")
    assert isinstance(topo, dict), "Missing topology dict"
    assert isinstance(planning, dict), "Missing planning dict"
    for key in TOPOLOGY_CONCURRENCY_KEYS:
        assert key in topo, f"Missing topology.{key}"
        assert topo[key] is None, f"Expected topology.{key} to be None, got {topo[key]!r}"
    assert "default_max_l2_per_l1" in planning, "Missing planning.default_max_l2_per_l1"
    assert planning["default_max_l2_per_l1"] is None, (
        f"Expected planning.default_max_l2_per_l1 to be None, "
        f"got {planning['default_max_l2_per_l1']!r}"
    )


def _assert_ghost_hands_default_on(gh_cfg: dict[str, Any]) -> None:
    """Assert Ghost Hands config matches default-ON + Hard Privacy Rail contract."""
    assert isinstance(gh_cfg, dict)
    assert gh_cfg.get("enabled") is True
    assert gh_cfg.get("tier_a_autonomous") is True
    assert gh_cfg.get("tier_b_require_human_confirm") is True
    assert gh_cfg.get("hard_privacy_rail") is True
    assert gh_cfg.get("captures_outside_git") is True


def _assert_no_banned_jev_claims(text: str, label: str) -> None:
    lowered = text.lower()
    for phrase in BANNED_JEV_CLAIMS:
        assert phrase not in lowered, f"{label} contains forbidden claim {phrase!r}"


def _render_placeholders(text: str, replacements: dict[str, str]) -> str:
    rendered = text
    for key, value in replacements.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


# ---------------------------------------------------------------------------
# (a) Default downstream onboarding produces null (unlimited) for all 6 keys
# ---------------------------------------------------------------------------


def test_polyglot_default_unlimited_and_preview_zero_writes(tmp_path: Path) -> None:
    repo = tmp_path / "sample-py"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "sample-py"\n', encoding="utf-8")

    ops_cfg = po.synthesize_ops_config(repo)
    _assert_all_six_unlimited_ops_cfg(ops_cfg)

    before = _snapshot_tree(repo)
    preview = po.preview_onboarding(repo)
    after = _snapshot_tree(repo)
    assert after == before, "preview_onboarding must perform zero disk writes"
    _assert_all_six_unlimited_ops_cfg(preview["ops_config"])

    cfg_path = po.apply_onboarding(repo)
    assert cfg_path == repo / ".ops" / "fractalpus.json"
    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    _assert_all_six_unlimited_ops_cfg(written)


def test_quick_onboard_default_unlimited_api_and_cli(tmp_path: Path) -> None:
    quick_onboard = _load_script_module("_test_quick_onboard_a", "scripts/quick_onboard.py")

    repo_api = tmp_path / "api-repo"
    repo_api.mkdir()
    result = quick_onboard.quick_onboard_repo(repo_api)
    assert result["ok"] is True
    cfg_api = json.loads((repo_api / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    mission_api = json.loads((repo_api / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    _assert_all_six_unlimited_ops_cfg(cfg_api)
    assert mission_api["parallelism"]["mode"] == "unlimited"
    for key in ALL_CONCURRENCY_KEYS:
        assert key in mission_api["parallelism"]
        assert mission_api["parallelism"][key] is None

    repo_cli = tmp_path / "cli-repo"
    repo_cli.mkdir()
    rc = quick_onboard.main(["--repo", str(repo_cli), "--json"])
    assert rc == 0
    cfg_cli = json.loads((repo_cli / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    mission_cli = json.loads((repo_cli / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    _assert_all_six_unlimited_ops_cfg(cfg_cli)
    for key in ALL_CONCURRENCY_KEYS:
        assert mission_cli["parallelism"][key] is None


def test_mission_template_renders_unlimited_and_ghost_hands_on() -> None:
    replacements = {
        "PROJECT_NAME": "demo-proj",
        "REPO_SLUG": "org/demo-proj",
        "SCOPE_REPO": ".",
        "MISSION_TEXT": "Ship clean automation.",
        "CREATED_AT": "2026-01-01T00:00:00Z",
        "MODEL_L0": "gemini-4-neon-high",
        "MODEL_L1": "gemini-helium-high",
        "MODEL_L2": "gemini-helium-medium",
        "MODEL_WORKER": "gemini-helium-low",
    }
    raw = MISSION_TEMPLATE.read_text(encoding="utf-8")
    rendered = _render_placeholders(raw, replacements)
    assert "{{" not in rendered and "}}" not in rendered
    payload = json.loads(rendered)
    parallelism = payload["parallelism"]
    assert parallelism["mode"] == "unlimited"
    for key in ALL_CONCURRENCY_KEYS:
        assert key in parallelism
        assert parallelism[key] is None
    assert payload["ghost_hands"]["enabled"] is True


def test_agents_template_placeholders_and_policy_coverage() -> None:
    replacements = {
        "PROJECT_NAME": "demo-proj",
        "MODEL_L0": "gemini-4-neon-high",
        "MODEL_L1": "gemini-helium-high",
        "MODEL_L2": "gemini-helium-medium",
        "MODEL_WORKER": "gemini-helium-low",
    }
    raw = AGENTS_TEMPLATE.read_text(encoding="utf-8")
    rendered = _render_placeholders(raw, replacements)
    assert not re.search(r"\{\{[A-Z0-9_]+\}\}", rendered), (
        f"Unrendered placeholders remain in AGENTS.project.md.tmpl: {rendered}"
    )
    for key in TOPOLOGY_CONCURRENCY_KEYS:
        assert f"topology.{key}=unlimited" in rendered
    assert "planning.default_max_l2_per_l1=unlimited" in rendered
    assert "Ghost Hands (Default-ON" in rendered
    assert "Hard Privacy Rail" in rendered
    assert "Hosted-Jev Honesty" in rendered
    assert "jev-1.16.0" in rendered
    _assert_no_banned_jev_claims(rendered, "templates/AGENTS.project.md.tmpl")


# ---------------------------------------------------------------------------
# (b) Interactive & CLI custom-limit overrides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("unlimited", None),
        ("UNLIMITED", None),
        ("none", None),
        ("null", None),
        (0, None),
        ("0", None),
        (1, 1),
        (7, 7),
        ("4", 4),
        (" 12 ", 12),
        ("+3", 3),
    ],
)
def test_parse_concurrency_limit_valid(raw: Any, expected: int | None) -> None:
    assert po.parse_concurrency_limit(raw) == expected


@pytest.mark.parametrize("bad_value", [True, False, -1, "-2", 1.5, "1.5", "abc", "inf"])
def test_parse_concurrency_limit_invalid(bad_value: Any) -> None:
    with pytest.raises(ValueError):
        po.parse_concurrency_limit(bad_value)


@pytest.mark.parametrize("accept_input", ["", "y"])
def test_prompt_concurrency_preferences_accepts_unlimited_default(accept_input: str) -> None:
    answers = iter([accept_input])
    lines: list[str] = []
    result = po.prompt_concurrency_preferences(
        input_fn=lambda _prompt: next(answers),
        output_fn=lines.append,
    )
    assert result == {key: None for key in ALL_CONCURRENCY_KEYS}
    combined = "\n".join(lines).lower()
    assert "unlimited" in combined
    assert "extremely highly recommended" in combined


@pytest.mark.parametrize("custom_choice", ["n", "custom"])
def test_prompt_concurrency_preferences_custom_limits(custom_choice: str) -> None:
    answers = iter(
        [
            custom_choice,
            "4",          # max_parallel_l1
            "unlimited",  # max_parallel_l2_per_l1
            "3",          # max_parallel_l3_per_l2
            "",           # max_subagents_per_l3
            "8",          # max_workers_per_l2
            "2",          # default_max_l2_per_l1
        ]
    )
    lines: list[str] = []
    result = po.prompt_concurrency_preferences(
        input_fn=lambda _prompt: next(answers),
        output_fn=lines.append,
    )
    assert result == {
        "max_parallel_l1": 4,
        "max_parallel_l2_per_l1": None,
        "max_parallel_l3_per_l2": 3,
        "max_subagents_per_l3": None,
        "max_workers_per_l2": 8,
        "default_max_l2_per_l1": 2,
    }


def test_polyglot_cli_and_subprocess_custom_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "poly-cli"
    repo.mkdir()
    cli_flags = [
        "--repo", str(repo),
        "--max-parallel-l1", "2",
        "--max-parallel-l2-per-l1", "3",
        "--max-parallel-l3-per-l2", "4",
        "--max-subagents-per-l3", "5",
        "--max-workers-per-l2", "6",
        "--default-max-l2-per-l1", "7",
    ]
    assert po.main(cli_flags) == 0
    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["topology"] == {
        "max_parallel_l1": 2,
        "max_parallel_l2_per_l1": 3,
        "max_parallel_l3_per_l2": 4,
        "max_subagents_per_l3": 5,
        "max_workers_per_l2": 6,
    }
    assert cfg["planning"]["default_max_l2_per_l1"] == 7

    # Invalid flag returns exit code 2 without crashing.
    bad_repo = tmp_path / "poly-bad"
    bad_repo.mkdir()
    assert po.main(["--repo", str(bad_repo), "--max-parallel-l1", "-5"]) == 2

    # Interactive mode via monkeypatched sys.stdin (since input_fn=input binds at def time).
    repo_interactive = tmp_path / "poly-interactive"
    repo_interactive.mkdir()
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n5\n\n2\nunlimited\n9\n3\n"))
    assert po.main(["--repo", str(repo_interactive), "--interactive"]) == 0
    interactive_cfg = json.loads(
        (repo_interactive / ".ops" / "fractalpus.json").read_text(encoding="utf-8")
    )
    assert interactive_cfg["topology"] == {
        "max_parallel_l1": 5,
        "max_parallel_l2_per_l1": None,
        "max_parallel_l3_per_l2": 2,
        "max_subagents_per_l3": None,
        "max_workers_per_l2": 9,
    }
    assert interactive_cfg["planning"]["default_max_l2_per_l1"] == 3

    # Real subprocess invocation via python -B -m fractalpus.polyglot_onboard.
    repo_sub = tmp_path / "poly-sub"
    repo_sub.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.polyglot_onboard",
            "--repo",
            str(repo_sub),
            "--max-parallel-l1",
            "3",
            "--max-parallel-l2-per-l1",
            "unlimited",
            "--default-max-l2-per-l1",
            "2",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    sub_cfg = json.loads((repo_sub / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert sub_cfg["topology"]["max_parallel_l1"] == 3
    assert sub_cfg["topology"]["max_parallel_l2_per_l1"] is None
    assert sub_cfg["planning"]["default_max_l2_per_l1"] == 2


def test_quick_onboard_cli_and_interactive_custom_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quick_onboard = _load_script_module("_test_quick_onboard_b", "scripts/quick_onboard.py")

    repo = tmp_path / "qo-custom"
    repo.mkdir()
    rc = quick_onboard.main(
        [
            "--repo", str(repo),
            "--max-parallel-l1", "2",
            "--max-parallel-l2-per-l1", "4",
            "--max-parallel-l3-per-l2", "3",
            "--max-subagents-per-l3", "6",
            "--max-workers-per-l2", "5",
            "--default-max-l2-per-l1", "2",
        ]
    )
    assert rc == 0
    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    mission = json.loads((repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    assert cfg["topology"] == {
        "max_parallel_l1": 2,
        "max_parallel_l2_per_l1": 4,
        "max_parallel_l3_per_l2": 3,
        "max_subagents_per_l3": 6,
        "max_workers_per_l2": 5,
    }
    assert cfg["planning"]["default_max_l2_per_l1"] == 2
    assert mission["parallelism"]["mode"] == "custom"
    assert mission["parallelism"]["max_parallel_l1"] == 2
    assert mission["parallelism"]["default_max_l2_per_l1"] == 2

    repo_interactive = tmp_path / "qo-interactive"
    repo_interactive.mkdir()
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n3\nunlimited\n2\n\n7\n1\n"))
    assert quick_onboard.main(["--repo", str(repo_interactive), "--interactive"]) == 0
    i_cfg = json.loads(
        (repo_interactive / ".ops" / "fractalpus.json").read_text(encoding="utf-8")
    )
    i_mission = json.loads(
        (repo_interactive / ".ops" / "MISSION.json").read_text(encoding="utf-8")
    )
    assert i_cfg["topology"]["max_parallel_l1"] == 3
    assert i_cfg["topology"]["max_parallel_l2_per_l1"] is None
    assert i_cfg["topology"]["max_parallel_l3_per_l2"] == 2
    assert i_cfg["topology"]["max_subagents_per_l3"] is None
    assert i_cfg["topology"]["max_workers_per_l2"] == 7
    assert i_cfg["planning"]["default_max_l2_per_l1"] == 1
    assert i_mission["parallelism"]["mode"] == "custom"


# ---------------------------------------------------------------------------
# (c) Ghost Hands default-ON + Hard Privacy .gitignore rules
# ---------------------------------------------------------------------------


def test_ghost_hands_default_on_and_gitignore_idempotent_and_dry_run(tmp_path: Path) -> None:
    quick_onboard = _load_script_module("_test_quick_onboard_c", "scripts/quick_onboard.py")

    # polyglot_onboard: dry-run performs zero writes.
    poly_dry = tmp_path / "poly-dry"
    poly_dry.mkdir()
    assert po.main(["--repo", str(poly_dry), "--dry-run"]) == 0
    assert _snapshot_tree(poly_dry) == {}

    # polyglot_onboard: apply stamps Ghost Hands + privacy gitignore idempotently.
    poly_repo = tmp_path / "poly-gh"
    poly_repo.mkdir()
    (poly_repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
    cfg_path = po.apply_onboarding(poly_repo)
    poly_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    _assert_ghost_hands_default_on(poly_cfg["ghost_hands"])
    gi_text_1 = (poly_repo / ".gitignore").read_text(encoding="utf-8")
    assert "dist/" in gi_text_1
    for pattern in GHOST_HANDS_GITIGNORE_PATTERNS:
        assert gi_text_1.splitlines().count(pattern) == 1

    # Second run is strictly idempotent.
    po.apply_onboarding(poly_repo)
    gi_text_2 = (poly_repo / ".gitignore").read_text(encoding="utf-8")
    assert gi_text_2 == gi_text_1
    gi_res = po.ensure_ghost_hands_gitignore(poly_repo, dry_run=False)
    assert gi_res["updated"] is False
    assert gi_res["patterns_added"] == []

    # quick_onboard: dry-run performs zero writes.
    qo_dry = tmp_path / "qo-dry"
    qo_dry.mkdir()
    dry_res = quick_onboard.quick_onboard_repo(qo_dry, dry_run=True)
    assert dry_res["dry_run"] is True
    assert _snapshot_tree(qo_dry) == {}

    # quick_onboard: apply stamps Ghost Hands + privacy gitignore idempotently.
    qo_repo = tmp_path / "qo-gh"
    qo_repo.mkdir()
    res1 = quick_onboard.quick_onboard_repo(qo_repo)
    assert res1["gitignore_updated"] is True
    qo_cfg = json.loads((qo_repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    _assert_ghost_hands_default_on(qo_cfg["ghost_hands"])
    qo_gi_1 = (qo_repo / ".gitignore").read_text(encoding="utf-8")
    for pattern in GHOST_HANDS_GITIGNORE_PATTERNS:
        assert qo_gi_1.splitlines().count(pattern) == 1

    res2 = quick_onboard.quick_onboard_repo(qo_repo)
    assert res2["gitignore_updated"] is False
    assert res2["gitignore_patterns_added"] == []
    assert (qo_repo / ".gitignore").read_text(encoding="utf-8") == qo_gi_1

    # Generated AGENTS.md and shipped templates/skill contain zero banned Jev claims.
    _assert_no_banned_jev_claims((qo_repo / "AGENTS.md").read_text(encoding="utf-8"), "generated AGENTS.md")
    _assert_no_banned_jev_claims(AGENTS_TEMPLATE.read_text(encoding="utf-8"), "templates/AGENTS.project.md.tmpl")
    _assert_no_banned_jev_claims(MISSION_TEMPLATE.read_text(encoding="utf-8"), "templates/MISSION.json.tmpl")
    _assert_no_banned_jev_claims(SKILLS_INIT_ORG.read_text(encoding="utf-8"), "skills/init-org/SKILL.md")


# ---------------------------------------------------------------------------
# (d) doctor --dry-run, CRLF receipt handling, Ghost Hands & parallelism audit
# ---------------------------------------------------------------------------


def test_doctor_dry_run_zero_writes_and_crlf_normalization(tmp_path: Path) -> None:
    repo = tmp_path / "doc-repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    jev_path = ops / "jev_receipts.jsonl"
    het_path = ops / "heterarchy.jsonl"
    crlf_payload = b'{"ok": true}\r\n{"ok": false}\r\n'
    jev_path.write_bytes(crlf_payload)
    het_path.write_bytes(crlf_payload)
    current_md = ops / "CURRENT.md"
    assert not current_md.exists()

    before = _snapshot_tree(repo)
    report_dry = doctor.run_doctor(repo, fix=True, dry_run=True)
    assert report_dry["dry_run"] is True
    assert _snapshot_tree(repo) == before
    assert b"\r\n" in jev_path.read_bytes()
    assert b"\r\n" in het_path.read_bytes()
    assert not current_md.exists()

    rc_dry = doctor.main(["--fix", "--dry-run", "--repo", str(repo), "--json"])
    assert isinstance(rc_dry, int)
    assert _snapshot_tree(repo) == before

    # Explicit normalize_crlf_receipts(dry_run=False) normalizes both files.
    norm_res = doctor.normalize_crlf_receipts(repo, dry_run=False)
    assert len(norm_res["crlf_files"]) == 2
    assert len(norm_res["normalized_files"]) == 2
    assert b"\r\n" not in jev_path.read_bytes()
    assert b"\r\n" not in het_path.read_bytes()
    assert jev_path.read_bytes() == b'{"ok": true}\n{"ok": false}\n'
    assert het_path.read_bytes() == b'{"ok": true}\n{"ok": false}\n'

    # Also confirm doctor.run_doctor(fix=True, dry_run=False) normalizes CRLF receipts.
    jev_path.write_bytes(crlf_payload)
    het_path.write_bytes(crlf_payload)
    doctor.run_doctor(repo, fix=True, dry_run=False, check="lease.heterarchy_audit")
    assert b"\r\n" not in jev_path.read_bytes()
    assert b"\r\n" not in het_path.read_bytes()


def test_doctor_parallelism_audit_and_schema_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "doc-topo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {key: None for key in TOPOLOGY_CONCURRENCY_KEYS},
                "planning": {"default_max_l2_per_l1": None},
                "ghost_hands": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".ops/\n.ops/captures/\n", encoding="utf-8")

    unlim = doctor.audit_topology_parallelism(repo)
    assert unlim["mode"] == "unlimited (recommended)"
    assert unlim["all_unlimited"] is True
    unlim_report = doctor.run_doctor(repo, check="config.schema_valid")
    assert unlim_report["checks"][0]["evidence"]["topology_parallelism"]["mode"] == "unlimited (recommended)"

    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {"max_parallel_l1": 3, "max_workers_per_l2": None},
                "planning": {"default_max_l2_per_l1": 2},
            }
        ),
        encoding="utf-8",
    )
    custom = doctor.audit_topology_parallelism(repo)
    assert custom["mode"] == "custom_limits"
    assert custom["all_unlimited"] is False
    assert custom["custom_limits"] == {
        "topology.max_parallel_l1": 3,
        "planning.default_max_l2_per_l1": 2,
    }
    custom_report = doctor.run_doctor(repo, check="config.schema_valid")
    assert custom_report["checks"][0]["evidence"]["topology_parallelism"]["mode"] == "custom_limits"


def test_doctor_ghost_hands_headless_ci_safe_and_check_ids_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "organ.runtime_activation" in doctor.CHECK_IDS
    assert len(doctor.CHECK_IDS) >= 21
    assert len(set(doctor.CHECK_IDS)) == len(doctor.CHECK_IDS)

    repo = tmp_path / "doc-gh"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"ghost_hands": {"enabled": True, "hard_privacy_rail": True}}),
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".ops/\n.ops/captures/\n", encoding="utf-8")

    real_which = shutil.which

    def _mock_which(name: str) -> str | None:
        if name == "git":
            return real_which("git") or "/usr/bin/git"
        if name == "gh":
            return real_which("gh") or "/usr/bin/gh"
        return None

    monkeypatch.setattr(shutil, "which", _mock_which)
    monkeypatch.setattr(doctor, "_find_ghost_hands_binary", lambda _name: None)
    monkeypatch.setattr(
        doctor,
        "_probe_browser_cdp",
        lambda: {"available": False, "executable": None, "cdp_url": None},
    )

    gh_audit = doctor.audit_ghost_hands_readiness(repo)
    assert gh_audit["config"]["enabled"] is True
    assert gh_audit["hard_privacy_gitignore"]["covered"] is True
    assert gh_audit["binaries_available"] is False
    assert gh_audit["browser_cdp"]["available"] is False
    assert gh_audit["headless_ci_safe"] is True
    assert gh_audit["ready"] is True

    report = doctor.run_doctor(repo, check="prereq.toolchains")
    check = report["checks"][0]
    assert check["id"] == "prereq.toolchains"
    assert check["status"] == "ok"
    assert check["evidence"]["ghost_hands"]["headless_ci_safe"] is True


# ---------------------------------------------------------------------------
# (e) Zero stray hardcoded slot caps & self-host dogfood checks
# ---------------------------------------------------------------------------


def test_zero_hardcoded_numeric_slot_caps_in_templates_and_skill() -> None:
    cap_re = re.compile(
        r"(?:" + "|".join(ALL_CONCURRENCY_KEYS) + r")[\"'`]?\s*[:=]\s*`?\d+",
        re.IGNORECASE,
    )
    for path in (AGENTS_TEMPLATE, MISSION_TEMPLATE, SKILLS_INIT_ORG):
        text = path.read_text(encoding="utf-8")
        hits = cap_re.findall(text)
        assert not hits, f"Found hardcoded numeric slot cap(s) in {path.name}: {hits}"


def test_self_host_dogfood_onboarding_and_six_stages(tmp_path: Path) -> None:
    ops_live = tmp_path / "ops-live"
    receipt = dogfood.verify_downstream_onboarding_defaults(
        ops_live,
        live_mode=True,
        repo_root=REPO_ROOT,
    )
    assert receipt.status == "ok", f"error={receipt.error}, metrics={receipt.metrics}"
    assert receipt.metrics["all_6_concurrency_keys_unlimited"] is True
    assert receipt.metrics["ghost_hands_default_on"] is True
    assert receipt.metrics["gitignore_hard_privacy_ok"] is True
    assert receipt.metrics["doctor_clean_ok"] is True
    assert receipt.metrics["pythonpath_empty_subprocess_ok"] is True

    ops_cycle = tmp_path / "ops-cycle"
    report = dogfood.run_self_host_dogfood_cycle(REPO_ROOT, ops_cycle, live_mode=False)
    assert len(report.stages) == 6
    onboard_summary = report.honesty_ladder["downstream_onboarding_checks"]
    assert onboard_summary["status"] == "ok"
    assert onboard_summary["metrics"]["all_6_concurrency_keys_unlimited"] is True
    assert onboard_summary["metrics"]["ghost_hands_default_on"] is True
    assert onboard_summary["metrics"]["gitignore_hard_privacy_ok"] is True


# ---------------------------------------------------------------------------
# (f) scripts/migrations.py lockstep + dynamic concurrency & Ghost Hands render
# ---------------------------------------------------------------------------


def test_migrations_managed_block_lockstep_and_dynamic_render() -> None:
    migrations = _load_script_module("_test_migrations_f", "scripts/migrations.py")
    default_cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))

    tmpl_text = AGENTS_TEMPLATE.read_text(encoding="utf-8").replace("\r\n", "\n")
    rendered_tmpl = _render_placeholders(
        tmpl_text,
        {
            "PROJECT_NAME": "TestProj",
            "MODEL_L0": default_cfg["models"]["l0"],
            "MODEL_L1": default_cfg["models"]["l1"],
            "MODEL_L2": default_cfg["models"]["l2"],
            "MODEL_WORKER": default_cfg["models"]["worker"],
        },
    )
    start_marker = migrations.AGENTS_MANAGED_START
    end_marker = migrations.AGENTS_MANAGED_END
    start_idx = rendered_tmpl.index(start_marker)
    end_idx = rendered_tmpl.index(end_marker) + len(end_marker)
    expected_block = rendered_tmpl[start_idx:end_idx]

    actual_block = migrations.render_managed_agents_block(default_cfg, plugin_root=REPO_ROOT)
    assert actual_block == expected_block

    custom_cfg = {
        "topology": {"max_parallel_l1": 4},
        "planning": {"default_max_l2_per_l1": 2},
        "ghost_hands": {"enabled": False},
    }
    custom_block = migrations.render_managed_agents_block(custom_cfg, plugin_root=REPO_ROOT)
    assert "`topology.max_parallel_l1=4`" in custom_block
    assert "`planning.default_max_l2_per_l1=2`" in custom_block
    assert "`topology.max_parallel_l2_per_l1=unlimited` (`null`)" in custom_block
    assert "Ghost Hands (Disabled, `ghost_hands.enabled: false`)" in custom_block


# ---------------------------------------------------------------------------
# (g) Brownfield /exorcise synergy (L0 Programs-vs-Intelligence Law)
# ---------------------------------------------------------------------------


def _assert_zero_exorcist_imports(rel_path: str) -> None:
    source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "exorcist" in alias.name:
                    hits.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = [alias.name for alias in node.names]
            if "exorcist" in mod or "exorcist" in names:
                hits.append(f"line {node.lineno}: from {mod} import {', '.join(names)}")
    assert not hits, f"Forbidden fractalpus.exorcist import(s) in {rel_path}: {hits}"


def test_greenfield_and_brownfield_exorcise_synergy(tmp_path: Path) -> None:
    quick_onboard = _load_script_module("_test_quick_onboard_g", "scripts/quick_onboard.py")

    # 1. Clean empty greenfield directory.
    greenfield = tmp_path / "greenfield"
    greenfield.mkdir()
    gf_detect = po.detect_brownfield_repo(greenfield)
    assert gf_detect["is_brownfield"] is False
    assert gf_detect["exorcise_recommended"] is False
    assert gf_detect["hint"] is None
    gf_preview = po.preview_onboarding(greenfield)
    assert gf_preview["hints"] == []
    assert gf_preview["brownfield_exorcise_hint"] is None
    assert gf_preview["cold_health"]["warn_count"] == 0
    gf_qo = quick_onboard.quick_onboard_repo(greenfield)
    assert not any("exorcise" in h.lower() and "brownfield" in h.lower() for h in gf_qo["hints"])
    assert gf_qo["brownfield_exorcise_hint"] is None
    assert gf_qo["warnings"] == []
    assert len(gf_qo["created_files"]) == 4

    # 2. Brownfield repo with ZERO agent-rule files.
    bf_no_rules = tmp_path / "bf-no-rules"
    (bf_no_rules / "src").mkdir(parents=True)
    (bf_no_rules / "pyproject.toml").write_text('[project]\nname = "bf-app"\n', encoding="utf-8")
    (bf_no_rules / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    bf_detect = po.detect_brownfield_repo(bf_no_rules)
    assert bf_detect["is_brownfield"] is True
    assert bf_detect["exorcise_recommended"] is True
    assert bf_detect["existing_rule_files"] == []
    assert bf_detect["slash_command"] == "/exorcise"
    assert bf_detect["command"] == "python -B -m fractalpus.exorcist"
    assert isinstance(bf_detect["hint"], str) and bf_detect["hint"].strip()

    bf_preview = po.preview_onboarding(bf_no_rules)
    assert bf_preview["hints"] == [bf_detect["hint"]]
    assert bf_preview["brownfield_exorcise_hint"]["is_brownfield"] is True
    assert bf_preview["cold_health"]["warn_count"] == 0

    bf_qo = quick_onboard.quick_onboard_repo(bf_no_rules)
    assert bf_detect["hint"] in bf_qo["hints"]
    assert bf_qo["brownfield_exorcise_hint"]["is_brownfield"] is True
    assert bf_qo["warnings"] == []

    # 3. Brownfield repo with a tiny 2-line CLAUDE.md (proves zero size/regex gate).
    bf_tiny_rule = tmp_path / "bf-tiny-rule"
    bf_tiny_rule.mkdir()
    (bf_tiny_rule / "CLAUDE.md").write_text("# Rules\nBe concise.\n", encoding="utf-8")
    tiny_detect = po.detect_brownfield_repo(bf_tiny_rule)
    assert tiny_detect["is_brownfield"] is True
    assert tiny_detect["exorcise_recommended"] is True
    assert "CLAUDE.md" in tiny_detect["existing_rule_files"]
    assert isinstance(tiny_detect["hint"], str) and tiny_detect["hint"].strip()
    tiny_preview = po.preview_onboarding(bf_tiny_rule)
    assert tiny_preview["cold_health"]["warn_count"] == 0
    tiny_qo = quick_onboard.quick_onboard_repo(bf_tiny_rule)
    assert tiny_detect["hint"] in tiny_qo["hints"]
    assert tiny_qo["warnings"] == []

    # 4. Zero imports of fractalpus.exorcist in onboarders.
    _assert_zero_exorcist_imports("fractalpus/polyglot_onboard.py")
    _assert_zero_exorcist_imports("scripts/quick_onboard.py")

    # 5. skills/init-org/SKILL.md mentions /exorcise and module command, never backticked CLI alias.
    skill_text = SKILLS_INIT_ORG.read_text(encoding="utf-8")
    assert "/exorcise" in skill_text
    assert "python -B -m fractalpus.exorcist" in skill_text
    assert "`fractalpus exorcise`" not in skill_text
