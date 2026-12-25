"""Verification suite for Wave 5C Frontier Research, PCP Budget & Org-Physics (Epic #71, Issue #74)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402
import pcp_engine  # noqa: E402

ALL_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker")
EXPECTED_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)
EXPECTED_SKILLS: tuple[str, ...] = (
    "astra-sniper",
    "borax-party",
    "chief-of-staff",
    "cul",
    "exorcise",
    "gh-board",
    "init-org",
    "l0",
    "l1",
    "l2",
    "l3",
    "ops-delegate",
    "pcp",
    "peer-reviewer",
    "research-plan",
    "rsi-loop",
    "shift-handoff",
    "upgrade",
)

MAX_PCP_CHARS = 8192
BASELINE_POLICY_BYTES = 27350  # v1.6.0 human-approved /learn rules in rules/AGENTS.md + pcp/levels/l0.md + pcp/levels/l1.md bring total to 27297B (prior baseline: 25301B @ a031fe8)
MIN_UNIQUE_CITATIONS = 40

EPIC71_FILES: tuple[str, ...] = (
    "docs/FRONTIER-RESEARCH.md",
    "rules/AGENTS.md",
    "pcp/base.md",
    "pcp/levels/l0.md",
    "pcp/levels/l1.md",
    "pcp/levels/l2.md",
    "pcp/levels/l3.md",
    "pcp/levels/worker.md",
    *(f"pcp/roles/{role}.md" for role in EXPECTED_ROLES),
    "skills/research-plan/SKILL.md",
    "skills/rsi-loop/SKILL.md",
    "tests/test_wave5_frontier_research.py",
)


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


def _read(rel_path: str) -> str:
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing expected file: {rel_path}"
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 40/40 (5x8) PCP Render Budget Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ALL_LEVELS)
@pytest.mark.parametrize("role", EXPECTED_ROLES)
def test_pcp_40_of_40_renders_within_budget_and_clean(tmp_path: Path, level: str, role: str) -> None:
    res = pcp_engine.render_pcp(
        card={
            "conversation_id": f"wave5c-{level}-{role}",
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
    assert text.strip(), f"Rendered PCP is empty for ({level}, {role})"
    assert f"plugin:pcp/roles/{role}.md" in res["layers_loaded"], (
        f"Role layer missing for ({level}, {role}): {res['layers_loaded']}"
    )
    assert f"## Role Lens — `{role}`" in text
    assert res["chars"] <= MAX_PCP_CHARS, (
        f"PCP for ({level}, {role}) exceeded MAX_PCP_CHARS: {res['chars']} > {MAX_PCP_CHARS}"
    )
    assert res["truncated"] is False, f"PCP for ({level}, {role}) was unexpectedly truncated"
    unrendered = re.findall(r"\{\{[^}]+\}\}", text)
    assert unrendered == [], f"Unrendered template placeholders in ({level}, {role}): {unrendered}"


# ---------------------------------------------------------------------------
# 2. Reduce-Reuse-Recycle Net Byte Gate
# ---------------------------------------------------------------------------


def test_policy_and_pcp_net_byte_budget_non_regressing() -> None:
    agents_md = REPO_ROOT / "rules" / "AGENTS.md"
    pcp_files = sorted((REPO_ROOT / "pcp").rglob("*.md"))
    assert agents_md.is_file(), "Missing rules/AGENTS.md"
    assert len(pcp_files) >= 13, f"Expected >= 13 pcp/**/*.md files, found {len(pcp_files)}"

    total_bytes = sum(len(p.read_text(encoding="utf-8").encode("utf-8")) for p in (agents_md, *pcp_files))
    assert total_bytes > 0
    assert total_bytes <= BASELINE_POLICY_BYTES, (
        f"Reduce-Reuse-Recycle byte gate regressed: {total_bytes} > {BASELINE_POLICY_BYTES} bytes "
        f"(delta: +{total_bytes - BASELINE_POLICY_BYTES}B)"
    )


# ---------------------------------------------------------------------------
# 3. Disjoint Directory Parity Gate
# ---------------------------------------------------------------------------


def test_disjoint_roles_and_skills_directory_parity() -> None:
    actual_roles = tuple(sorted(p.stem for p in (REPO_ROOT / "pcp" / "roles").glob("*.md")))
    assert actual_roles == EXPECTED_ROLES, (
        f"pcp/roles/*.md parity mismatch: expected {EXPECTED_ROLES}, got {actual_roles}"
    )

    actual_skills = tuple(sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md")))
    assert actual_skills == EXPECTED_SKILLS, (
        f"skills/*/SKILL.md parity mismatch: expected {EXPECTED_SKILLS}, got {actual_skills}"
    )


# ---------------------------------------------------------------------------
# 4. SOTA Recombinational Protocols Gate
# ---------------------------------------------------------------------------


def test_sota_recombinational_protocols_present() -> None:
    researcher = _read("pcp/roles/researcher.md")
    architect = _read("pcp/roles/architect.md")
    integrator = _read("pcp/roles/integrator.md")
    skeptic = _read("pcp/roles/skeptic.md")
    verifier = _read("pcp/roles/verifier.md")
    rp_skill = _read("skills/research-plan/SKILL.md")
    rsi_skill = _read("skills/rsi-loop/SKILL.md")

    # (a) Episodic Graveyard Memory with bi-temporal/validity discipline
    for label, txt, patterns in (
        (
            "pcp/roles/researcher.md",
            researcher,
            (r"bi-temporal", r"graveyard", r"boundary\s+conditions", r"falsifying\s+receipt", r"valid_from", r"superseded_by"),
        ),
        (
            "skills/research-plan/SKILL.md",
            rp_skill,
            (r"bi-temporal", r"graveyard", r"valid_from", r"invalid_at", r"superseded_by", r"receipt-verified"),
        ),
        (
            "skills/rsi-loop/SKILL.md",
            rsi_skill,
            (r"bi-temporal\s+graveyard", r"boundary\s+conditions", r"falsifying\s+receipt", r"valid_from", r"superseded_by"),
        ),
    ):
        for pat in patterns:
            assert re.search(pat, txt, re.IGNORECASE), f"{label} missing graveyard anchor /{pat}/i"

    # (b) Contract-First Stigmergic Speculation
    for label, txt, patterns in (
        (
            "pcp/roles/architect.md",
            architect,
            (r"contract-first", r"stigmergic\s+speculation", r"k\s*<=\s*3", r"oracle", r"prune\s+losing\s+forks"),
        ),
        (
            "pcp/roles/integrator.md",
            integrator,
            (r"speculative\s+forks", r"k\s*<=\s*3", r"oracle\s+win", r"prune\s+losing\s+branches"),
        ),
        (
            "skills/research-plan/SKILL.md",
            rp_skill,
            (r"contract-first", r"stigmergic", r"k\s*<=\s*3", r"executable\s+oracle", r"prune\s+all\s+losing\s+forks"),
        ),
    ):
        for pat in patterns:
            assert re.search(pat, txt, re.IGNORECASE), f"{label} missing speculation anchor /{pat}/i"

    # (c) Adversarial Dual-Check / ColMAD Verifier-Guided Gate
    for label, txt, patterns in (
        (
            "pcp/roles/skeptic.md",
            skeptic,
            (r"colmad", r"round-1", r"anti-sycophancy", r"reproducible\s+exit\s+codes"),
        ),
        (
            "pcp/roles/verifier.md",
            verifier,
            (r"colmad", r"round-1", r"anti-sycophancy", r"reproducible\s+exit\s+codes"),
        ),
        (
            "skills/research-plan/SKILL.md",
            rp_skill,
            (r"colmad", r"dual-check", r"round-1", r"anti-sycophancy"),
        ),
    ):
        for pat in patterns:
            assert re.search(pat, txt, re.IGNORECASE), f"{label} missing ColMAD anchor /{pat}/i"

    # (d) Prior-Art Pyramid + MAST failure tagging
    for label, txt in (("pcp/roles/researcher.md", researcher), ("skills/research-plan/SKILL.md", rp_skill)):
        assert re.search(r"prior-art\s+pyramid", txt, re.IGNORECASE), f"{label} missing Prior-Art Pyramid"
    for label, txt in (("skills/research-plan/SKILL.md", rp_skill), ("skills/rsi-loop/SKILL.md", rsi_skill)):
        for mast_tag in ("MAST-SPEC", "MAST-ALIGN", "MAST-VERIFY"):
            assert mast_tag in txt, f"{label} missing MAST bucket {mast_tag!r}"


# ---------------------------------------------------------------------------
# 5. 10 Human v1.2.0 Org-Physics Principles & Zero-Leakage Gate
# ---------------------------------------------------------------------------


def test_ten_human_org_physics_principles_dry_homes() -> None:
    principle_checks: list[tuple[str, str, tuple[str, ...]]] = [
        # 1. Forced Metacognition at Moment of Impulse ("Cure the Source")
        ("P1-builder", "pcp/roles/builder.md", (r"forced\s+metacognition", r"cure\s+the\s+source", r"impulse-gate")),
        ("P1-skeptic", "pcp/roles/skeptic.md", (r"cure-the-source", r"band-aid")),
        # 2. Anti-TDD / Offline Scaffold Ban & "Is It On?"
        ("P2-verifier", "pcp/roles/verifier.md", (r"is\s+it\s+on\?", r"activated_live:\s*true", r"mocked\s+unit\s+tests")),
        ("P2-skeptic", "pcp/roles/skeptic.md", (r"anti-tdd", r"activated_live:\s*true")),
        # 3. "The Cake Is a Lie" & Brooks's Law Swarm-Sizing (Minimum-Viable-Topology)
        ("P3-l0", "pcp/levels/l0.md", (r"minimum-viable-topology", r"brooks'?s\s+law", r"the\s+cake\s+is\s+a\s+lie", r"cake_v3\+")),
        ("P3-l1", "pcp/levels/l1.md", (r"minimum-viable-topology", r"brooks'?s\s+law", r"the\s+cake\s+is\s+a\s+lie", r"cake_v3\+")),
        # 4. Anti-Proxy-Metric Burial Law
        ("P4-researcher", "pcp/roles/researcher.md", (r"anti-proxy\s+burial", r"arbitrary\s+proxy")),
        ("P4-skeptic", "pcp/roles/skeptic.md", (r"proxy-metric\s+burials?",)),
        # 5. RLHF Productivity Theater Detector & Signal-First Reporting
        ("P5-cos", "pcp/roles/chief_of_staff.md", (r"signal-first", r"rlhf\s+productivity\s+theater")),
        ("P5-rsi", "skills/rsi-loop/SKILL.md", (r"rlhf\s+productivity\s+theater",)),
        # 6. Anti-Overcorrection, Reason+Expiry & Hedge Preservation
        ("P6-base", "pcp/base.md", (r"reason\+expiry", r"hedge\s+preservation", r"anti-pendulum")),
        ("P6-architect", "pcp/roles/architect.md", (r"reason\+expiry", r"anti-pendulum", r"preserve\s+hedges")),
        ("P6-rsi", "skills/rsi-loop/SKILL.md", (r"reason\s*\+\s*expiry", r"anti-pendulum", r"hedge\s+preservation")),
        # 7. 4D Stallion Factory / Anti-Scope-Flattening (Box A + Box Z)
        ("P7-base", "pcp/base.md", (r"box\s+a\s*\+\s*box\s+z",)),
        ("P7-architect", "pcp/roles/architect.md", (r"4d\s+stallion\s+factory", r"anti-scope-flattening", r"box\s+a\s*\+\s*box\s+z")),
        ("P7-researcher", "pcp/roles/researcher.md", (r"4d\s+ambition", r"box\s+a\s*\+\s*box\s+z")),
        # 8. Capability-Accounting Deletion & Unsacredness Contract
        ("P8-integrator", "pcp/roles/integrator.md", (r"unsacredness", r"capability-accounting\s+deletion", r"removed_capability\s*->")),
        ("P8-builder", "pcp/roles/builder.md", (r"delete,\s+don'?t\s+shadow",)),
        ("P8-skeptic", "pcp/roles/skeptic.md", (r"unsacredness", r"removed_capability\s*->")),
        # 9. Primary-Source & Live-Lookup Pre-Flight
        ("P9-researcher", "pcp/roles/researcher.md", (r"live\s+lookup", r"full\s+primary\s+sources")),
        ("P9-builder", "pcp/roles/builder.md", (r"primary-source", r"live-lookup\s+pre-flight")),
        # 10. 5-Acronym RSI Operating Ethos & "Sand Out of the Inline-6" ROI Formula
        (
            "P10-rsi",
            "skills/rsi-loop/SKILL.md",
            (r"\*\*ML:\*\*", r"\*\*RLHF:\*\*", r"\*\*RSI:\*\*", r"\*\*ASI:\*\*", r"\*\*IMHO:\*\*", r"sand\s+out\s+of\s+the\s+inline-6"),
        ),
    ]
    for principle_id, rel_path, patterns in principle_checks:
        text = _read(rel_path)
        for pat in patterns:
            assert re.search(pat, text, re.IGNORECASE), (
                f"[{principle_id}] {rel_path} missing expected anchor /{pat}/i"
            )


def test_zero_downstream_domain_leakage_in_policy_and_skills() -> None:
    policy_paths = (
        "rules/AGENTS.md",
        "pcp/base.md",
        "pcp/levels/l0.md",
        "pcp/levels/l1.md",
        "pcp/levels/l2.md",
        "pcp/levels/l3.md",
        "pcp/levels/worker.md",
        *(f"pcp/roles/{role}.md" for role in EXPECTED_ROLES),
        "skills/research-plan/SKILL.md",
        "skills/rsi-loop/SKILL.md",
    )
    leak_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\", re.IGNORECASE)),
        ("posix_home_path", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
        ("macos_user_path", re.compile(r"/Users/[a-zA-Z0-9._-]+/")),
        ("hardcoded_model_id", re.compile(r"\b(?:claude-(?:3|4|opus|sonnet|haiku)|gpt-[345]|gemini-[1234])\b", re.IGNORECASE)),
        ("private_worktree_path", re.compile(r"Fractalpus-worktrees|Fractalpus-ops", re.IGNORECASE)),
    )
    violations: list[str] = []
    for rel_path in policy_paths:
        text = _read(rel_path)
        for label, pat in leak_patterns:
            match = pat.search(text)
            if match:
                violations.append(f"{rel_path}: matched {label} ({match.group(0)!r})")
    assert violations == [], "Downstream domain leakage detected:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 6. docs/FRONTIER-RESEARCH.md Structure & Citation Gate
# ---------------------------------------------------------------------------


def test_frontier_research_structure_roadmap_and_citations() -> None:
    doc = _read("docs/FRONTIER-RESEARCH.md")

    # All 5 SOTA research pillars
    for pillar_num in range(1, 6):
        assert re.search(rf"^###\s+Pillar\s+{pillar_num}:", doc, re.MULTILINE), (
            f"docs/FRONTIER-RESEARCH.md missing Pillar {pillar_num} heading"
        )

    # All 10 Human Org-Physics principles mapped
    assert re.search(r"##\s+3\.\s+The\s+10\s+Human\s+v1\.2\.0\s+Cognitive\s+Org-Physics\s+Principles", doc)
    for idx in range(1, 11):
        assert re.search(rf"^\|\s*\*\*{idx}\*\*\s*\|", doc, re.MULTILINE), (
            f"docs/FRONTIER-RESEARCH.md Section 3 table missing Principle #{idx}"
        )

    # Wave-5C vs. Wave-6 roadmap sections
    assert re.search(r"###\s+4\.1\s+Landing\s+in\s+Wave\s+5C", doc)
    assert re.search(r"###\s+4\.2\s+Wave\s+6\s+Mechanical\s+Roadmap", doc)

    # >= 40 unique verified arXiv / URL citations
    unique_arxiv = set(re.findall(r"arXiv:\d{4}\.\d{4,5}", doc))
    unique_urls = set(re.findall(r"https?://[^\s\)\]>]+", doc))
    assert len(unique_arxiv) >= MIN_UNIQUE_CITATIONS, (
        f"Expected >= {MIN_UNIQUE_CITATIONS} unique arXiv citations, found {len(unique_arxiv)}"
    )
    assert len(unique_urls) >= MIN_UNIQUE_CITATIONS, (
        f"Expected >= {MIN_UNIQUE_CITATIONS} unique URL citations, found {len(unique_urls)}"
    )

    # Zero TODO / TBD / placeholder stubs
    stub_matches = re.findall(r"\b(?:TODO|TBD|FIXME|PLACEHOLDER|XXX)\b", doc)
    assert stub_matches == [], f"docs/FRONTIER-RESEARCH.md contains placeholder stubs: {stub_matches}"


# ---------------------------------------------------------------------------
# 7. Public Hygiene Gate
# ---------------------------------------------------------------------------


def test_public_hygiene_cli_and_epic71_files_clean() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "check_public_hygiene.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"scripts/check_public_hygiene.py exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    findings: list[dict[str, Any]] = []
    for rel_path in EPIC71_FILES:
        abs_path = REPO_ROOT / rel_path
        assert abs_path.is_file(), f"Missing Epic #71 file for hygiene scan: {rel_path}"
        findings.extend(check_public_hygiene.scan_file_text(rel_path, abs_path.read_text(encoding="utf-8")))
    assert findings == [], f"Public hygiene findings in Epic #71 files:\n{json.dumps(findings, indent=2)}"
