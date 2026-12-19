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


# ---------------------------------------------------------------------------
# 5. Wave 7C S1 — Single-Index $ref Dedup & Astra Audit Regressions
# ---------------------------------------------------------------------------

_DUPLICATED_FORBIDDEN_KEYS = (
    "custom_layers",
    "title",
    "brief_file",
    "child_manifest",
    "deliverable_path",
    "done_sentinel",
    "handoff_file",
    "created_utc",
    "updated_utc",
)
_POINTER_IDENTITY_KEYS = (
    "conversation_id",
    "workspace_root",
    "level",
    "role",
    "slot",
    "epic_issue",
    "ticket_issue",
    "parent_conversation_id",
    "custom_pins",
)


def test_single_index_ref_dedup_across_n_shifts(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    shifts_dir = tmp_path / "shifts"
    n_shifts = 5
    secondary_count = 0
    duplicate_full_count = 0

    for i in range(n_shifts):
        cid = f"shift-cid-{i}"
        out_card = tmp_path / f"out_{i}" / "card.json"
        art_dir = tmp_path / f"art_{i}"
        canonical = shifts_dir / f"{cid}.json"

        card, _ = pcp_engine.mint_shift_card(
            conversation_id=cid,
            level="L3",
            role="builder",
            slot=f"l3_slice_{i}",
            title=f"Slice {i} title",
            parent_conversation_id=f"parent-{i}",
            workspace_root=ws,
            brief_file=f"brief_{i}.md",
            child_manifest=f"manifest_{i}.json",
            deliverable_path=f"out_{i}.md",
            done_sentinel=f"DONE_{i}",
            handoff_file=f"handoff_{i}.md",
            epic_issue=110,
            ticket_issue=111 + i,
            custom_layers=[f"inline layer {i}"],
            custom_pins=[f"pin-{i}"],
            output_card=out_card,
            shifts_dir=shifts_dir,
            artifact_dir=art_dir,
            strict_index=True,
        )
        assert card["conversation_id"] == cid

        full_data = json.loads(canonical.read_text(encoding="utf-8"))
        assert "$ref" not in full_data
        for key in ("custom_layers", "custom_pins", "title", "brief_file"):
            assert key in full_data and full_data[key]

        for sec_path in (out_card, art_dir / "scratch" / "pcp_card.json"):
            secondary_count += 1
            sec_data = json.loads(sec_path.read_text(encoding="utf-8"))
            assert sec_data.get("$ref") == str(canonical.resolve())
            for key in _POINTER_IDENTITY_KEYS:
                assert key in sec_data, f"Missing identity key {key} in pointer {sec_path}"
            assert sec_data["parent_conversation_id"] == f"parent-{i}"
            assert sec_data["custom_pins"] == [f"pin-{i}"]
            for key in _DUPLICATED_FORBIDDEN_KEYS:
                if key in sec_data:
                    duplicate_full_count += 1
                assert key not in sec_data, f"Pointer {sec_path} duplicated full key {key}"

    ratio = duplicate_full_count / secondary_count
    assert ratio == 0.0 and ratio <= 0.05


def test_ref_dereference_and_pin_update_preserves_pointers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    shifts_dir = tmp_path / "shifts"
    out_card = tmp_path / "out" / "card.json"
    art_dir = tmp_path / "art"
    cid = "cid-ref-pin"
    canonical = (shifts_dir / f"{cid}.json").resolve()
    monkeypatch.setenv("FRACTALPUS_SHIFTS_DIR", str(shifts_dir))

    pcp_engine.mint_shift_card(
        conversation_id=cid,
        level="L3",
        role="builder",
        slot="l3_pin_test",
        title="Pin test title",
        workspace_root=ws,
        brief_file="brief.md",
        epic_issue=110,
        ticket_issue=111,
        custom_layers=["custom layer text"],
        custom_pins=["INITIAL_PIN"],
        output_card=out_card,
        shifts_dir=shifts_dir,
        artifact_dir=art_dir,
        strict_index=True,
    )

    # resolve_shift_card dereferences $ref transparently and returns canonical path
    resolved, source, existing_path = pcp_engine.resolve_shift_card(
        conversation_id=cid,
        cwd=ws,
        explicit_card=out_card,
    )
    assert source == "explicit_card"
    assert existing_path is not None and existing_path.resolve() == canonical
    assert resolved["custom_pins"] == ["INITIAL_PIN"]
    assert resolved["title"] == "Pin test title"

    # cmd_pin via artifact_dir updates canonical target and keeps secondary pointers intact
    rc = pcp_engine.main(["pin", "ADDED_PIN", "--conversation-id", cid, "--artifact-dir", str(art_dir), "--cwd", str(ws)])
    assert rc == 0

    canonical_after = json.loads(canonical.read_text(encoding="utf-8"))
    assert canonical_after["custom_pins"] == ["INITIAL_PIN", "ADDED_PIN"]

    for sec_path in (out_card, art_dir / "scratch" / "pcp_card.json"):
        sec_data = json.loads(sec_path.read_text(encoding="utf-8"))
        assert sec_data.get("$ref") == str(canonical)
        for key in _DUPLICATED_FORBIDDEN_KEYS:
            assert key not in sec_data

    # Local pointer override (sniper/level) is preserved while canonical custom_pins wins
    art_card = art_dir / "scratch" / "pcp_card.json"
    ptr_data = json.loads(art_card.read_text(encoding="utf-8"))
    ptr_data["sniper"] = True
    ptr_data["level"] = "level-3"
    art_card.write_text(json.dumps(ptr_data), encoding="utf-8")

    overlaid, _, overlaid_path = pcp_engine.resolve_shift_card(
        conversation_id=cid,
        cwd=ws,
        explicit_card=art_card,
    )
    assert overlaid_path is not None and overlaid_path.resolve() == canonical
    assert overlaid["sniper"] is True
    assert overlaid["level"] == "level-3"
    assert overlaid["custom_pins"] == ["INITIAL_PIN", "ADDED_PIN"]


def test_ref_missing_and_cyclic_degrade_safely(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()

    # Missing target skips broken candidate and falls through to interactive_default
    dangling = tmp_path / "dangling.json"
    missing_target = tmp_path / "does_not_exist.json"
    dangling.write_text(
        json.dumps({"$ref": str(missing_target), "conversation_id": "c1", "workspace_root": str(ws), "level": "L3"}),
        encoding="utf-8",
    )
    card_m, src_m, path_m = pcp_engine.resolve_shift_card(conversation_id="c1", cwd=ws, explicit_card=dangling)
    assert src_m == "interactive_default"
    assert path_m is None
    assert card_m["conversation_id"] == "c1"

    # Cyclic target: a -> b -> a skips broken candidate and _follow_ref_for_write raises ValueError
    card_a = tmp_path / "a.json"
    card_b = tmp_path / "b.json"
    card_a.write_text(
        json.dumps({"$ref": str(card_b), "conversation_id": "cyc", "workspace_root": str(ws), "level": "L3"}),
        encoding="utf-8",
    )
    card_b.write_text(
        json.dumps({"$ref": str(card_a), "conversation_id": "cyc", "workspace_root": str(ws), "level": "L3"}),
        encoding="utf-8",
    )
    card_c, src_c, path_c = pcp_engine.resolve_shift_card(conversation_id="cyc", cwd=ws, explicit_card=card_a)
    assert src_c == "interactive_default"
    assert path_c is None
    assert card_c["conversation_id"] == "cyc"

    with pytest.raises(ValueError):
        pcp_engine._follow_ref_for_write(card_a)


def test_no_cid_mint_writes_full_card_without_ref(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    out_card = tmp_path / "standalone_card.json"
    pcp_engine.mint_shift_card(
        conversation_id="",
        level="L3",
        role="builder",
        slot="standalone",
        title="No CID shift",
        workspace_root=ws,
        brief_file="brief.md",
        custom_layers=["layer-a"],
        custom_pins=["pin-a"],
        output_card=out_card,
    )
    data = json.loads(out_card.read_text(encoding="utf-8"))
    assert "$ref" not in data
    assert data["title"] == "No CID shift"
    assert data["custom_pins"] == ["pin-a"]
    assert data["custom_layers"] == ["layer-a"]


def test_astra_p1_d5_dynamic_runtime_shift_budgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_load_config(*args, **kwargs):
        return {
            "shift_budgets": {
                "max_pcp_chars": 1024,
                "max_single_pin_chars": 20,
                "pcp_rotation_compactions": 5,
            }
        }

    monkeypatch.setattr(config_loader, "load_config", _fake_load_config)

    res = pcp_engine.render_pcp(
        card={"level": "l3", "custom_pins": ["A" * 50]},
        workspace_root=tmp_path,
        checkpoint_count=4,
    )
    assert res["chars"] <= 1024
    assert pcp_engine.get_rotation_compaction_threshold(tmp_path) == 5
    assert res["rotation_threshold"] == 5
    assert res["rotation_triggered"] is False
    assert "A" * 25 not in res["text"]


def test_astra_p1_d6_cap_oversized_card_title(tmp_path: Path) -> None:
    res = pcp_engine.render_pcp(
        card={"level": "l3", "title": "x" * 8192, "custom_pins": ["KEEP"]},
        workspace_root=tmp_path,
        checkpoint_count=2,
    )
    assert res["rotation_triggered"] is True
    assert "[SHIFT_ROTATION_TRIGGER]" in res["text"]
    assert "KEEP" in res["text"]
    assert res["chars"] <= 8192
    assert len(res["layers_loaded"]) > 0
    assert "x" * 300 not in res["text"]


def test_astra_p1_d7_resolve_shift_card_reads_interactive_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    shifts_dir = tmp_path / "isolated_shifts"
    monkeypatch.setenv("FRACTALPUS_SHIFTS_DIR", str(shifts_dir))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    rc = pcp_engine.main(["pin", "KEEP", "--cwd", str(repo)])
    assert rc == 0

    card, source, path = pcp_engine.resolve_shift_card(cwd=repo)
    assert card["custom_pins"] == ["KEEP"]
    assert path is not None and path.name == "interactive_card.json"
    assert source != "interactive_default"

    other_card, other_source, _ = pcp_engine.resolve_shift_card(conversation_id="other-cid", cwd=repo)
    assert other_source == "interactive_default"
    assert other_card["custom_pins"] == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("level_0", "l0"),
        ("level_1", "l1"),
        ("level_2", "l2"),
        ("level_3", "l3"),
        ("L0", "l0"),
        ("L1", "l1"),
        ("L2", "l2"),
        ("L3", "l3"),
        ("worker", "worker"),
    ),
)
def test_astra_p1_d8_normalize_level_valid_variants(raw: str, expected: str) -> None:
    assert pcp_engine.normalize_level(raw) == expected
    assert pcp_engine.normalize_level(raw, strict=True) == expected


@pytest.mark.parametrize("bad", ("L4", "typo", "", "level9"))
def test_astra_p1_d8_normalize_level_fail_closed(bad: str) -> None:
    assert pcp_engine.normalize_level(bad) is None
    with pytest.raises(ValueError):
        pcp_engine.normalize_level(bad, strict=True)


def test_astra_p1_d9_transcript_fingerprint_past_4096_bytes(tmp_path: Path) -> None:
    tr = tmp_path / "transcript.jsonl"
    prefix = b"{}\n" * 1400  # 4200 bytes (> 4096)
    cp1 = json.dumps({"step_index": 1, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp1"}).encode() + b"\n"
    cp2 = json.dumps({"step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp2"}).encode() + b"\n"

    orig_bytes = prefix + cp1
    assert len(orig_bytes) > 4200
    tr.write_bytes(orig_bytes)
    old_size = tr.stat().st_size

    s1 = pcp_engine.scan_transcript_checkpoints(tr, last_offset=0, known_ids=[])
    assert s1["checkpoint_ids"] == ["step:1"]

    # Rewrite at EXACT same byte length replacing step_index: 1 with step_index: 2
    new_bytes = prefix + cp2
    assert len(new_bytes) == old_size
    tr.write_bytes(new_bytes)
    assert tr.stat().st_size == old_size

    s2 = pcp_engine.scan_transcript_checkpoints(
        tr,
        last_offset=s1["new_offset"],
        known_ids=s1["checkpoint_ids"],
        prev_fingerprint=s1["fingerprint"],
    )
    assert s2["replaced"] is True
    assert s2["checkpoint_ids"] == ["step:2"]

    # Normal append past byte 4096 preserves replaced=False and detects step:3
    cp3 = json.dumps({"step_index": 3, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp3"}).encode() + b"\n"
    tr.write_bytes(new_bytes + cp3)
    s3 = pcp_engine.scan_transcript_checkpoints(
        tr,
        last_offset=s2["new_offset"],
        known_ids=s2["checkpoint_ids"],
        prev_fingerprint=s2["fingerprint"],
    )
    assert s3["replaced"] is False
    assert s3["checkpoint_ids"] == ["step:2", "step:3"]


def test_astra_p2_custom_layers_render_template_vars(tmp_path: Path) -> None:
    layer_file = tmp_path / "custom_layer.md"
    layer_file.write_text("File layer model: {{MODEL_L3}}", encoding="utf-8")

    res = pcp_engine.render_pcp(
        card={
            "level": "l3",
            "custom_layers": [str(layer_file), "Inline layer model: {{MODEL_L3}}"],
        },
        workspace_root=tmp_path,
    )
    text = res["text"]
    assert "{{MODEL_L3}}" not in text
    expected_model = config_loader.template_vars(cwd=tmp_path)["MODEL_L3"]
    assert f"File layer model: {expected_model}" in text
    assert f"Inline layer model: {expected_model}" in text


def test_astra_p2_pins_block_cap_and_chars_units(tmp_path: Path) -> None:
    long_pins = [f"pin-{i}-" + ("z" * 300) for i in range(15)]
    res = pcp_engine.render_pcp(
        card={"level": "l3", "custom_pins": long_pins},
        workspace_root=tmp_path,
    )
    text = res["text"]
    assert res["dropped_pins"] > 0

    match = re.search(r"(## Dynamic Mid-Shift Pins[^\n]*\n.*?)(?:\n\n## |\Z)", text, re.DOTALL)
    assert match is not None, "Pins section not found in rendered PCP"
    section = match.group(1)
    assert len(section) <= 1600, f"Pins section exceeded 1600 chars: {len(section)}"
    assert "chars" in section
    assert re.search(r"\b\d+B\b", section) is None, f"Unexpected byte unit in pins section: {section}"
    assert re.search(r"pin budget[^.\n]*\b\d+B\b", text, re.IGNORECASE) is None
