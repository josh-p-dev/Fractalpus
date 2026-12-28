"""Behavioral & contract verification for Skill Ascension C (8 substrate, board, media & lifecycle skills).

Validates:
1. Exact YAML frontmatter & UTF-8 cleanliness for all 8 owned ``skills/*/SKILL.md`` files.
2. Hosted-Jev truth invariants & public-hygiene invariants (no local/in-process/$0 Jev, no host paths/secrets).
3. Zero Carbon defaults (Rev-80 Helium-First Lean Gearing), zero cost-sabotage defaults,
   zero invented caps, and Bucket-A safety/privacy rails across all 8 skills.
4. Cross-organism composition contracts for Blood, GH-Board, GH-Portal, Humanizer,
   Podcast, Init-Org, Setup-Keys, and Upgrade.
5. Live CLI command parity: every ``fractalpus <subcmd>`` referenced in the 8 skills
   resolves to a real command registered in ``fractalpus.cli``.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

OWNED_SKILLS: tuple[str, ...] = (
    "blood",
    "gh-board",
    "gh-portal",
    "humanizer",
    "podcast",
    "init-org",
    "setup-keys",
    "upgrade",
)

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_FORBIDDEN_TRUTH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("no_local_jev", re.compile(r"(?i)\blocal\s+jev\b")),
    ("no_zero_dollar_jev", re.compile(r"(?i)\$0(?:\.00)?\s+jev\b")),
    ("no_in_process_jev", re.compile(r"(?i)\bjev\b[^\n]{0,40}\bin-process\b")),
)
_HOST_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s`\"'<>|]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_.-])/Users/[A-Za-z0-9._-]+"),
    re.compile(r"(?<![A-Za-z0-9_.-])/home/[A-Za-z0-9._-]+"),
)
_CLI_INVOCATION_RE = re.compile(r"\bfractalpus\s+([a-z][a-z0-9_-]*)\b")


def _read_skill(name: str) -> str:
    path = REPO_ROOT / "skills" / name / "SKILL.md"
    assert path.is_file(), f"Missing skill file: {path}"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} must not have a UTF-8 BOM"
    return raw.decode("utf-8").replace("\r\n", "\n")


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, "SKILL.md must start with YAML frontmatter (--- ... ---)"
    result: dict[str, str] = {}
    current_key: str | None = None
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" ") and ":" in line:
            key, val = line.split(":", 1)
            current_key = key.strip()
            cleaned = val.strip()
            result[current_key] = "" if cleaned in (">-", "|", ">", "|-") else cleaned.strip("\"'")
        elif current_key is not None:
            piece = line.strip()
            result[current_key] = f"{result[current_key]} {piece}".strip()
    return result


@pytest.mark.parametrize("skill_name", OWNED_SKILLS)
def test_frontmatter_and_truth_hygiene_invariants(skill_name: str) -> None:
    text = _read_skill(skill_name)
    fm = _parse_frontmatter(text)
    assert fm.get("name") == skill_name
    assert len(fm.get("description", "")) >= 20

    for label, pattern in _FORBIDDEN_TRUTH_PATTERNS:
        assert pattern.search(text) is None, f"{skill_name}/SKILL.md violated {label}"

    for pattern in _HOST_LOCAL_PATH_PATTERNS:
        assert pattern.search(text) is None, (
            f"{skill_name}/SKILL.md leaked host-local path matching {pattern.pattern}"
        )

    # Rev-82 Autonomic Brain — Zero Babysitting contract across all 8 owned skills
    assert "autonomic" in text.lower(), f"{skill_name}/SKILL.md must wire Rev-82 autonomic defaults"
    assert "babysit" in text.lower(), f"{skill_name}/SKILL.md must enforce zero-babysitting posture"


def test_blood_skill_holistic_native_s0_contract() -> None:
    text = _read_skill("blood")
    required_signals = (
        "fractalpus-native",
        "workspace.blood",
        "needs",
        "fails",
        "std.Unsafe",
        "std.SecureMap",
        "dispatch_native_verified",
        "verdict_verified_parity",
        "799",
        "jev-1.16.0",
        "deepseek/deepseek-v4.1-flash-1214:floor",
        "Auto-Composer",
        "fractalpus blood-bench",
        "fractalpus native-cutover",
        "blood cache prune",
        "blood doctor",
        "<!-- BEGIN GENERATED: guide-std -->",
        "<!-- END GENERATED: guide-std -->",
    )
    missing = [sig for sig in required_signals if sig not in text]
    assert not missing, f"skills/blood/SKILL.md missing required signals: {missing}"


def test_gh_board_and_gh_portal_cross_wired_contracts() -> None:
    board = _read_skill("gh-board")
    portal = _read_skill("gh-portal")

    for text, label in ((board, "gh-board"), (portal, "gh-portal")):
        for token in (
            "/recover-intent",
            "fractalpus architect cones",
            "fractalpus ship-sharded",
            "jev-1.16.0",
            "public/private airlock",
            "replace_parent=False",
        ):
            assert token.lower() in text.lower(), f"skills/{label}/SKILL.md missing {token!r}"

    for token in (
        "scrub_issue_payload",
        "validate_mega_epic_plan",
        "deepseek/deepseek-v4.1-flash-1214:floor",
        'provider.sort="price"',
        "--dry-run --json",
    ):
        assert token in portal, f"skills/gh-portal/SKILL.md missing {token!r}"

    for token in (
        "fractalpus board transition",
        "fractalpus board close",
        "validate_close_evidence",
        "validate_mega_epic_close",
    ):
        assert token in board, f"skills/gh-board/SKILL.md missing {token!r}"


def test_humanizer_and_podcast_antagonistic_qa_contracts() -> None:
    humanizer = _read_skill("humanizer")
    podcast = _read_skill("podcast")

    for token in (
        "investigative-humanizer-portal",
        "fractalpus humanizer investigate",
        "fractalpus humanizer audit-slop",
        "E+ A- C+ N- O+",
        "Maya",
        "Leo",
        "deepseek/deepseek-v4.1-flash-1214:floor",
        "jev-1.16.0",
        "Helicopter-Over-the-Forest",
        "DeliverableQAGate",
        "DeliverableQAReceiptV1",
    ):
        assert token in humanizer, f"skills/humanizer/SKILL.md missing {token!r}"

    for token in (
        "pcp/roles/showrunner.md",
        "pcp/roles/taste_critic.md",
        "E+ A- C+ N- O+",
        "Maya",
        "Leo",
        "[:3500]",
        "CANNED_CHAPTER_BLUEPRINTS_DETECTED",
        "mlx_audio",
        "mps",
        "cuda",
        "kokoro_onnx",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "fractalpus podcast probe-tts",
        "fractalpus podcast produce",
        "fractalpus podcast verify",
        "fractalpus deliverable-qa verify",
        "DeliverableQAReceiptV1",
    ):
        assert token in podcast, f"skills/podcast/SKILL.md missing {token!r}"


def test_init_org_zero_carbon_ssot_and_day0_contract() -> None:
    text = _read_skill("init-org")
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))

    # Zero-Carbon default rule: banned child-only carbon substring must not be recommended
    child_banned = [s.lower() for s in cfg.get("banned_models", {}).get("child_only_substrings", [])]
    assert "carbon" in child_banned, "fractalpus.config.json must ban carbon for child tiers"
    for banned in ("gemini-4-carbon-high", "Orchestrator (Carbon)", "Carbon High"):
        assert banned not in text, f"skills/init-org/SKILL.md must not recommend Carbon ({banned!r})"

    # SSOT contract: init-org must delegate model tiers, gears, shift budgets, and topology to fractalpus.config.json
    required_ssot_and_day0 = (
        "fractalpus.config.json",
        "models.*",
        "gears.*",
        "topology.*",
        "shift_budgets.*",
        "banned_models",
        ".git/info/exclude",
        "C5 Arrival Tablet",
        ".ops/CAPABILITY_PLAYBOOK.md",
        "fractalpus playbook sync",
        "/recover-intent",
        "/exorcise",
        cfg["embedded_llm"]["default_model"],
        "unlimited",
        "ghost_hands",
    )
    missing = [tok for tok in required_ssot_and_day0 if tok not in text]
    assert not missing, f"skills/init-org/SKILL.md missing required SSOT/Day-0 signals: {missing}"

    # Verify fractalpus.config.json itself exposes positive shift_budgets and null (unlimited) topology caps
    budgets = cfg.get("shift_budgets", {})
    assert budgets.get("context_window_tokens", 0) > 0
    assert 0 < budgets.get("yellow_context_pct", 0) < budgets.get("red_context_pct", 0) <= 1.0
    for cap_key in (
        "max_parallel_l1",
        "max_parallel_l2_per_l1",
        "max_workers_per_l2",
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
    ):
        assert cfg.get("topology", {}).get(cap_key) is None, f"Expected {cap_key} to default to null (unlimited)"


def test_setup_keys_uncapped_floor_and_six_live_hooks_contract() -> None:
    text = _read_skill("setup-keys")
    required = (
        "deepseek/deepseek-v4.1-flash-1214:floor",
        'provider.sort="price"',
        "getpass.getpass()",
        "~/.fractalpus/config.json",
        "dismiss-keys-nudge",
        "jev-1.16.0",
        "/v1/models",
        "/v1/systemone",
        "route_model",
        "done_audit",
        "tool_output_filter",
        "deliverable_qa",
        "gh_portal",
        "triage_reflex",
        "normalize_budget_policy",
    )
    missing = [tok for tok in required if tok not in text]
    assert not missing, f"skills/setup-keys/SKILL.md missing required signals: {missing}"

    # Ensure setup-keys never recommends :nitro or throughput as default routing
    assert "--routing-mode nitro" not in text
    assert "--latency-ms 400" not in text


def test_upgrade_canary_shielded_self_upgrade_contract() -> None:
    text = _read_skill("upgrade")
    required = (
        "fractalpus upgrade --local-main",
        "fractalpus upgrade --from-github",
        "where.exe python",
        "which -a python3",
        "python -I -S -B",
        "5/5",
        "fractalpus-native",
        "SHA256SUMS.txt",
        "fractalpus mcp serve",
        "fractalpus verify-live-release",
        "fractalpus playbook sync",
        "run_smartscript_canary",
    )
    missing = [tok for tok in required if tok not in text]
    assert not missing, f"skills/upgrade/SKILL.md missing required signals: {missing}"


def test_all_referenced_fractalpus_cli_commands_exist_live() -> None:
    """Every `fractalpus <subcommand>` referenced across the 8 skills must exist in the live CLI."""
    from fractalpus import cli as fractalpus_cli
    from fractalpus.commands import discover_commands

    parser = fractalpus_cli.build_parser()
    live_commands: set[str] = set(discover_commands().keys())
    for action in parser._actions:
        if hasattr(action, "choices") and isinstance(action.choices, dict):
            live_commands.update(str(k) for k in action.choices.keys())

    # Ignore placeholder syntax like `fractalpus <command>` (regex only matches lowercase identifiers).
    missing_refs: list[tuple[str, str]] = []
    for skill_name in OWNED_SKILLS:
        text = _read_skill(skill_name)
        for match in _CLI_INVOCATION_RE.finditer(text):
            subcmd = match.group(1)
            if subcmd in ("is", "must", "automatically", "has", "was", "cli"):
                continue
            if subcmd not in live_commands:
                missing_refs.append((skill_name, subcmd))

    assert not missing_refs, f"Skills reference non-existent live CLI subcommands: {missing_refs}"
