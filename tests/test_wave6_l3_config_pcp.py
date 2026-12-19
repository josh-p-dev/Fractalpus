"""Verification suite for Wave 6A L3 config/schema/presets & 5x8 DRY PCP matrix (Epic #80, #81/#82)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402

ALL_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker")
ALL_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "researcher",
    "skeptic",
    "verifier",
)
PRESET_FILES: tuple[str, ...] = (
    "preset-balanced.json",
    "preset-budget-fast.json",
    "preset-frontier-heavy.json",
)
MAX_PCP_CHARS = 8192
MAX_L3_BYTES = 1500
MAX_SKEPTIC_CHARS = 1000


@pytest.fixture(autouse=True)
def _isolate_ambient_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent machine-local user configs and ambient env vars from leaking into tests."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
        "FRACTALPUS_PEER_SNIPER_EFFORT",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_WORKTREE_ROOT",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CURRENT_STATE_PATH",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_LEVEL",
        "PCP_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)


def _read(rel_path: str) -> str:
    p = REPO_ROOT / rel_path
    assert p.is_file(), f"Missing expected file: {rel_path}"
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Full 40/40 (5x8) PCP Render Matrix
# ---------------------------------------------------------------------------


def test_pcp_engine_valid_levels_is_5x8_matrix() -> None:
    assert pcp_engine.VALID_LEVELS == ALL_LEVELS
    assert len(pcp_engine.VALID_LEVELS) * len(pcp_engine.VALID_ROLES) == 40


@pytest.mark.parametrize("level", ALL_LEVELS)
@pytest.mark.parametrize("role", ALL_ROLES)
def test_pcp_40_of_40_renders_clean_within_budget(tmp_path: Path, level: str, role: str) -> None:
    res = pcp_engine.render_pcp(
        card={
            "conversation_id": f"wave6a-{level}-{role}",
            "level": level,
            "role": role,
            "slot": f"{level}_{role}",
            "workspace_root": str(tmp_path),
        },
        plugin_root=REPO_ROOT,
        workspace_root=tmp_path,
        checkpoint_count=2,
    )
    text = res["text"]
    assert text.strip(), f"Empty rendered PCP for ({level}, {role})"
    assert f"plugin:pcp/levels/{level}.md" in res["layers_loaded"], (
        f"Level layer missing for ({level}, {role}): {res['layers_loaded']}"
    )
    assert f"plugin:pcp/roles/{role}.md" in res["layers_loaded"], (
        f"Role layer missing for ({level}, {role}): {res['layers_loaded']}"
    )
    assert res["chars"] <= MAX_PCP_CHARS, (
        f"PCP for ({level}, {role}) exceeded {MAX_PCP_CHARS} chars: {res['chars']}"
    )
    assert res["truncated"] is False, f"PCP for ({level}, {role}) unexpectedly truncated"
    unrendered = re.findall(r"\{\{[^}]+\}\}", text)
    assert unrendered == [], f"Unrendered template placeholders in ({level}, {role}): {unrendered}"


# ---------------------------------------------------------------------------
# 2. L3 Level Normalization & Token Inference
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ("L3", "l3", "3", "level3", "level-3", "level_3"))
def test_normalize_level_maps_l3_variants(raw: str) -> None:
    assert pcp_engine.normalize_level(raw) == "l3"
    assert pcp_engine.normalize_level(raw, default="l0") == "l3"


@pytest.mark.parametrize(
    ("slot", "title", "expected"),
    (
        ("l3_impl_core", "", ("l3", "builder")),
        ("level-3-verifier", "", ("l3", "verifier")),
        ("level_3_docs", "Document API parity", ("l3", "coordinator")),
        ("slice_alpha", "Level3 skeptic audit", ("l3", "skeptic")),
        ("slice_sub", "L3 research scout", ("l3", "researcher")),
    ),
)
def test_infer_level_and_role_for_l3(slot: str, title: str, expected: tuple[str, str]) -> None:
    assert pcp_engine.infer_level_and_role(slot=slot, title=title) == expected


# ---------------------------------------------------------------------------
# 3. Level Contract & Role Budget Gates
# ---------------------------------------------------------------------------


def test_l2_contract_flips_to_atomic_l3_decomposition() -> None:
    text = _read("pcp/levels/l2.md")
    assert "Default to Atomic L3 Decomposition" in text
    assert "Mode A" in text
    assert "Mode B" in text
    assert re.search(r"brooks'?s\s+law", text, re.IGNORECASE)
    assert "1 file" in text and "sniper" in text.lower()
    assert re.search(r"independent\s+verifier\s+separation", text, re.IGNORECASE)
    assert "never grades its own edits" in text.lower()
    assert "fractalpus bus launch-one --level L3" in text
    assert 'swarm{action:"add"' in text
    assert "WHY Fractalpus Parallelism Works" in text


def test_l3_contract_size_content_and_hygiene() -> None:
    path = REPO_ROOT / "pcp" / "levels" / "l3.md"
    assert path.is_file(), "Missing pcp/levels/l3.md"
    raw_bytes = path.read_bytes()
    assert len(raw_bytes) < MAX_L3_BYTES, f"pcp/levels/l3.md too large: {len(raw_bytes)}B >= {MAX_L3_BYTES}B"
    text = raw_bytes.decode("utf-8")

    for required in (
        "{{MODEL_L3}}",
        "{{MODEL_L3_SUBAGENT}}",
        "{{MAX_SUBAGENTS_PER_L3}}",
        "fractalpus bus launch-one --level L3",
        "l3-impl",
        "l3-test",
        "l3-docs",
        "l3-verifier",
        "l3-skeptic",
        "L4",
        "l3_subagents_count",
        "independent_verifier_used",
        "delegation_mode",
        "fractalpus bus validate --kind done",
    ):
        assert required in text, f"pcp/levels/l3.md missing required token: {required!r}"

    leak_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\", re.IGNORECASE)),
        ("posix_home_path", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
        ("macos_user_path", re.compile(r"/Users/[a-zA-Z0-9._-]+/")),
        ("hardcoded_model_id", re.compile(r"\b(?:claude-|gpt-|gemini-)", re.IGNORECASE)),
        ("private_worktree_path", re.compile(r"Fractalpus-worktrees|Fractalpus-ops", re.IGNORECASE)),
    )
    for label, pat in leak_patterns:
        match = pat.search(text)
        assert match is None, f"pcp/levels/l3.md matched forbidden pattern {label}: {match.group(0)!r}"


def test_skeptic_role_trimmed_within_1000_chars() -> None:
    text = _read("pcp/roles/skeptic.md")
    assert len(text) <= MAX_SKEPTIC_CHARS, (
        f"pcp/roles/skeptic.md exceeds {MAX_SKEPTIC_CHARS} chars: {len(text)}"
    )


def test_l0_l1_l2_dry_topology_banner_uses_l3_vars() -> None:
    for lvl in ("l0.md", "l1.md", "l2.md"):
        text = _read(f"pcp/levels/{lvl}")
        assert "WHY Fractalpus Parallelism Works" in text, lvl
        assert "L0 -> L1 -> L2 -> L3 -> atomic subagents" in text, lvl
        for var in (
            "{{MAX_PARALLEL_L1}}",
            "{{MAX_PARALLEL_L2_PER_L1}}",
            "{{MAX_PARALLEL_L3_PER_L2}}",
            "{{MAX_SUBAGENTS_PER_L3}}",
        ):
            assert var in text, f"pcp/levels/{lvl} missing {var}"


# ---------------------------------------------------------------------------
# 4. Wave 6A Config / Schema / Presets / config_loader.py Lockstep
# ---------------------------------------------------------------------------


def test_wave6a_l3_config_schema_presets_and_loader_lockstep(tmp_path: Path) -> None:
    cfg = json.loads(_read("fractalpus.config.json"))
    schema = json.loads(_read("fractalpus.config.schema.json"))

    # Default config
    assert isinstance(cfg["models"].get("l3"), str) and cfg["models"]["l3"].strip()
    assert isinstance(cfg["models"].get("l3_subagent"), str) and cfg["models"]["l3_subagent"].strip()
    assert "level:l3" in cfg["github"]["labels"]["level"]
    topo = cfg["topology"]
    assert topo["fanout_law"]["L3"] == "swarm:subagent"
    assert isinstance(topo.get("max_parallel_l3_per_l2"), int) and topo["max_parallel_l3_per_l2"] >= 1
    assert isinstance(topo.get("max_subagents_per_l3"), int) and topo["max_subagents_per_l3"] >= 1
    assert isinstance(topo.get("l2_direct_edit_soft_limit"), int) and topo["l2_direct_edit_soft_limit"] >= 1
    assert topo.get("l2_enforce_mode") in ("off", "nudge", "strict")

    # JSON schema properties
    props = schema["properties"]
    assert "l3" in props["models"]["properties"]
    assert "l3_subagent" in props["models"]["properties"]
    topo_props = props["topology"]["properties"]
    assert "L3" in topo_props["fanout_law"]["properties"]
    for key in (
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
        "l2_direct_edit_soft_limit",
        "l2_enforce_mode",
    ):
        assert key in topo_props, f"Schema missing topology.properties.{key}"
    assert topo_props["l2_enforce_mode"]["enum"] == ["off", "nudge", "strict"]

    # Presets stay in lockstep
    for preset_name in PRESET_FILES:
        preset = json.loads(_read(f"examples/{preset_name}"))
        assert isinstance(preset["models"].get("l3"), str) and preset["models"]["l3"].strip(), preset_name
        assert isinstance(preset["models"].get("l3_subagent"), str) and preset["models"]["l3_subagent"].strip(), preset_name
        assert "level:l3" in preset["github"]["labels"]["level"], preset_name
        ptopo = preset["topology"]
        assert ptopo["fanout_law"]["L3"] == "swarm:subagent", preset_name
        for key in (
            "max_parallel_l3_per_l2",
            "max_subagents_per_l3",
            "l2_direct_edit_soft_limit",
            "l2_enforce_mode",
        ):
            assert key in ptopo, f"{preset_name} missing topology.{key}"

    # config_loader resolution & template_vars
    empty = tmp_path / "empty_ws"
    empty.mkdir()
    resolved_topo = config_loader.resolve_topology(cwd=empty)
    assert resolved_topo["fanout_law"]["L3"] == "swarm:subagent"
    assert resolved_topo["max_parallel_l3_per_l2"] == topo["max_parallel_l3_per_l2"]
    assert resolved_topo["max_subagents_per_l3"] == topo["max_subagents_per_l3"]
    assert resolved_topo["l2_direct_edit_soft_limit"] == topo["l2_direct_edit_soft_limit"]
    assert resolved_topo["l2_enforce_mode"] == topo["l2_enforce_mode"]

    tv = config_loader.template_vars(cwd=empty)
    for key in (
        "MODEL_L3",
        "MODEL_L3_SUBAGENT",
        "MAX_PARALLEL_L3_PER_L2",
        "MAX_SUBAGENTS_PER_L3",
    ):
        assert key in tv and tv[key].strip(), f"template_vars missing or empty: {key}"
