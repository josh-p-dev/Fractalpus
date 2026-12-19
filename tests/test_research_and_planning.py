"""Contract and E2E test suite for Epic #18 (Research-First Planning, Chief-of-Staff, RSI & SessionStart)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_public_hygiene  # noqa: E402
import config_loader  # noqa: E402
import pcp_engine  # noqa: E402
import session_start  # noqa: E402

ALL_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "worker")
ALL_ROLES: tuple[str, ...] = (
    "coordinator",
    "researcher",
    "builder",
    "skeptic",
    "architect",
    "verifier",
    "integrator",
    "chief_of_staff",
)
NEW_SKILLS: tuple[str, ...] = ("research-plan", "rsi-loop", "ops-delegate", "chief-of-staff")
UPGRADED_LEVEL_SKILLS: tuple[str, ...] = ("l0", "l1", "l2")
MAX_ROLE_CHARS = 1100
MAX_PCP_CHARS = 8192
MAX_RESEARCH_BANNER_CHARS = 310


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


def _parse_frontmatter(md_text: str, rel_path: str) -> tuple[dict[str, str], str]:
    """Minimal pure-stdlib YAML frontmatter parser supporting plain, quoted, and block scalars."""
    normalized = md_text.replace("\r\n", "\n")
    assert normalized.startswith("---\n"), f"{rel_path}: missing opening YAML frontmatter delimiter"
    end_idx = normalized.find("\n---\n", 4)
    assert end_idx != -1, f"{rel_path}: missing closing YAML frontmatter delimiter"
    raw_fm = normalized[4:end_idx]
    body = normalized[end_idx + 5 :]

    meta: dict[str, str] = {}
    lines = raw_fm.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        assert ":" in line, f"{rel_path}: invalid frontmatter line: {line!r}"
        key, rest = line.split(":", 1)
        key = key.strip()
        assert key, f"{rel_path}: empty frontmatter key on line: {line!r}"
        val = rest.strip()
        if val in (">", ">-", "|", "|-"):
            fold = val.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            meta[key] = (" ".join(b for b in block_lines if b) if fold else "\n".join(block_lines)).strip()
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        meta[key] = val
        i += 1
    return meta, body


def _make_active_repo(
    tmp_path: Path,
    name: str = "demo_repo",
    current_md: str = "# Current Board\nActive wave running.\n",
    extra_config: dict[str, Any] | None = None,
) -> Path:
    repo = tmp_path / name
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    mission = {
        "status": "active",
        "scope_repo": ".",
        "revision": 2,
        "authorized_by": "founder",
        "superseded_by": None,
        "updated_utc": "2026-12-19T00:00:00Z",
    }
    (ops / "MISSION.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
    (ops / "CURRENT.md").write_text(current_md, encoding="utf-8")
    if extra_config is not None:
        (ops / "fractalpus.json").write_text(json.dumps(extra_config, indent=2), encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# 1. PCP Role Presence & Content Contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ALL_ROLES)
def test_pcp_role_presence_header_and_size(role: str) -> None:
    role_path = REPO_ROOT / "pcp" / "roles" / f"{role}.md"
    assert role_path.is_file(), f"Missing PCP role file: {role_path}"
    text = role_path.read_text(encoding="utf-8").strip()
    assert text, f"PCP role file is empty: {role_path}"
    assert text.startswith(f"## Role Lens — `{role}`"), (
        f"{role_path}: must start with '## Role Lens — `{role}`', got {text.splitlines()[0]!r}"
    )
    assert len(text) <= MAX_ROLE_CHARS, f"{role_path}: length {len(text)} exceeds {MAX_ROLE_CHARS} chars"
    assert not text.startswith("---\n"), f"{role_path}: PCP role files must not contain YAML frontmatter"


def test_pcp_role_specific_content_contracts() -> None:
    role_checks: dict[str, tuple[str, ...]] = {
        "researcher": (
            r"prior-art\s+pyramid|prior\s+art",
            r"file:line",
            r"budget|constraint|limit",
        ),
        "architect": (
            r"disjoint",
            r"ownership|contract",
            r"boundar|schema|fail",
            r"falsifiable|acceptance",
        ),
        "verifier": (
            r"independent",
            r"reproduc",
            r"honesty\s+ladder",
            r"pass|blocked",
        ),
        "integrator": (
            r"merge|conflict",
            r"disjoint|ownership",
            r"hygiene",
            r"board|github|issue",
        ),
        "chief_of_staff": (
            r"fractalpus\s+bus",
            r"dry|composable|reusable",
            r"bookkeeping|offload|ops",
            r"verbatim",
            r"receipt|exit\s+code",
        ),
        "skeptic": (
            r"adversarial|pre-flight|red-team",
            r"reproduc",
            r"fail-closed|edge",
            r"file:line",
            r"p0|p1|blocker",
        ),
    }
    for role, patterns in role_checks.items():
        text = (REPO_ROOT / "pcp" / "roles" / f"{role}.md").read_text(encoding="utf-8")
        for pat in patterns:
            assert re.search(pat, text, re.IGNORECASE), (
                f"pcp/roles/{role}.md missing expected contract anchor matching /{pat}/i"
            )


# ---------------------------------------------------------------------------
# 2. PCP Engine Dynamic Rendering & Budget Ceiling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ALL_LEVELS)
@pytest.mark.parametrize("role", ALL_ROLES)
def test_pcp_engine_renders_all_level_role_pairs_within_budget(tmp_path: Path, level: str, role: str) -> None:
    res = pcp_engine.render_pcp(
        card={
            "conversation_id": f"cid-{level}-{role}",
            "level": level,
            "role": role,
            "slot": f"{level}_{role}",
            "workspace_root": str(tmp_path),
        },
        plugin_root=REPO_ROOT,
        workspace_root=tmp_path,
        checkpoint_count=2,
    )
    assert f"plugin:pcp/roles/{role}.md" in res["layers_loaded"], (
        f"Role layer not loaded for ({level}, {role}): {res['layers_loaded']}"
    )
    assert f"## Role Lens — `{role}`" in res["text"]
    assert "{{" not in res["text"], f"Unrendered template token left in PCP for ({level}, {role})"
    assert res["chars"] <= MAX_PCP_CHARS, (
        f"PCP for ({level}, {role}) exceeded budget: {res['chars']} > {MAX_PCP_CHARS}"
    )
    assert res["truncated"] is False, f"PCP for ({level}, {role}) was truncated!"


# ---------------------------------------------------------------------------
# 3. Skill Frontmatter & Content Contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_name", NEW_SKILLS)
def test_new_skill_frontmatter_valid(skill_name: str) -> None:
    skill_path = REPO_ROOT / "skills" / skill_name / "SKILL.md"
    assert skill_path.is_file(), f"Missing new skill: {skill_path}"
    raw = skill_path.read_text(encoding="utf-8")
    meta, body = _parse_frontmatter(raw, f"skills/{skill_name}/SKILL.md")
    assert meta.get("name") == skill_name, f"{skill_path}: frontmatter name {meta.get('name')!r} != {skill_name!r}"
    assert meta.get("description", "").strip(), f"{skill_path}: frontmatter description must be non-empty"
    assert body.strip(), f"{skill_path}: skill body must be non-empty"


def test_new_skill_workflow_contracts() -> None:
    rp = (REPO_ROOT / "skills" / "research-plan" / "SKILL.md").read_text(encoding="utf-8")
    for token in ("researcher", "architect", "skeptic", "plan.md"):
        assert token in rp, f"research-plan/SKILL.md missing {token!r}"
    assert re.search(r"disjoint", rp, re.IGNORECASE)
    assert re.search(r"phase\s*1", rp, re.IGNORECASE)
    assert re.search(r"phase\s*2", rp, re.IGNORECASE)

    rsi = (REPO_ROOT / "skills" / "rsi-loop" / "SKILL.md").read_text(encoding="utf-8")
    for pat in (r"observe", r"diagnose", r"patch", r"verify"):
        assert re.search(pat, rsi, re.IGNORECASE), f"rsi-loop/SKILL.md missing stage /{pat}/i"
    for creed_line in (
        "Friction is a gift.",
        "Physics, not wishes.",
        "There's a guy for that.",
        "Reduce, Reuse, Recycle.",
    ):
        assert creed_line in rsi, f"rsi-loop/SKILL.md missing verbatim RSI Creed line: {creed_line!r}"

    od = (REPO_ROOT / "skills" / "ops-delegate" / "SKILL.md").read_text(encoding="utf-8")
    assert re.search(r"<\s*30", od), "ops-delegate/SKILL.md must reference <30 steps target"
    assert re.search(
        r'fractalpus\s+bus\s+launch-one[\s\S]{0,160}?--level\s+L1\s+--role\s+chief_of_staff',
        od,
    )
    assert re.search(r"(?:no|never|zero|forbid\w*)[^.\n]{0,40}(?:ad-hoc|native\s+`?/swarm`?\s+worker)", od, re.IGNORECASE)

    cos = (REPO_ROOT / "skills" / "chief-of-staff" / "SKILL.md").read_text(encoding="utf-8")
    assert "fractalpus bus launch-one --level L1 --role chief_of_staff" in cos
    assert "--level L2 --role chief_of_staff" in cos
    assert re.search(r"(?:no|never|zero|forbid\w*)[^.\n]{0,40}(?:ad-hoc|native\s+`?/swarm`?\s+worker)", cos, re.IGNORECASE)
    assert "fractalpus board" in cos


@pytest.mark.parametrize("skill_name", UPGRADED_LEVEL_SKILLS)
def test_upgraded_level_skills_reference_new_workflows(skill_name: str) -> None:
    skill_path = REPO_ROOT / "skills" / skill_name / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    for cmd in ("/chief-of-staff", "/research-plan", "/ops-delegate", "/rsi-loop"):
        assert cmd in text, f"skills/{skill_name}/SKILL.md missing reference to {cmd}"
    if skill_name == "l0":
        assert "fractalpus bus launch-one --level L1 --role chief_of_staff" in text
        assert re.search(r"(?:no|never|zero|forbid\w*)[^.\n]{0,40}(?:ad-hoc|native\s+`?/swarm`?\s+worker)", text, re.IGNORECASE)


def test_founder_hard_topology_lock(tmp_path: Path) -> None:
    """Verify Founder Hard Topology Lock across L0/L1 levels, skills, and chief-of-staff."""
    forbid_native_worker_re = re.compile(
        r"(?:no|never|zero|forbid\w*|prohibit\w*)[^.\n]{0,50}(?:ad-hoc\s+)?native\s+`?/swarm`?\s+worker",
        re.IGNORECASE,
    )
    locked_files: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("pcp/levels/l0.md", ("fractalpus bus launch-one --level L1", "chief_of_staff")),
        ("pcp/levels/l1.md", ("fractalpus bus launch-one --level L2", "chief_of_staff")),
        ("skills/l0/SKILL.md", ("fractalpus bus launch-one --level L1", "chief_of_staff")),
        ("skills/l1/SKILL.md", ("fractalpus bus launch-one --level L2", "chief_of_staff")),
        (
            "skills/chief-of-staff/SKILL.md",
            ("fractalpus bus launch-one --level L1 --role chief_of_staff", "--level L2 --role chief_of_staff"),
        ),
    )
    for rel_path, required_needles in locked_files:
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        for needle in required_needles:
            assert needle in text, f"{rel_path}: missing Founder Topology Lock requirement {needle!r}"
        assert forbid_native_worker_re.search(text), (
            f"{rel_path}: must explicitly forbid native /swarm workers at L0/L1"
        )

    # Confirm chief-of-staff skill frontmatter and chief_of_staff role PCP render under 8192 chars
    cos_meta, _ = _parse_frontmatter(
        (REPO_ROOT / "skills" / "chief-of-staff" / "SKILL.md").read_text(encoding="utf-8"),
        "skills/chief-of-staff/SKILL.md",
    )
    assert cos_meta.get("name") == "chief-of-staff"
    assert cos_meta.get("description", "").strip()

    assert (REPO_ROOT / "pcp" / "roles" / "chief_of_staff.md").is_file()
    for level in ("l0", "l1"):
        rendered = pcp_engine.render_pcp(
            card={"level": level, "role": "chief_of_staff", "slot": f"{level}_cos"},
            plugin_root=REPO_ROOT,
            workspace_root=tmp_path,
            checkpoint_count=2,
        )
        assert "plugin:pcp/roles/chief_of_staff.md" in rendered["layers_loaded"]
        assert rendered["chars"] <= MAX_PCP_CHARS
        assert rendered["truncated"] is False


# ---------------------------------------------------------------------------
# 4. Level Contracts & rules/AGENTS.md
# ---------------------------------------------------------------------------


def test_pcp_levels_contracts_and_template_safety(tmp_path: Path) -> None:
    l0 = (REPO_ROOT / "pcp" / "levels" / "l0.md").read_text(encoding="utf-8")
    l1 = (REPO_ROOT / "pcp" / "levels" / "l1.md").read_text(encoding="utf-8")
    l2 = (REPO_ROOT / "pcp" / "levels" / "l2.md").read_text(encoding="utf-8")

    # L0 & L1 enforce razor-thin (<30 steps), chief_of_staff via org_bus, and new slash commands
    for label, txt in (("l0.md", l0), ("l1.md", l1)):
        assert re.search(r"razor-thin", txt, re.IGNORECASE), f"{label}: missing razor-thin coordinator mandate"
        assert re.search(r"<\s*30", txt), f"{label}: missing <30 steps target"
        assert "chief_of_staff" in txt and "fractalpus bus" in txt, f"{label}: missing chief_of_staff via fractalpus bus"
        for cmd in ("/chief-of-staff", "/research-plan", "/ops-delegate", "/rsi-loop"):
            assert cmd in txt, f"{label}: missing {cmd}"

    # L0 explicitly forbids ad-hoc native /swarm workers
    assert "fractalpus bus launch-one --level L1 --role chief_of_staff" in l0
    assert re.search(r"(?:no|never|zero|forbid\w*)[^.\n]{0,40}(?:ad-hoc|native\s+`?/swarm`?\s+worker)", l0, re.IGNORECASE)

    # L2 enforces recon-first, disjoint plan.md boundaries, verifier check, and RSI friction
    assert re.search(r"prior-art\s+pyramid|prior\s+art", l2, re.IGNORECASE)
    assert re.search(r"disjoint", l2, re.IGNORECASE)
    assert "plan.md" in l2
    assert re.search(r"verifier", l2, re.IGNORECASE)
    assert re.search(r"rsi", l2, re.IGNORECASE)

    # Existing template placeholders still render cleanly with zero unresolved tokens
    for label, txt in (("l0.md", l0), ("l1.md", l1), ("l2.md", l2)):
        rendered = config_loader.render_template_vars(txt, cwd=tmp_path)
        assert "{{" not in rendered, f"pcp/levels/{label} has unrendered template token"


def test_rules_agents_md_mandates_and_slash_commands() -> None:
    agents_md = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert re.search(r"razor-thin", agents_md, re.IGNORECASE)
    assert re.search(r"<\s*30", agents_md)
    assert "fractalpus bus launch-one --level L1 --role chief_of_staff" in agents_md
    assert re.search(r"(?:no|never|zero|forbid\w*)[^.\n]{0,40}(?:ad-hoc|native\s+`?/swarm`?\s+worker)", agents_md, re.IGNORECASE)
    for cmd in ("/chief-of-staff", "/research-plan", "/ops-delegate", "/rsi-loop"):
        assert cmd in agents_md, f"rules/AGENTS.md missing {cmd}"

    # Section 5 must list all 4 new slash commands
    sec5_match = re.search(r"##\s*5\.\s*Invocable Slash Commands\s*\n(.+)", agents_md, re.DOTALL)
    assert sec5_match, "rules/AGENTS.md missing Section 5 (Invocable Slash Commands)"
    sec5_text = sec5_match.group(1)
    for cmd in ("/chief-of-staff", "/research-plan", "/ops-delegate", "/rsi-loop"):
        assert cmd in sec5_text, f"rules/AGENTS.md Section 5 missing {cmd}"


# ---------------------------------------------------------------------------
# 5. SessionStart Injection E2E
# ---------------------------------------------------------------------------


def test_session_start_injects_research_first_and_rsi_mandate(tmp_path: Path) -> None:
    repo = _make_active_repo(tmp_path, current_md="# Live Board\nEpic #18 active.\n")
    inj = session_start.build_session_injection({"cwd": str(repo), "workspacePaths": [str(repo)]})
    assert "injectSteps" in inj
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    for needle in (
        "Research-First & RSI Mandate",
        "/research-plan",
        "/ops-delegate",
        "/rsi-loop",
        "chief_of_staff",
        "Epic #18 active.",
    ):
        assert needle in msg, f"SessionStart injection missing {needle!r}:\n{msg}"


def test_session_start_research_banner_length_within_budget(tmp_path: Path) -> None:
    repo = _make_active_repo(tmp_path)
    inj = session_start.build_session_injection({"cwd": str(repo)})
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    matching = [line for line in msg.splitlines() if "Research-First & RSI Mandate" in line]
    assert len(matching) == 1, f"Expected exactly 1 Research-First banner line, got {len(matching)}"
    assert len(matching[0]) <= MAX_RESEARCH_BANNER_CHARS, (
        f"Research-First banner is {len(matching[0])} chars (> {MAX_RESEARCH_BANNER_CHARS})"
    )


def test_session_start_truncates_oversized_current_md(tmp_path: Path) -> None:
    head = "# Huge Board\nHEAD_SENTINEL_123\n"
    tail = "\nTAIL_SENTINEL_999"
    oversized = head + ("A" * 6000) + tail
    repo = _make_active_repo(tmp_path, current_md=oversized)

    inj = session_start.build_session_injection({"cwd": str(repo)})
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Research-First & RSI Mandate" in msg
    assert "HEAD_SENTINEL_123" in msg
    assert "TAIL_SENTINEL_999" not in msg
    assert "[truncated at 4096 chars; read `CURRENT.md` directly]" in msg


def test_session_start_respects_custom_max_current_chars(tmp_path: Path) -> None:
    head = "# Custom Limit\nSMALL_HEAD\n"
    tail = "\nSMALL_TAIL"
    body = head + ("B" * 1200) + tail
    repo = _make_active_repo(
        tmp_path,
        current_md=body,
        extra_config={"shift_budgets": {"max_current_chars": 512}},
    )

    inj = session_start.build_session_injection({"cwd": str(repo)})
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Research-First & RSI Mandate" in msg
    assert "SMALL_HEAD" in msg
    assert "SMALL_TAIL" not in msg
    assert "[truncated at 512 chars; read `CURRENT.md` directly]" in msg


def test_session_start_uninitialized_repo_returns_empty(tmp_path: Path) -> None:
    plain = tmp_path / "plain_repo"
    plain.mkdir()
    assert session_start.build_session_injection({"cwd": str(plain)}) == {}


def test_session_start_missing_or_empty_current_md_returns_empty(tmp_path: Path) -> None:
    repo_missing = _make_active_repo(tmp_path, name="missing_board")
    (repo_missing / ".ops" / "CURRENT.md").unlink()
    assert session_start.build_session_injection({"cwd": str(repo_missing)}) == {}

    repo_empty = _make_active_repo(tmp_path, name="empty_board", current_md="   \n\t\n  ")
    assert session_start.build_session_injection({"cwd": str(repo_empty)}) == {}


def test_session_start_escaping_current_state_path_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "outside.md").write_text("# Secret Outside\nDO_NOT_LEAK\n", encoding="utf-8")
    repo = _make_active_repo(tmp_path, name="escape_repo")
    (repo / ".ops" / "ORG_CONFIG.json").write_text(
        json.dumps({"current_state_path": "../outside.md"}),
        encoding="utf-8",
    )
    assert session_start.build_session_injection({"cwd": str(repo)}) == {}


def test_session_start_invalid_mission_variants_fail_closed(tmp_path: Path) -> None:
    sentinel = "PRIVATE_BOARD_SENTINEL_XYZ"
    repo = _make_active_repo(tmp_path, name="bad_mission_repo", current_md=f"# Board\n{sentinel}\n")
    mission_path = repo / ".ops" / "MISSION.json"

    cases: list[tuple[str, str | None]] = [
        ("missing", None),
        ("invalid_json", "{not valid json"),
        (
            "inactive_status",
            json.dumps({"status": "paused", "scope_repo": ".", "superseded_by": None}),
        ),
        (
            "superseded_string",
            json.dumps({"status": "active", "scope_repo": ".", "superseded_by": "rev-99"}),
        ),
        (
            "superseded_int",
            json.dumps({"status": "active", "scope_repo": ".", "superseded_by": 42}),
        ),
        (
            "scope_parent",
            json.dumps({"status": "active", "scope_repo": str(tmp_path), "superseded_by": None}),
        ),
        (
            "scope_child",
            json.dumps({"status": "active", "scope_repo": str(repo / "child"), "superseded_by": None}),
        ),
    ]
    for label, content in cases:
        if content is None:
            if mission_path.exists():
                mission_path.unlink()
        else:
            mission_path.write_text(content, encoding="utf-8")
        res = session_start.build_session_injection({"cwd": str(repo)})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert sentinel not in msg, f"Case {label} leaked CURRENT.md body!"
        assert "Research-First & RSI Mandate" not in msg, f"Case {label} leaked active mandate banner!"


def test_session_start_self_test_passes() -> None:
    assert session_start._run_self_test() == 0


# ---------------------------------------------------------------------------
# 6. Public Hygiene Gate (Scoped to Epic #18 Files)
# ---------------------------------------------------------------------------


def test_epic18_files_pass_public_hygiene_scan() -> None:
    target_rel_paths = [
        *(f"pcp/roles/{role}.md" for role in ALL_ROLES),
        "pcp/levels/l0.md",
        "pcp/levels/l1.md",
        "pcp/levels/l2.md",
        *(f"skills/{name}/SKILL.md" for name in NEW_SKILLS),
        *(f"skills/{name}/SKILL.md" for name in UPGRADED_LEVEL_SKILLS),
        "rules/AGENTS.md",
        "hooks/session_start.py",
        "tests/test_research_and_planning.py",
    ]
    all_findings: list[dict[str, Any]] = []
    for rel_path in target_rel_paths:
        abs_path = REPO_ROOT / rel_path
        assert abs_path.is_file(), f"Missing file for hygiene scan: {rel_path}"
        text = abs_path.read_text(encoding="utf-8")
        all_findings.extend(check_public_hygiene.scan_file_text(rel_path, text))
    assert all_findings == [], f"Public hygiene violations found:\n{json.dumps(all_findings, indent=2)}"
