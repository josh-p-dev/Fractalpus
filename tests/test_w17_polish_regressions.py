"""Offline, cross-platform regression tests for Epic D-2 UX & profiler polish fixes."""

from __future__ import annotations

import importlib.metadata
import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader
import fractalpus
import fractalpus_cli
import gh_board
from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
)
from fractalpus.smartscripts._primitives import (
    GuardedTrace,
    _run_ablation_with_ledger,
)


def _read_pyproject_version(path: Path) -> str:
    """Read [project].version from pyproject.toml using tomllib (Py3.11+) or fallback."""
    raw = path.read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]

        return str(tomllib.loads(raw)["project"]["version"])
    except Exception:
        in_project = False
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_project = stripped == "[project]"
                continue
            if in_project and stripped.startswith("version"):
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    raise AssertionError(f"Could not parse [project].version from {path}")


# ---------------------------------------------------------------------------
# 1. fractalpus.__version__ resolution (fractalpus/__init__.py)
# ---------------------------------------------------------------------------


def test_version_matches_pyproject() -> None:
    expected = _read_pyproject_version(REPO_ROOT / "pyproject.toml")
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.]+)?", expected)
    assert tuple(int(x) for x in expected.split(".")[:2]) >= (1, 8)
    assert fractalpus.__version__ == expected


def test_version_ignores_stale_metadata_and_poisoned_env(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = _read_pyproject_version(REPO_ROOT / "pyproject.toml")
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.4.0")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT / "__nonexistent_root__"))
    assert fractalpus._resolve_version() == expected


def test_version_falls_back_to_metadata_and_zero_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_init = tmp_path / "fractalpus" / "__init__.py"
    fake_init.parent.mkdir(parents=True)
    fake_init.write_text("", encoding="utf-8")
    monkeypatch.setattr(fractalpus, "__file__", str(fake_init))

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "9.9.9")
    assert fractalpus._resolve_version() == "9.9.9"

    def _raise_not_found(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _raise_not_found)
    assert fractalpus._resolve_version() == "0.0.0"


# ---------------------------------------------------------------------------
# 2. CognitiveTraceLedger BOM + invalid UTF-8 handling
# ---------------------------------------------------------------------------


def test_cognitive_trace_ledger_handles_bom_and_invalid_utf8(tmp_path: Path) -> None:
    ledger_path = tmp_path / "trace_ledger.jsonl"

    def _make_record(tag: str) -> bytes:
        rec = CognitiveTraceRecord(
            trace_signature_hash=f"sig-{tag}",
            tier="T2",
            perception_input_hash=f"inp-{tag}",
            perception_diff_bytes=12,
            read_set_keys=("value",),
            binding_classification=BindingClassification(
                constants=["factor"],
                inputs=["value"],
                transforms=["scale"],
                residual_llm_slots=0,
            ),
            guard_result="pass",
            tokens_in=5,
            tokens_out=0,
            wall_clock_ms=1.0,
            outcome_verified=True,
        )
        return (json.dumps(rec.to_dict()) + "\n").encode("utf-8")

    payload = b"\xef\xbb\xbf" + _make_record("before") + b"\xff\xfeinvalid\n" + _make_record("after")
    ledger_path.write_bytes(payload)

    ledger = CognitiveTraceLedger(ledger_path)
    result = ledger.read_records_with_diagnostics()

    assert [r.trace_signature_hash for r in result.records] == ["sig-before", "sig-after"]
    assert result.skipped_lines >= 1
    assert any("line 2" in err and "invalid UTF-8" in err for err in result.errors)


# ---------------------------------------------------------------------------
# 3. _run_ablation_with_ledger ID-bailout recording
# ---------------------------------------------------------------------------


