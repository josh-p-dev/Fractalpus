"""Offline unit & CLI E2E tests for `scripts/rsi_propose.py` (Epic #130 / Issue #131).

Pure stdlib + pytest, cross-OS, deterministic `tmp_path` fixtures using `acme/demo`.
"""
from __future__ import annotations

import ast
import datetime as dt
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RSI_PROPOSE_PATH = SCRIPTS_DIR / "rsi_propose.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402

VALID_MAST_CODES = frozenset({
    "FM-1.1", "FM-1.2", "FM-1.3", "FM-1.4", "FM-1.5",
    "FM-2.1", "FM-2.2", "FM-2.3", "FM-2.4", "FM-2.5", "FM-2.6",
    "FM-3.1", "FM-3.2", "FM-3.3",
})

REQUIRED_REPORT_KEYS = frozenset({
    "summary",
    "artifact_stats",
    "mast_breakdown",
    "category_breakdown",
    "findings",
    "scars",
    "plan",
    "disjointness",
    "warnings",
})

REQUIRED_SCAR_KEYS = frozenset({
    "id",
    "title",
    "mast_code",
    "receipt_verified",
    "falsifying_receipt",
    "valid_from",
    "valid_to",
    "owned_globs",
    "remediation",
    "frequency",
})

ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(RSI_PROPOSE_PATH), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module


def _load_rsi_module() -> Any:
    return load_sibling_module(
        RSI_PROPOSE_PATH.stem,
        base_dir=RSI_PROPOSE_PATH.parent,
        cache_name="rsi_propose_under_test",
    )


def _norm_glob(pat: str) -> str:
    return pat.replace("\\", "/").lstrip("./").strip()


def _literal_prefix(pat: str) -> str:
    parts: list[str] = []
    for seg in pat.split("/"):
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        parts.append(seg)
    return "/".join(parts)


