"""Behavioral & parity tests for FI-3 #8950 strangler-fig extraction.

Covers ``fractalpus.strangler_cells.dogfood_and_interceptor_helpers`` in
isolation and verifies delegation parity with ``self_host_dogfood`` and
``smartscripts.adhoc_interceptor``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fractalpus import self_host_dogfood as shd
from fractalpus.smartscripts import adhoc_interceptor as ai
from fractalpus.strangler_cells import dogfood_and_interceptor_helpers as dih


def test_helper_cell_imports_without_circular_monolith_imports() -> None:
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.dogfood_and_interceptor_helpers as h; "
        "assert 'fractalpus.self_host_dogfood' not in sys.modules; "
        "assert 'fractalpus.smartscripts.adhoc_interceptor' not in sys.modules; "
        "assert callable(h.query_graveyard_for_brief); "
        "assert callable(h.extract_command_facts)"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_dogfood_glob_and_graveyard_query_parity(tmp_path: Path) -> None:
    assert dih.normalize_glob_pattern(r" fractalpus\tests\*.py ") == "fractalpus/tests/*.py"
    assert dih.glob_matches(r"docs\guide.md", "docs/**") is True
    assert dih.glob_matches("scripts/check.py", "fractalpus/**") is False
    assert dih.glob_matches("", "docs/**") is False

    custom_scars = [
        {
            "id": "custom-high",
            "title": "Custom high scar",
            "mitigation": "Check return code",
            "globs": ["src/app/**"],
            "tags": ["ci", "windows"],
            "severity": "high",
        },
        {
            "id": "custom-low",
            "title": "Custom low scar",
            "mitigation": "",
            "globs": ["other/**"],
            "tags": ["ci"],
            "severity": "low",
        },
    ]
    dih.atomic_write_json(tmp_path / dih.GRAVEYARD_INDEX_FILENAME, {"scars": custom_scars})

    from_cell = dih.query_graveyard_for_brief(["src/app/main.py"], tags=["windows"], ops_dir=tmp_path)
    from_monolith = shd.query_graveyard_for_brief(["src/app/main.py"], tags=["windows"], ops_dir=tmp_path)
    assert from_cell == from_monolith
    assert [item["id"] for item in from_cell] == ["custom-high"]
    assert from_cell[0]["match_score"] == 5

    assert dih.query_graveyard_for_brief(["src/app/main.py"], ops_dir=tmp_path, limit=0) == []

    md_cell = dih.format_brief_scar_advisories(from_cell)
    md_monolith = shd.format_brief_scar_advisories(from_monolith)
    assert md_cell == md_monolith
    assert "`custom-high`" in md_cell
    assert "Mitigation:" in md_cell
    assert dih.format_brief_scar_advisories([]) == ""


def test_dogfood_atomic_io_csv_and_timestamp_helpers(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "payload.json"
    dih.atomic_write_json(target, {"b": 2, "a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1, "b": 2}
    assert shd._atomic_write_text is dih.atomic_write_text
    assert shd._atomic_write_json is dih.atomic_write_json
    assert shd._split_csv(" a, , b,c ") == dih.split_csv(" a, , b,c ") == ["a", "b", "c"]
    assert shd._split_csv(None) == []

    ts = dih.future_utc_iso(days=7)
    assert ts.endswith("Z")
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", ts)


def test_interceptor_redaction_and_scalar_helpers() -> None:
    fake_sk = "sk-" + "a1b2c3d4e5f6"
    fake_ghp = "ghp_" + "0123456789abcdef1234"
    redacted = dih.redact_text(f"token={fake_sk} other={fake_ghp}")
    assert fake_sk not in redacted
    assert fake_ghp not in redacted
    assert "REDACTED" in redacted
    assert ai._redact_text("plain command") == "plain command"

    nested = {"api_key": "secret-value", "items": ["Bearer abcdef123456", {"ok": True}]}
    out = dih.redact_obj(nested)
    assert out["api_key"] == "REDACTED"
    assert "abcdef123456" not in out["items"][0]
    assert out["items"][1] == {"ok": True}
    assert ai._redact_obj is dih.redact_obj

    assert dih.parse_version_num("v3") == 3
    assert dih.parse_version_num(2) == 2
    assert dih.parse_version_num(True) is None
    assert dih.parse_version_num("0") is None

    assert dih.is_truthy("yes") is True
    assert dih.is_truthy("no") is False
    assert dih.is_truthy(0) is False
    assert dih.is_truthy(1) is True

    assert dih.is_num(1.5) is True
    assert dih.is_num(False) is False
    assert dih.format_input_arg("path", "dir/file name.py") == '--input path="dir/file name.py"'
    assert dih.format_input_arg("pr", "42") == "--input pr=42"
    assert dih.sha256_text("hello") == hashlib.sha256(b"hello").hexdigest()


def test_interceptor_lexical_parsing_and_delegation_parity() -> None:
    cmd = 'git commit -m "rm -rf / && python -c pass" && rg TODO src'
    stripped_cell = dih.strip_quoted_message_args(cmd)
    stripped_mono = ai.strip_quoted_message_args(cmd)
    assert stripped_cell == stripped_mono
    assert "rm -rf" not in stripped_cell

    facts_cell = dih.extract_command_facts("git log -n 5 | rg fix")
    facts_mono = ai.extract_command_facts("git log -n 5 | rg fix")
    assert facts_cell == facts_mono
    assert facts_cell.has_pipe is True
    assert facts_cell.is_readonly_search is True
    assert dih.is_fast_allowed("git log -n 5 | rg fix", facts_cell) is True

    assert dih.counts_python_lines("python -c \"print(len(open('a.py').read().splitlines()))\"") is True
    assert dih.counts_python_lines("python -c \"print('hello')\"") is False
    assert dih.has_open_write_mode("open('x.txt', 'w')") is True
    assert dih.has_open_write_mode("open('x.txt', 'r')") is False

    reason = dih.extract_raw_adhoc_reason('echo hi --raw-adhoc-reason="one-off probe"', None)
    assert reason == "one-off probe"
    assert dih.check_explicit_bypass("echo hi # allow-adhoc", {}, None) == "command_bypass_flag"
    assert dih.check_explicit_bypass("echo hi", {"FRACTALPUS_ALLOW_ADHOC": "1"}, None) == "env_FRACTALPUS_ALLOW_ADHOC"
    assert dih.check_explicit_bypass("echo hi", {}, {"emergency_debug": True}) == "payload_emergency_debug"
    assert dih.check_explicit_bypass("echo hi", {}, None) is None

    pipelines = dih.iter_segment_pipelines(facts_cell.segments)
    assert len(pipelines) == 1 and len(pipelines[0]) == 2
    assert dih.is_benign_diag_source_segment(facts_cell.segments[0]) is True


def test_interceptor_compound_split_and_replay_inputs() -> None:
    segs, err = dih.split_compound_command_segments('git status && pytest -q', posix_mode=True)
    assert err is None
    assert segs == ["git status", "pytest -q"]

    segs_bad, err_bad = dih.split_compound_command_segments("echo hi | cat", posix_mode=True)
    assert segs_bad is None
    assert err_bad == "unsupported_shell_operator:|"

    segs_sub, err_sub = dih.split_compound_command_segments("echo $(whoami)", posix_mode=True)
    assert segs_sub is None
    assert err_sub == "unsupported_shell_operator:$()"

    dag = SimpleNamespace(
        input_schema=[
            SimpleNamespace(name="step0_arg0", default=None, required=True, param_type="str"),
            SimpleNamespace(name="step0_argv", default=None, required=False, param_type="list"),
            SimpleNamespace(name="step0_flag", default=None, required=False, param_type="str"),
            SimpleNamespace(name="count", default=None, required=True, param_type="int"),
        ]
    )
    traj = SimpleNamespace(
        inputs={},
        steps=[
            SimpleNamespace(
                cli_anchor=SimpleNamespace(argv=["status", "--json"]),
                params={"flag": "fast"},
            )
        ],
    )
    replay = dih.build_replay_inputs(dag, traj)
    assert replay == {
        "step0_arg0": "status",
        "step0_argv": ["status", "--json"],
        "step0_flag": "fast",
        "count": 0,
    }
    assert ai._build_replay_inputs is dih.build_replay_inputs