def test_run_ablation_records_id_bailout_in_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_execute = GuardedTrace.execute
    triggered = {"done": False}

    def _execute_with_one_id_bailout(self: GuardedTrace, state: dict, fallback_t4=None, fallback_tokens: int = 0):
        case_id = str(state.get("case_id", ""))
        if not triggered["done"] and case_id == "id-0":
            triggered["done"] = True
            fallback_state = (
                fallback_t4(SimpleNamespace(snapshot_state=state))
                if callable(fallback_t4)
                else dict(state)
            )
            return SimpleNamespace(
                tier="T4",
                guard_result="bailout",
                final_state=fallback_state,
                bailout=SimpleNamespace(
                    guard_name="synthetic_id_guard",
                    step_name="check_and_scale",
                    expected="in-distribution",
                    observed="forced-bailout",
                ),
                tokens_used=fallback_tokens,
                wall_clock_ms=0.5,
            )
        return orig_execute(self, state, fallback_t4=fallback_t4, fallback_tokens=fallback_tokens)

    monkeypatch.setattr(GuardedTrace, "execute", _execute_with_one_id_bailout)

    ledger = CognitiveTraceLedger(tmp_path / "ablation_ledger.jsonl")
    _run_ablation_with_ledger(
        ledger,
        seed=42,
        id_count=3,
        ood_count=3,
        t4_tokens_per_call=100,
    )

    records = ledger.read_records()
    id_bailouts = [
        r
        for r in records
        if r.tier == "T4"
        and r.guard_result == "bailout"
        and r.bailout_reason == "synthetic_id_guard"
        and r.binding_classification.residual_llm_slots == 1
    ]
    assert len(id_bailouts) >= 1
    assert id_bailouts[0].bailout_reason


# ---------------------------------------------------------------------------
# 4. gh_board -R/--repo flag, remediation commands, and mega_epic_orphan
# ---------------------------------------------------------------------------


def test_gh_board_all_subcommands_accept_short_and_long_repo_flag() -> None:
    parser = gh_board._build_parser()
    subcommands = [
        ["bootstrap"],
        ["create", "--title", "Sample"],
        ["link", "--epic", "1", "--issue", "2"],
        ["transition", "--issue", "2", "--status", "in-progress"],
        ["comment", "--issue", "2", "--body", "ok"],
        ["close", "--issue", "2", "--comment", "done"],
        ["relate", "--from", "1", "--to", "2", "--kind", "blocks"],
        ["board"],
        ["audit"],
        ["apply-plan", "--file", "-"],
    ]
    for cmd in subcommands:
        for flag in ("-R", "--repo"):
            ns = parser.parse_args([*cmd, flag, "acme/demo"])
            assert ns.repo == "acme/demo", f"{cmd} with {flag} failed"


def test_gh_board_remediation_commands_parse_cleanly() -> None:
    parser = gh_board._build_parser()
    issues = [
        {
            "number": 10,
            "title": "Orphan Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}],
            "body": "",
        },
        {
            "number": 11,
            "title": "Orphan Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}],
            "body": "",
        },
        {
            "number": 12,
            "title": "Orphan Leaf",
            "state": "OPEN",
            "labels": [{"name": "level:L2"}],
            "body": "",
        },
    ]
    report = gh_board.analyze_board_drift(issues, repo="acme/demo")
    remediation_cmds: list[str] = []
    for key in ("findings", "anomalies", "issues", "items"):
        val = report.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    for fkey in ("remediation", "command", "fix"):
                        fval = entry.get(fkey)
                        if isinstance(fval, str) and fval.startswith("fractalpus board "):
                            remediation_cmds.append(fval)

    for cmd_str in remediation_cmds:
        normalized = (
            cmd_str.replace("<EPIC_NUM>", "1")
            .replace("<ISSUE_NUM>", "2")
            .replace("<MEGA_EPIC_NUM>", "3")
        )
        argv = shlex.split(normalized)[2:]
        ns = parser.parse_args(argv)
        assert ns.repo == "acme/demo"


def test_gh_board_mega_epic_orphan_respects_native_closed_subissues() -> None:
    mega_linked = {
        "number": 100,
        "title": "Linked Mega Epic",
        "state": "OPEN",
        "labels": [{"name": "type:mega-epic"}],
        "body": "",
    }
    mega_unlinked = {
        "number": 200,
        "title": "Unlinked Mega Epic",
        "state": "OPEN",
        "labels": [{"name": "type:mega-epic"}],
        "body": "",
    }

    def _mock_runner(args: list[str], stdin_text: str | None = None) -> str:
        payload = json.loads(stdin_text or "{}")
        query = str(payload.get("query") or "")
        repo_nodes: dict[str, dict] = {}
        if "i_100:" in query:
            repo_nodes["i_100"] = {
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"number": 401, "state": "CLOSED"}],
                }
            }
        if "i_200:" in query:
            repo_nodes["i_200"] = {
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }
            }
        return json.dumps({"data": {"repository": repo_nodes}})

    enriched = gh_board._enrich_native_parent_links(
        "acme/demo", [mega_linked, mega_unlinked], runner=_mock_runner
    )
    report = gh_board.analyze_board_drift(enriched, repo="acme/demo")
    orphan_nums = {
        f["issue_number"]
        for f in report.get("findings", [])
        if isinstance(f, dict) and f.get("kind") == "mega_epic_orphan"
    }
    assert 100 not in orphan_nums
    assert 200 in orphan_nums