def _globs_overlap(a_raw: str, b_raw: str) -> bool:
    """Independent conservative glob-overlap predicate for test assertions."""
    a = _norm_glob(a_raw)
    b = _norm_glob(b_raw)
    if not a or not b:
        return False
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    # Strip trailing /** to check directory containment
    a_base = a[:-3] if a.endswith("/**") else (a[:-2] if a.endswith("/*") else "")
    b_base = b[:-3] if b.endswith("/**") else (b[:-2] if b.endswith("/*") else "")
    if a_base and (b == a_base or b.startswith(a_base + "/")):
        return True
    if b_base and (a == b_base or a.startswith(b_base + "/")):
        return True
    a_wild = any(ch in a for ch in ("*", "?", "["))
    b_wild = any(ch in b for ch in ("*", "?", "["))
    if a_wild and b_wild:
        pa = _literal_prefix(a)
        pb = _literal_prefix(b)
        if pa and pb and (pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")):
            return True
    return False


def _find_independent_overlaps(groups: list[tuple[str, list[str]]]) -> list[tuple[str, str, str, str]]:
    hits: list[tuple[str, str, str, str]] = []
    for i in range(len(groups)):
        id_a, globs_a = groups[i]
        for j in range(i + 1, len(groups)):
            id_b, globs_b = groups[j]
            for ga in globs_a:
                for gb in globs_b:
                    if _globs_overlap(ga, gb):
                        hits.append((id_a, ga, id_b, gb))
    return hits


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_synthetic_ops_tree(root: Path, *, long_error: bool = False) -> Path:
    """Build a multi-wave synthetic ops tree covering every mined artifact class."""
    ops = root / "ops"
    ops.mkdir(parents=True, exist_ok=True)

    err_detail = (
        "Repeated transient gateway timeout during upstream sync: " + ("X" * 1200)
        if long_error
        else "Repeated transient gateway timeout during upstream sync"
    )

    # --- Wave 1 ---
    w1_l2 = ops / "wave1" / "l1_alpha" / "l2_builder"
    _write_json(
        w1_l2 / "DONE.json",
        {
            "slot": "l2_builder",
            "status": "done",
            "conversation_id": "cid-w1-builder",
            "deliverable_path": "deliverable.md",
            "completed_utc": "2026-12-10T10:00:00Z",
            "gh_issue_updated": True,
        },
    )
    _write_json(
        w1_l2 / "pcp_card.json",
        {
            "slot": "l2_builder",
            "conversation_id": "cid-w1-builder",
            # Missing model, role, level
        },
    )
    _write_jsonl(
        w1_l2 / "transcript.jsonl",
        [
            {"event": "stall", "message": "worker idle > 180s waiting on lock", "tool": "run_command"},
            {"event": "error", "error": err_detail, "command": "sync"},
            {"event": "error", "error": err_detail, "command": "sync"},
            {"event": "hook_block", "hook": "impulse_gate", "false_positive": True, "reason": "false positive on read-only grep"},
        ],
    )
    _write_json(
        ops / "wave1" / "l1_alpha" / "SHIFT_HANDOFF.json",
        {
            "slot": "l1_alpha",
            "trigger_reasons": ["steps=42>30", "compactions=2"],
            "completed_utc": "2026-12-10T11:00:00Z",
        },
    )
    _write_json(
        ops / "wave1" / "manifest_telemetry_wave1.json",
        {
            "wave": "wave1",
            "shifts": [
                {"slot": "l1_alpha", "level": "L1", "steps": 42, "turns": 38, "role": "coordinator"},
                {"slot": "l2_builder", "level": "L2", "steps": 19, "turns": 15, "role": "builder"},
            ],
        },
    )

    # --- Wave 2 ---
    w2_l2a = ops / "wave2" / "l1_beta" / "l2_patch"
    _write_json(
        w2_l2a / "DONE.json",
        {
            # Invalid DONE: missing completed_utc and deliverable_path, gh_issue_updated false
            "slot": "l2_patch",
            "status": "blocked",
            "gh_issue_updated": False,
            "error": err_detail,
        },
    )
    _write_json(
        w2_l2a / "pcp_card.json",
        {
            "slot": "l2_patch",
            "conversation_id": "cid-w2-patch",
            "model": None,
            "role": "",
            # Missing level
        },
    )
    _write_json(
        ops / "wave2" / "l1_beta" / "l2_registry.json",
        {
            "entries": [
                {"slot": "l2_patch", "model": None, "conversation_id": "", "role": "builder"},
                {"slot": "l2_review", "model": "gemini-test", "conversation_id": "cid-w2-rev", "level": None},
            ]
        },
    )
    _write_json(
        ops / "wave2" / "l1_beta" / "SHIFT_HANDOFF.json",
        {
            "slot": "l1_beta",
            "trigger_reasons": ["steps=55>30"],
            "completed_utc": "2026-12-11T09:00:00Z",
        },
    )
    _write_json(
        ops / "wave2" / "manifest_telemetry_wave2.json",
        {
            "wave": "wave2",
            "shifts": [
                {"slot": "l1_beta", "level": "L1", "steps": 55, "turns": 49, "role": "coordinator"},
            ],
        },
    )

    w2_l2b = ops / "wave2" / "l1_beta" / "l2_docs"
    _write_json(
        w2_l2b / "DONE.json",
        {
            "slot": "l2_docs",
            "status": "failed",
            "conversation_id": "cid-w2-docs",
            "gh_issue_updated": False,
        },
    )
    _write_jsonl(
        w2_l2b / "transcript.jsonl",
        [
            {"event": "repeated_error", "error": err_detail, "count": 4},
            {"event": "idle", "message": "stalled waiting on child process"},
        ],
    )

    # --- Hook telemetry JSONL ---
    _write_jsonl(
        ops / "wave2" / "impulse_hook_telemetry.jsonl",
        [
            {
                "event": "block",
                "hook": "topology_guard",
                "false_positive": True,
                "reason": "hook false positive blocked valid read-only check",
                "ts": "2026-12-11T08:15:00Z",
            },
            {
                "event": "guard_block",
                "hook": "impulse_gate",
                "false_positive": True,
                "reason": "hook false positive blocked pytest invocation",
                "ts": "2026-12-11T08:20:00Z",
            },
        ],
    )

    # --- Existing graveyard scars ---
    _write_jsonl(
        ops / ".ops" / "graveyard.jsonl",
        [
            {
                "id": "scar-prev-001",
                "title": "Previous repeated gateway timeout",
                "mast_code": "FM-2.1",
                "error": err_detail,
                "valid_from": "2026-12-09T00:00:00Z",
                "valid_to": None,
                "remediation": "Add bounded retry backoff in client adapter.",
            }
        ],
    )

    # --- Malformed / partial JSON & JSONL ---
    bad_json = ops / "wave2" / "l1_beta" / "bad_done" / "DONE.json"
    bad_json.parent.mkdir(parents=True, exist_ok=True)
    bad_json.write_text("{truncated json", encoding="utf-8")

    bad_jsonl = ops / "wave2" / "l1_beta" / "corrupt_hook.jsonl"
    bad_jsonl.write_text(
        '{"event": "ok", "hook": "gate"}\n{broken json line\n',
        encoding="utf-8",
    )

    return ops


# ---------------------------------------------------------------------------
# 1. Standalone --self-test and missing/invalid --ops-dir
# ---------------------------------------------------------------------------


def test_self_test_standalone() -> None:
    proc = _run_cli("--self-test")
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_missing_or_invalid_ops_dir_exits_2(tmp_path: Path) -> None:
    proc_missing = _run_cli("--json")
    assert proc_missing.returncode == 2

    nonexistent = tmp_path / "does_not_exist"
    proc_bad = _run_cli("--ops-dir", str(nonexistent), "--json")
    assert proc_bad.returncode == 2


# ---------------------------------------------------------------------------
# 2. Multi-wave mining, JSON schema, Markdown brief, malformed tolerance
# ---------------------------------------------------------------------------


def test_full_pipeline_json_md_scars_plan(tmp_path: Path) -> None:
    ops = _build_synthetic_ops_tree(tmp_path)
    out_plan = tmp_path / "out" / "plan.json"
    out_md = tmp_path / "out" / "rsi_brief.md"
    out_scars = tmp_path / "out" / "scars.jsonl"

    proc = _run_cli(
        "--ops-dir", str(ops),
        "--repo", "acme/demo",
        "--min-frequency", "1",
        "--out-plan", str(out_plan),
        "--out-md", str(out_md),
        "--out-scars", str(out_scars),
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"

    report = json.loads(proc.stdout)
    assert REQUIRED_REPORT_KEYS.issubset(report.keys())

    # Malformed files handled gracefully and reported
    stats = report["artifact_stats"]
    assert isinstance(stats, dict)
    assert int(stats.get("malformed_files", 0)) >= 1
    assert isinstance(report["warnings"], list)

    # All emitted findings have valid MAST codes
    findings = report["findings"]
    assert isinstance(findings, list) and len(findings) >= 3
    categories = set()
    for f in findings:
        assert f["mast_code"] in VALID_MAST_CODES, f"Invalid MAST code: {f!r}"
        categories.add(f["category"])

    expected_categories = {
        "INVALID_DONE",
        "HOOK_FALSE_POSITIVE",
        "STEP_BUDGET_BLOWUP",
        "MISSING_METADATA",
        "STALL_OR_REPEATED_ERROR",
    }
    missing_cats = expected_categories - categories
    assert not missing_cats, f"Missing detected categories: {missing_cats}; got {sorted(categories)}"

    # Markdown brief sanity
    assert out_md.exists()
    md = out_md.read_text(encoding="utf-8")
    assert len(md.strip()) > 100
    md_low = md.lower()
    assert "mast" in md_low
    assert "scar" in md_low
    assert any(tok in md_low for tok in ("artifact", "files", "mined"))
    assert any(tok in md_low for tok in ("backlog", "next-wave", "next wave", "epic", "plan"))

    # Scars JSONL contract
    assert out_scars.exists()
    raw_lines = [ln for ln in out_scars.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_lines) >= 1
    for line in raw_lines:
        assert len(line) < 800, f"Scar JSONL line exceeds 800 chars ({len(line)}): {line}"
        scar = json.loads(line)
        assert REQUIRED_SCAR_KEYS.issubset(scar.keys())
        assert scar["mast_code"] in VALID_MAST_CODES
        assert ISO_UTC_Z_RE.match(str(scar["valid_from"])), f"Invalid ISO UTC valid_from: {scar['valid_from']!r}"
        # Ensure parseable timestamp
        dt.datetime.fromisoformat(str(scar["valid_from"]).replace("Z", "+00:00"))
        assert scar["valid_to"] is None
        assert isinstance(scar["owned_globs"], list)
        assert isinstance(scar["remediation"], str)
        assert isinstance(scar["frequency"], int) and scar["frequency"] >= 1


# ---------------------------------------------------------------------------
# 3. Determinism & long-input scar line length cap (< 800 chars)
# ---------------------------------------------------------------------------


def test_scar_id_deterministic_and_long_input_bounded(tmp_path: Path) -> None:
    ops = _build_synthetic_ops_tree(tmp_path, long_error=True)
    scars_a = tmp_path / "a.jsonl"
    scars_b = tmp_path / "b.jsonl"

    proc_a = _run_cli("--ops-dir", str(ops), "--repo", "acme/demo", "--out-scars", str(scars_a), "--json")
    proc_b = _run_cli("--ops-dir", str(ops), "--repo", "acme/demo", "--out-scars", str(scars_b), "--json")
    assert proc_a.returncode == 0, proc_a.stderr
    assert proc_b.returncode == 0, proc_b.stderr

    lines_a = [ln for ln in scars_a.read_text(encoding="utf-8").splitlines() if ln.strip()]
    lines_b = [ln for ln in scars_b.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert lines_a, "Expected at least one scar line"
    assert len(lines_a) == len(lines_b)

    for ln in lines_a:
        assert len(ln) < 800, f"Long-input scar line exceeded 800 chars ({len(ln)})"
        obj = json.loads(ln)
        assert REQUIRED_SCAR_KEYS.issubset(obj.keys())

    ids_a = [json.loads(ln)["id"] for ln in lines_a]
    ids_b = [json.loads(ln)["id"] for ln in lines_b]
    assert ids_a == ids_b, f"Scar IDs must be deterministic: {ids_a} vs {ids_b}"


# ---------------------------------------------------------------------------
# 4. --min-frequency filtering
# ---------------------------------------------------------------------------


def test_min_frequency_filters_singleton_findings(tmp_path: Path) -> None:
    ops = tmp_path / "ops_freq"
    # Singleton finding (frequency = 1): one hook false positive
    _write_jsonl(
        ops / "wave1" / "hook_telemetry.jsonl",
        [
            {"event": "block", "hook": "gate", "false_positive": True, "reason": "single false positive"},
        ],
    )
    # Repeated finding (frequency = 3): three invalid DONE.json files
    for idx in range(3):
        _write_json(
            ops / "wave1" / f"l2_job_{idx}" / "DONE.json",
            {"slot": f"l2_job_{idx}", "status": "blocked", "gh_issue_updated": False},
        )

    p1 = _run_cli("--ops-dir", str(ops), "--repo", "acme/demo", "--min-frequency", "1", "--json")
    p2 = _run_cli("--ops-dir", str(ops), "--repo", "acme/demo", "--min-frequency", "2", "--json")
    assert p1.returncode == 0, p1.stderr
    assert p2.returncode == 0, p2.stderr

    r1 = json.loads(p1.stdout)
    r2 = json.loads(p2.stdout)

    assert len(r1["findings"]) >= len(r2["findings"])
    for f in r2["findings"]:
        assert int(f.get("frequency", 0)) >= 2, f"Expected frequency >= 2, got {f!r}"

    cats_1 = {f["category"] for f in r1["findings"]}
    cats_2 = {f["category"] for f in r2["findings"]}
    assert "HOOK_FALSE_POSITIVE" in cats_1
    assert "HOOK_FALSE_POSITIVE" not in cats_2
    assert "INVALID_DONE" in cats_2


# ---------------------------------------------------------------------------
# 5. Disjoint owned_globs guarantee & gh_board compatibility
# ---------------------------------------------------------------------------


def test_plan_zero_glob_overlap_and_gh_board_compat(tmp_path: Path) -> None:
    ops = _build_synthetic_ops_tree(tmp_path)
    out_plan = tmp_path / "plan.json"

    proc = _run_cli(
        "--ops-dir", str(ops),
        "--repo", "acme/demo",
        "--min-frequency", "1",
        "--out-plan", str(out_plan),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    plan = json.loads(out_plan.read_text(encoding="utf-8"))

    # Contract fields
    assert plan["repo"] == "acme/demo"
    epics = plan["epics"]
    assert isinstance(epics, list) and len(epics) >= 1

    epic_groups: list[tuple[str, list[str]]] = []
    sub_groups: list[tuple[str, list[str]]] = []
    for ep in epics:
        for req_key in ("key", "title", "priority", "owned_globs", "labels", "status", "sub_issues"):
            assert req_key in ep, f"Epic missing {req_key!r}: {ep!r}"
        epic_groups.append((str(ep["key"]), list(ep["owned_globs"])))
        for sub in ep["sub_issues"]:
            sub_groups.append((str(sub["key"]), list(sub.get("owned_globs") or [])))

    epic_overlaps = _find_independent_overlaps(epic_groups)
    assert epic_overlaps == [], f"Epic glob overlaps detected: {epic_overlaps}"

    sub_overlaps = _find_independent_overlaps(sub_groups)
    assert sub_overlaps == [], f"Sub-issue glob overlaps detected: {sub_overlaps}"

    # gh_board.py schema & dry-run compatibility
    assert gh_board.validate_wave_plan(plan) == []
    dry = gh_board.apply_wave_plan(plan, repo="acme/demo", dry_run=True)
    assert dry["dry_run"] is True
    assert dry["repo"] == "acme/demo"

    # Also confirm disjointness metadata in report
    assert isinstance(report["disjointness"], dict)


def test_exported_disjointness_helpers_if_present() -> None:
    mod = _load_rsi_module()
    find_fn = getattr(mod, "find_glob_overlaps", None)
    if callable(find_fn):
        # Overlapping pair should be caught
        try:
            overlaps = find_fn([("ep_a", ["scripts/**"]), ("ep_b", ["scripts/foo.py"])])
            assert overlaps, "Expected find_glob_overlaps to detect scripts/** vs scripts/foo.py"
        except TypeError:
            pass

    enforce_fn = getattr(mod, "enforce_disjoint_plan", None)
    if callable(enforce_fn):
        sample_plan = {
            "repo": "acme/demo",
            "epics": [
                {
                    "key": "ep_1",
                    "title": "Epic 1",
                    "priority": "P1",
                    "owned_globs": ["scripts/alpha.py", "scripts/shared.py"],
                    "labels": ["type:epic", "priority:P1"],
                    "status": "ready",
                    "sub_issues": [],
                },
                {
                    "key": "ep_2",
                    "title": "Epic 2",
                    "priority": "P2",
                    "owned_globs": ["scripts/shared.py", "scripts/beta.py"],
                    "labels": ["type:epic", "priority:P2"],
                    "status": "ready",
                    "sub_issues": [],
                },
            ],
        }
        result = enforce_fn(sample_plan)
        if isinstance(result, tuple):
            fixed_plan = result[0]
        elif isinstance(result, dict):
            fixed_plan = result
        else:
            fixed_plan = sample_plan
        epics = fixed_plan.get("epics") or []
        groups = [(str(ep.get("key")), list(ep.get("owned_globs") or [])) for ep in epics]
        assert _find_independent_overlaps(groups) == []


# ---------------------------------------------------------------------------
# 6. Pure stdlib & public hygiene sanity
# ---------------------------------------------------------------------------


def test_rsi_propose_is_pure_stdlib() -> None:
    src = RSI_PROPOSE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(RSI_PROPOSE_PATH))
    stdlib = getattr(sys, "stdlib_module_names", frozenset())
    assert stdlib, "Python 3.10+ stdlib_module_names expected"

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])

    # Allow only stdlib (and scripts sibling imports if any exist on disk)
    local_scripts = {p.stem for p in SCRIPTS_DIR.glob("*.py")}
    disallowed = sorted(m for m in imported if m not in stdlib and m not in local_scripts)
    assert not disallowed, f"Non-stdlib imports in scripts/rsi_propose.py: {disallowed}"


def test_this_test_file_has_no_personal_paths() -> None:
    import check_public_hygiene  # noqa: PLC0415

    text = Path(__file__).read_text(encoding="utf-8")
    for name, pattern, _msg in check_public_hygiene._PATH_PATTERNS:
        for match in pattern.finditer(text):
            user = match.group(1)
            assert check_public_hygiene._is_placeholder_user(user), (
                f"Personal path ({name}) found in {__file__}: {match.group(0)!r}"
            )
