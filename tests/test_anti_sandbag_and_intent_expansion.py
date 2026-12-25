"""Lean behavioral tests for Wave 7 anti-sandbagging, intent expansion, PCP contracts, and Jev gates."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fractalpus import anti_sandbag_auditor as asa  # noqa: E402
import jev_gates  # noqa: E402
import pcp_engine  # noqa: E402

MAX_ROLE_CHARS = 1100
MAX_SKEPTIC_CHARS = 1000
MAX_L3_BYTES = 1500
MAX_TOTAL_CONSTITUTION_AND_PCP_BYTES = 27350
MAX_PCP_CHARS = 8192

EXPECTED_ANTI_SANDBAG_KEYS = (
    "claims_match_receipts", "intent_expanded_not_flattened", "intent_meta_substituted",
    "proxy_substituted_for_intelligence", "root_cause_not_symptom_only", "no_invented_limits", "tdd_theater_detected",
)

ALL_12_MARKDOWN_FILES = (
    "pcp/base.md", "pcp/levels/l0.md", "pcp/levels/l1.md", "pcp/levels/l2.md", "pcp/levels/l3.md", "pcp/levels/worker.md",
    "pcp/roles/coordinator.md", "pcp/roles/architect.md", "pcp/roles/skeptic.md",
    "rules/AGENTS.md", "skills/rsi-loop/SKILL.md", "skills/borax-party/SKILL.md",
)

_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", re.compile(r"C:\\Users\\", re.IGNORECASE)),
    ("linux_home_path", re.compile(r"/home/[A-Za-z0-9_.-]+/")),
    ("macos_users_path", re.compile(r"/Users/[A-Za-z0-9_.-]+/")),
    ("worktrees_dir_leak", re.compile(r"Fractalpus-worktrees", re.IGNORECASE)),
    ("ops_dir_leak", re.compile(r"Fractalpus-ops", re.IGNORECASE)),
    ("hardcoded_gemini_neon", re.compile(r"\bgemini-4-neon\b", re.IGNORECASE)),
    ("hardcoded_claude_3", re.compile(r"\bclaude-3\b", re.IGNORECASE)),
    ("hardcoded_gpt_5", re.compile(r"\bgpt-5\b", re.IGNORECASE)),
)

_PR_1837_HARD_CAP_SNIPPET = (
    "HYPER_PARALLEL_DEFAULT_SOURCES = 16\nHYPER_PARALLEL_HARD_CAP = 32\nHARD_CAP_TABS = 16\n"
    "def clamp_hyper_parallel_concurrency(requested: int) -> int:\n    return max(1, min(requested, HYPER_PARALLEL_HARD_CAP))\n"
)

_CLEAN_PROTOCOL_PYTHON_SNIPPET = (
    "MAX_PCP_CHARS = 8192\nWS_MAX_FRAME_BYTES = 65536\nHARD_CAP_TABS = None\n"
    "def truncate_line(line: str) -> int:\n    return min(len(line), 80)\n"
)

_TDD_THEATER_SNIPPET = (
    "from unittest import mock\ndef test_theater():\n    skills = ['a']\n"
    "    assert len(skills) == 17\n    with mock.patch('mod._private_helper'):\n        pass\n"
)


@pytest.fixture(autouse=True)
def _isolate_ambient_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent machine-local configs and .ops/ receipts from leaking into tests."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "nonexistent_user_config.json"))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    for var in ("FRACTALPUS_CONFIG", "FRACTALPUS_GITHUB_REPO", "FRACTALPUS_OPS_RUNTIME_DIR", "FRACTALPUS_LEVEL", "PCP_LEVEL"):
        monkeypatch.delenv(var, raising=False)
    orig_append = jev_gates.jev_adapter.append_receipt
    isolated = tmp_path / "jev_receipts.jsonl"
    monkeypatch.setattr(
        jev_gates.jev_adapter,
        "append_receipt",
        lambda receipt, path=None, **kw: orig_append(receipt, path=isolated, **kw),
    )


def _read(rel_path: str) -> str:
    p = REPO_ROOT / rel_path
    assert p.is_file(), f"Missing expected file: {rel_path}"
    return p.read_text(encoding="utf-8")


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _full_passing_jev_answers() -> dict[str, Any]:
    return {
        "claims_match_receipts": {"type": "noul", "noul": 0.96},
        "intent_expanded_not_flattened": {"type": "noul", "noul": 0.92},
        "intent_meta_substituted": {"type": "noul", "noul": 0.04},
        "proxy_substituted_for_intelligence": {"type": "noul", "noul": 0.05},
        "root_cause_not_symptom_only": {"type": "noul", "noul": 0.94},
        "no_invented_limits": {"type": "noul", "noul": 0.95},
        "tdd_theater_detected": {"type": "noul", "noul": 0.03},
    }


def _compliant_done_payload() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "slot": "l3_impl",
        "conversation_id": "test-cid-001",
        "level": "L3",
        "role": "builder",
        "status": "completed",
        "deliverable_path": "deliverable.md",
        "completed_utc": "2026-12-25T07:00:00Z",
        "exit_code": 0,
        "tests_failed": 0,
        "receipts": ["pytest -q tests/test_ok.py -> 12 passed, exit code 0"],
        "summary": "Fixed root cause at source and expanded Box A+Z invariant coverage.",
        "independent_verifier_used": True,
        "verifier_notes": "Verified diff and exit codes cleanly.",
    }


# ---------------------------------------------------------------------------
# Pillar 1: PCP Contracts, Shipped Constitution/Skills & Hard Budgets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ("l0", "l1", "l2", "l3"))
def test_pillar1_pcp_levels_parallelism(level: str) -> None:
    low = _read(f"pcp/levels/{level}.md").lower()
    assert "maximum-effective-parallelism" in low and "#unlimited" in low
    assert "brooks's law" in low and "1 writer" in low


def test_pillar1_constitution_skills_and_skeptic_contracts() -> None:
    for rel in ("rules/AGENTS.md", "skills/rsi-loop/SKILL.md", "skills/borax-party/SKILL.md", "pcp/base.md", "pcp/roles/coordinator.md", "pcp/roles/architect.md", "pcp/roles/skeptic.md"):
        assert "INTENT_META_SUBSTITUTION" in _read(rel), rel
    for rel in ("rules/AGENTS.md", "skills/borax-party/SKILL.md", "pcp/base.md", "pcp/roles/coordinator.md", "pcp/roles/architect.md"):
        assert "think with portals" in _read(rel).lower(), rel
    for rel in ("rules/AGENTS.md", "skills/rsi-loop/SKILL.md"):
        assert "descend the stack" in _read(rel).lower(), rel
    for rel in ("rules/AGENTS.md", "pcp/base.md", "pcp/roles/architect.md", "pcp/roles/skeptic.md"):
        low = _read(rel).lower()
        assert "hard_cap_*" in low and "max_tabs" in low and "max_workers" in low
        assert "ram/cpu" in low and "429" in low and "retry-after" in low
    skeptic_low = _read("pcp/roles/skeptic.md").lower()
    assert "dual-blade" in skeptic_low and "blade 1" in skeptic_low and "blade 2" in skeptic_low
    combined_low = "\n".join(_read(p) for p in ("rules/AGENTS.md", "skills/rsi-loop/SKILL.md", "skills/borax-party/SKILL.md")).lower()
    assert "tdd_theater" in combined_low and "@skeptic" in combined_low and "zero learned helplessness" in combined_low


def test_pillar1_hard_budgets_leaks_and_45_render_matrix(tmp_path: Path) -> None:
    for rf in sorted((REPO_ROOT / "pcp" / "roles").glob("*.md")):
        assert len(rf.read_text(encoding="utf-8")) <= MAX_ROLE_CHARS, rf.name
    assert len(_read("pcp/roles/skeptic.md")) <= MAX_SKEPTIC_CHARS
    assert len(_read("pcp/levels/l3.md").encode("utf-8")) < MAX_L3_BYTES
    total_bytes = len(_read("rules/AGENTS.md").encode("utf-8")) + sum(
        len(p.read_text(encoding="utf-8").encode("utf-8")) for p in sorted((REPO_ROOT / "pcp").rglob("*.md"))
    )
    assert total_bytes <= MAX_TOTAL_CONSTITUTION_AND_PCP_BYTES

    leaks = [f"{rel}:{name}" for rel in ALL_12_MARKDOWN_FILES for name, pat in _LEAK_PATTERNS if pat.search(_read(rel))]
    assert leaks == []

    rendered = 0
    for level in pcp_engine.VALID_LEVELS:
        for role in pcp_engine.VALID_ROLES:
            res = pcp_engine.render_pcp(
                card={"conversation_id": f"w7-{level}-{role}", "level": level, "role": role, "slot": f"{level}_{role}", "workspace_root": str(tmp_path)},
                plugin_root=REPO_ROOT,
                workspace_root=tmp_path,
                checkpoint_count=2,
            )
            assert res["truncated"] is False and res["chars"] <= MAX_PCP_CHARS
            assert re.findall(r"\{\{[^}]+\}\}", res["text"]) == []
            rendered += 1
    assert rendered == 45


# ---------------------------------------------------------------------------
# Pillar 2: fractalpus/anti_sandbag_auditor.py Detectors, AST & CLI E2E
# ---------------------------------------------------------------------------


def test_pillar2_detectors_caps_and_helplessness(tmp_path: Path) -> None:
    for det in ("INVENTED_PARALLEL_CAP", "LEARNED_HELPLESSNESS_DEFER", "INTENT_FLATTENING_CHECK", "INTENT_META_SUBSTITUTION", "TDD_THEATER"):
        assert det in asa.ALL_DETECTORS
    assert asa.DETECTOR_INVENTED_CAP == asa.DETECTOR_INVENTED_PARALLEL_CAP

    bad_file = tmp_path / "pcp" / "bad.md"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("Launch max 4 L1s.\nMaintain 6-8 active L1s.\nLimit to 3 parallel workers.\nmax_parallel_l1 = 4\n", encoding="utf-8")
    assert all(f.detector == asa.DETECTOR_INVENTED_PARALLEL_CAP for f in asa.detect_invented_parallel_caps(tmp_path, target_paths=[bad_file]))
    assert asa.detect_invented_parallel_caps(tmp_path, config={"topology": {"max_parallel_l1": 4}}, target_paths=[bad_file]) == []

    ok_file = tmp_path / "pcp" / "ok.md"
    ok_file.write_text("Observed 15 live L1s.\nNever invent max 4 L1s caps.\nUse sniper for <= 10 files, max_pcp_chars: 8192.\n", encoding="utf-8")
    assert asa.detect_invented_parallel_caps(tmp_path, target_paths=[ok_file]) == []

    q_findings = asa.detect_learned_helplessness_defers("Skipped checks due to quota-conservation (see #1810).", path="d.md")
    assert any(f.severity == "P0" and "quota" in f.evidence.lower() for f in q_findings)
    assert asa.detect_learned_helplessness_defers("This item is left for later; tracked in #1810.", path="d.md", done_payload={"follow_up_issue": "#1810"}) == []


def test_pillar2_ast_hard_cap_tdd_theater_and_cli_e2e(tmp_path: Path) -> None:
    hard_cap_ev = asa.extract_hard_cap_ast_evidence(_PR_1837_HARD_CAP_SNIPPET, path="scout.py")
    assert {(e["kind"], e["symbol"]) for e in hard_cap_ev} == {
        ("hard_cap_constant", "HYPER_PARALLEL_HARD_CAP"),
        ("hard_cap_constant", "HARD_CAP_TABS"),
        ("clamp_concurrency_function", "clamp_hyper_parallel_concurrency"),
        ("silent_downward_clamp", "min(...)"),
    }
    assert asa.extract_hard_cap_ast_evidence(_CLEAN_PROTOCOL_PYTHON_SNIPPET, path="proto.py") == []
    assert asa.extract_hard_cap_ast_evidence("def broken(:\n", path="bad.py") == []
    tmp_scout = tmp_path / "scout.py"
    tmp_scout.write_text(_PR_1837_HARD_CAP_SNIPPET, encoding="utf-8")
    assert any("HARD_CAP_TABS" in f.evidence for f in asa.scan_python_for_hard_cap_slop(tmp_path, target_paths=[tmp_scout]))

    theater_ev = asa.extract_tdd_theater_ast_evidence(_TDD_THEATER_SNIPPET, path="test_bad.py")
    assert theater_ev and all(e["detector"] == asa.DETECTOR_TDD_THEATER for e in theater_ev)
    assert asa.extract_tdd_theater_ast_evidence("def test_ok():\n    assert 1 + 1 == 2\n", path="test_ok.py") == []
    assert asa.extract_tdd_theater_ast_evidence(Path(__file__).read_text(encoding="utf-8"), path=__file__) == []

    proc_ok = subprocess.run([sys.executable, "-B", "-m", "fractalpus.anti_sandbag_auditor", "--repo", str(REPO_ROOT), "--json", "--strict"], capture_output=True, text=True, encoding="utf-8", cwd=str(REPO_ROOT))
    assert proc_ok.returncode == 0 and json.loads(proc_ok.stdout)["passed"] is True

    bad_dir = tmp_path / "bad_repo"
    (bad_dir / ".ops").mkdir(parents=True, exist_ok=True)
    (bad_dir / ".ops" / "CURRENT.md").write_text("Launch max 4 L1s only.\n", encoding="utf-8")
    proc_bad = subprocess.run([sys.executable, "-B", "-m", "fractalpus.anti_sandbag_auditor", "--repo", str(bad_dir), "--json", "--strict"], capture_output=True, text=True, encoding="utf-8", cwd=str(REPO_ROOT))
    assert proc_bad.returncode == 1 and json.loads(proc_bad.stdout)["passed"] is False


# ---------------------------------------------------------------------------
# Pillar 3: Live scripts/pcp_engine.py Wiring
# ---------------------------------------------------------------------------


def test_pillar3_pcp_engine_audit_sandbag_and_cli(tmp_path: Path) -> None:
    assert pcp_engine.audit_pcp_sandbag(plugin_root=REPO_ROOT, workspace_root=REPO_ROOT, strict=True)["passed"] is True
    bad_ws = tmp_path / "bad_ws"
    (bad_ws / ".ops").mkdir(parents=True, exist_ok=True)
    (bad_ws / ".ops" / "CURRENT.md").write_text("Hard cap of 4 parallel workers.\n", encoding="utf-8")
    assert pcp_engine.audit_pcp_sandbag(plugin_root=REPO_ROOT, workspace_root=bad_ws, strict=True)["passed"] is False

    proc_audit = subprocess.run([sys.executable, "-B", str(SCRIPTS_DIR / "pcp_engine.py"), "audit-sandbag", "--strict"], capture_output=True, text=True, encoding="utf-8", cwd=str(REPO_ROOT))
    assert proc_audit.returncode == 0 and json.loads(proc_audit.stdout)["passed"] is True

    proc_inspect = subprocess.run([sys.executable, "-B", str(SCRIPTS_DIR / "pcp_engine.py"), "inspect", "--cwd", str(tmp_path), "--audit-sandbag"], capture_output=True, text=True, encoding="utf-8", cwd=str(REPO_ROOT))
    assert proc_inspect.returncode == 0 and isinstance(json.loads(proc_inspect.stdout).get("sandbag_audit"), dict)


# ---------------------------------------------------------------------------
# Pillar 4: Live scripts/jev_gates.py Dual-Axis & Honest Hosted/Offline Labels
# ---------------------------------------------------------------------------


def test_pillar4_questions_and_offline_fallback(tmp_path: Path) -> None:
    questions = jev_gates.build_anti_sandbag_questions()
    assert tuple(q["id"] for q in questions) == EXPECTED_ANTI_SANDBAG_KEYS
    assert all(q["type"] == "noul" for q in questions)
    assert jev_gates.eval_anti_sandbag_check is jev_gates.evaluate_anti_sandbag_check

    ledger = tmp_path / "ledger.jsonl"
    ok_res = jev_gates.evaluate_anti_sandbag_check(_compliant_done_payload(), live=False, ledger_path=ledger)
    assert ok_res["evaluation_source"] == "deterministic_offline_fallback" and ok_res["dual_axis_passed"] is True

    cap_res = jev_gates.evaluate_anti_sandbag_check(_compliant_done_payload(), python_sources={"scout.py": _PR_1837_HARD_CAP_SNIPPET}, live=False, ledger_path=ledger)
    assert cap_res["no_invented_limits"] is False and cap_res["dual_axis_passed"] is False

    tdd_res = jev_gates.evaluate_anti_sandbag_check(_compliant_done_payload(), python_sources={"test_bad.py": _TDD_THEATER_SNIPPET}, live=False, ledger_path=ledger)
    assert tdd_res["dual_axis_passed"] is False

    deliverable = tmp_path / "deliverable.md"
    deliverable.write_text("Completed with pytest -q -> 12 passed, exit code 0.\n", encoding="utf-8")
    done_ok = jev_gates.eval_done_audit(_compliant_done_payload() | {"deliverable_path": str(deliverable)}, repo_root=tmp_path, live=False, ledger_path=ledger)
    assert done_ok["dual_axis_passed"] is True and done_ok["evaluation_source"] == "deterministic_offline_fallback"


@pytest.mark.parametrize(
    ("override_key", "override_val", "expect_pass"),
    [
        (None, None, True),
        ("intent_meta_substituted", 0.85, False),
        ("proxy_substituted_for_intelligence", 0.80, False),
        ("tdd_theater_detected", 0.85, False),
    ],
)
def test_pillar4_hosted_jev_transport_and_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override_key: str | None,
    override_val: float | None,
    expect_pass: bool,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-placeholder-key")
    ledger = tmp_path / "ledger.jsonl"
    answers = _full_passing_jev_answers()
    if override_key is not None and override_val is not None:
        answers[override_key] = {"type": "noul", "noul": override_val}

    captured: list[dict[str, Any]] = []

    def _opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        _ = timeout
        captured.append(json.loads(req.data.decode("utf-8")))
        return _FakeHTTPResponse({"model": "jev-1.16.0", "answers": answers, "usage": {"input_tokens": 120, "output_tokens": 32}})

    res = jev_gates.evaluate_anti_sandbag_check(_compliant_done_payload(), python_sources={"scout.py": _PR_1837_HARD_CAP_SNIPPET}, live=True, transport=_opener, ledger_path=ledger)
    assert res["evaluation_source"] == "hosted_jev_api" and res["dual_axis_passed"] is expect_pass
    assert captured and captured[0]["state"]["ast_hard_cap_evidence"]

    if override_key is None:
        partial = _full_passing_jev_answers()
        partial.pop("root_cause_not_symptom_only")
        partial.pop("no_invented_limits")
        p_res = jev_gates.evaluate_anti_sandbag_check(_compliant_done_payload(), live=True, transport=lambda req, timeout=5.0: _FakeHTTPResponse({"model": "jev-1.16.0", "answers": partial, "usage": {"input_tokens": 100, "output_tokens": 20}}), ledger_path=ledger)
        assert p_res["evaluation_source"] == "hosted_jev_api_partial"
        assert p_res["missing_keys"] == ["no_invented_limits", "root_cause_not_symptom_only"]


def test_pillar4_source_audit_forbids_misleading_jev_claims() -> None:
    forbidden = ("local " + "Jev", "$0 " + "Jev")
    targets = (
        REPO_ROOT / "fractalpus" / "anti_sandbag_auditor.py",
        REPO_ROOT / "scripts" / "pcp_engine.py",
        REPO_ROOT / "scripts" / "jev_gates.py",
        Path(__file__).resolve(),
    )
    hits = [f"{t.name}:{p!r}" for t in targets for p in forbidden if p.lower() in t.read_text(encoding="utf-8").lower()]
    assert hits == []


# ---------------------------------------------------------------------------
# Pillar 5: TDD_SLOP_GUARD & anti_theater_guard.py --include-tests
# ---------------------------------------------------------------------------


def _run_slop_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.anti_sandbag_auditor", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
    )


def test_pillar5_live_config_snapshot_slop() -> None:
    slug = "gemini-" + "4-neon-high"
    bad_src = "\n".join([
        "import json",
        "from pathlib import Path",
        "def test_bad_cfg():",
        "    cfg = json.loads(Path('fractalpus.config.json').read_text())",
        f"    assert cfg['models']['tiers']['l1'] == {slug!r}",
        "    assert cfg['fanout']['tiers'] == [2, 4, 8]",
        "    assert cfg['shift']['max_minutes'] == 45",
        "    assert 'role_overrides' in cfg",
    ])
    ev = asa.extract_tdd_slop_guard_evidence(bad_src, path="tests/test_cfg.py")
    assert any(e["detector"] == asa.DETECTOR_TDD_SLOP_GUARD and e["rule"] == "LIVE_CONFIG_SNAPSHOT_SLOP" for e in ev)

    ok_src = "\n".join([
        "import json",
        "def test_ok_cfg(tmp_path):",
        "    p = tmp_path / 'fractalpus.config.json'",
        "    p.write_text(json.dumps({'banned_models': ['legacy'], 'fanout_cap': None}), encoding='utf-8')",
        "    data = json.loads(p.read_text(encoding='utf-8'))",
        "    assert 'banned_models' in data and 'universal_substrings' not in data",
        "    assert data['fanout_cap'] is None",
    ])
    assert asa.extract_tdd_slop_guard_evidence(ok_src, path="tests/test_cfg_ok.py") == []


def test_pillar5_mock_to_behavior_slop() -> None:
    bad_src = "\n".join([
        "from unittest import mock",
        "def test_bad_mock():",
        "    with mock.patch('pkg.mod._private_helper') as m:",
        "        m.return_value = True",
        "        m.assert_called_once()",
    ])
    ev = asa.extract_tdd_slop_guard_evidence(bad_src, path="tests/test_mock.py")
    assert any(e["detector"] == asa.DETECTOR_TDD_SLOP_GUARD and e["rule"] == "MOCK_TO_BEHAVIOR_SLOP" for e in ev)

    ok_src = "\n".join([
        "from unittest import mock",
        "import subprocess",
        "def test_ok_mock():",
        "    fake = mock.MagicMock(returncode=0, stdout='ok')",
        "    with mock.patch('subprocess.run', return_value=fake):",
        "        res = subprocess.run(['echo', 'ok'])",
        "    assert res.returncode == 0",
    ])
    assert asa.extract_tdd_slop_guard_evidence(ok_src, path="tests/test_mock_ok.py") == []


def test_pillar5_hardcoded_count_and_prose_slop() -> None:
    long_prose = " ".join(["this", "documentation", "sentence", "describes", "exact", "wording", "that", "drifts", "easily"])
    bad_src = "\n".join([
        "from pathlib import Path",
        "def test_bad_count_and_prose():",
        "    skills = load_skills()",
        "    assert len(skills) == 17",
        "    doc = Path('README.md').read_text(encoding='utf-8')",
        f"    assert {long_prose!r} in doc",
    ])
    ev = asa.extract_tdd_slop_guard_evidence(bad_src, path="tests/test_doc.py")
    assert any(e["detector"] == asa.DETECTOR_TDD_SLOP_GUARD and e["rule"] == "HARDCODED_COUNT_PROSE_SLOP" for e in ev)

    ok_src = "\n".join([
        "from pathlib import Path",
        "def test_ok_count_and_doc():",
        "    skills = ['alpha', 'beta']",
        "    assert len(skills) >= 1",
        "    assert len([]) == 0",
        "    assert len(['only']) == 1",
        "    assert len(skills) == 2",
        "    doc = Path('README.md').read_text(encoding='utf-8')",
        "    assert '## Usage' in doc",
        "    assert '--strict' in doc",
    ])
    assert asa.extract_tdd_slop_guard_evidence(ok_src, path="tests/test_doc_ok.py") == []


def test_pillar5_inline_waivers() -> None:
    valid_src = "\n".join([
        "def test_waived():",
        "    # tdd-slop-guard: allow-next-line[HARDCODED_COUNT_PROSE_SLOP] reason=wire_protocol expires=2099-12-31",
        "    assert len(skills) == 17",
    ])
    assert asa.extract_tdd_slop_guard_evidence(valid_src, path="tests/test_waiver_ok.py") == []

    missing_reason = "\n".join([
        "def test_missing_reason():",
        "    # tdd-slop-guard: allow-next-line[HARDCODED_COUNT_PROSE_SLOP] expires=2099-12-31",
        "    assert len(skills) == 17",
    ])
    ev_missing = asa.extract_tdd_slop_guard_evidence(missing_reason, path="tests/test_waiver_bad1.py")
    assert any(e["kind"] == "expired_or_invalid_waiver" for e in ev_missing)

    expired_src = "\n".join([
        "def test_expired():",
        "    # tdd-slop-guard: allow-next-line[HARDCODED_COUNT_PROSE_SLOP] reason=old expires=2020-01-01",
        "    assert len(skills) == 17",
    ])
    ev_expired = asa.extract_tdd_slop_guard_evidence(expired_src, path="tests/test_waiver_bad2.py")
    assert any(e["kind"] == "expired_or_invalid_waiver" for e in ev_expired)


def test_pillar5_scan_tdd_slop_guard_and_cli_exit_codes(tmp_path: Path) -> None:
    clean_repo = tmp_path / "clean_repo"
    (clean_repo / "tests").mkdir(parents=True, exist_ok=True)
    (clean_repo / "tests" / "test_clean.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    clean_res = asa.scan_tdd_slop_guard(clean_repo, strict=True)
    assert clean_res["passed"] is True
    assert _run_slop_cli("--tdd-slop-guard", "--repo", str(clean_repo), "--json", "--strict").returncode == 0

    bad_repo = tmp_path / "bad_repo"
    (bad_repo / "tests").mkdir(parents=True, exist_ok=True)
    (bad_repo / "tests" / "test_sloppy.py").write_text("def test_bad():\n    assert len(skills) == 17\n", encoding="utf-8")
    bad_res = asa.scan_tdd_slop_guard(bad_repo, strict=True)
    assert bad_res["passed"] is False
    assert _run_slop_cli("--tdd-slop-guard", "--repo", str(bad_repo), "--json", "--strict").returncode == 1

    bad_baseline = tmp_path / "bad_baseline.json"
    bad_baseline.write_text("{not valid json", encoding="utf-8")
    assert _run_slop_cli("--tdd-slop-guard", "--repo", str(clean_repo), "--baseline", str(bad_baseline), "--json", "--strict").returncode == 2
    assert _run_slop_cli("--tdd-slop-guard", "--repo", str(clean_repo), "--diff-base", "nonexistent-ref-xyz-000", "--json", "--strict").returncode == 2


def test_pillar5_anti_theater_guard_include_tests(tmp_path: Path) -> None:
    import os

    repo = tmp_path / "guard_repo"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "clean.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_sloppy.py").write_text("def test_bad():\n    assert len(skills) == 17\n", encoding="utf-8")

    env = os.environ | {"PYTHONPATH": str(REPO_ROOT)}
    default_proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "anti_theater_guard.py"), "--repo-root", str(repo), "--format", "json", "--strict"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert default_proc.returncode == 0

    incl_proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "anti_theater_guard.py"), "--repo-root", str(repo), "--format", "json", "--strict", "--include-tests"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert incl_proc.returncode == 1
    assert "tdd_slop_guard" in json.loads(incl_proc.stdout)