# ---------------------------------------------------------------------------
# 5. scripts/config_loader.py chain_shell_commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["powershell", "pwsh", "ps", "ps51"])
def test_chain_shell_commands_powershell_aliases(shell: str) -> None:
    chained = config_loader.chain_shell_commands(["cmd1", "cmd2"], shell=shell)
    assert "&&" not in chained
    assert chained == "cmd1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; cmd2"


@pytest.mark.parametrize("shell", ["posix", "sh", "bash", "cmd", "auto"])
def test_chain_shell_commands_amp_shells(shell: str) -> None:
    chained = config_loader.chain_shell_commands(["cmd1", "cmd2"], shell=shell)
    assert chained == "cmd1 && cmd2"


def test_chain_shell_commands_empty_and_single() -> None:
    assert config_loader.chain_shell_commands([]) == ""
    assert config_loader.chain_shell_commands(["  "]) == ""
    assert config_loader.chain_shell_commands([" pytest -q "]) == "pytest -q"


# ---------------------------------------------------------------------------
# 6. scripts/fractalpus_cli.py cul status & fleet list
# ---------------------------------------------------------------------------


def test_cul_status_exit_codes_and_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = fractalpus_cli.build_parser()
    fake_bin = Path("/usr/bin/cul_cli")
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda repo_root: fake_bin)

    cases = [
        ({"ok": True, "available": True, "kill_switch_engaged": False}, 0),
        ({"ok": False, "available": True, "reason": "backend_down"}, 1),
        ({"ok": True, "available": True, "kill_switch_engaged": True}, 1),
    ]
    for payload, expected_rc in cases:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, _p=payload, **kw: SimpleNamespace(
                returncode=0, stdout=json.dumps(_p), stderr=""
            ),
        )
        ns = parser.parse_args(["cul", "status", "--json"])
        rc = ns.func(ns)
        captured = capsys.readouterr()
        assert rc == expected_rc
        assert json.loads(captured.out) == payload

    # Binary missing -> exit code 2.
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda repo_root: None)
    ns_missing = parser.parse_args(["cul", "status"])
    assert ns_missing.func(ns_missing) == 2

    # Help text documents exit codes 0, 1, and 2.
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["cul", "status", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "0" in help_text and "1" in help_text and "2" in help_text


def test_fleet_list_truncation_all_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    active_dir = tmp_path / "active-repo"
    active_dir.mkdir()
    entries = [{"name": "active-repo", "path": str(active_dir)}]
    for i in range(7):
        entries.append({"name": f"missing-{i}", "path": str(tmp_path / f"missing-{i}")})

    registry = tmp_path / "fleet.json"
    registry.write_text(json.dumps({"repos": entries}), encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_FLEET_REGISTRY", str(registry))

    parser = fractalpus_cli.build_parser()

    # Default human output: active first, missing truncated at 5, hints present.
    ns = parser.parse_args(["fleet", "list"])
    assert ns.func(ns) == 0
    out = capsys.readouterr().out
    assert out.index("active-repo") < out.index("Missing / Stale (7):")
    assert "missing-4" in out
    assert "missing-5" not in out
    assert "--all" in out
    assert "fractalpus fleet remove" in out

    # --all shows all 7 missing entries.
    ns_all = parser.parse_args(["fleet", "list", "--all"])
    assert ns_all.func(ns_all) == 0
    out_all = capsys.readouterr().out
    for i in range(7):
        assert f"missing-{i}" in out_all

    # --json keeps backwards-compatible keys and adds counts.
    ns_json = parser.parse_args(["fleet", "list", "--json"])
    assert ns_json.func(ns_json) == 0
    data = json.loads(capsys.readouterr().out)
    assert "registry_path" in data
    assert "repos" in data and len(data["repos"]) == 8
    assert data["active_count"] == 1
    assert data["missing_count"] == 7
