from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scar_harvester.py"

SAMPLE_LOG = """\
============================= test session starts =============================
collected 4 items

tests/test_alpha.py::test_one FAILED
tests/test_beta.py::test_two FAILED
tests/test_alpha.py::test_one FAILED

================================== FAILURES ===================================
__________________________________ test_one ___________________________________

    def test_one():
>       assert 1 == 2
E       AssertionError: assert 1 == 2
E       +  where 1 = compute()

tests/test_alpha.py:10: AssertionError
__________________________________ test_two ___________________________________

    def test_two():
>       raise ValueError("bad input")
E       ValueError: bad input

tests/test_beta.py:20: ValueError
=========================== short test summary info ===========================
FAILED tests/test_alpha.py::test_one - AssertionError: assert 1 == 2
FAILED tests/test_beta.py::test_two
FAILED tests/test_alpha.py::test_one - AssertionError: assert 1 == 2
========================= 2 failed, 2 passed in 0.12s =========================
"""


def _run(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from scripts.scar_harvester import repro_draft_main; raise SystemExit(repro_draft_main(sys.argv[1:]))",
            *args,
        ],
        cwd=str(SCRIPT.parent.parent),
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def test_file_input_json_schema_dedup_and_hints(tmp_path: Path) -> None:
    log_path = tmp_path / "pytest.log"
    log_path.write_text(SAMPLE_LOG, encoding="utf-8")

    proc = _run("--input", str(log_path), "--format", "json")
    assert proc.returncode == 0, proc.stderr

    data = json.loads(proc.stdout)
    assert isinstance(data["title"], str) and data["title"]
    assert data["failure_count"] == 2
    assert data["nodeids"] == [
        "tests/test_alpha.py::test_one",
        "tests/test_beta.py::test_two",
    ]
    assert isinstance(data["failures"], list) and len(data["failures"]) == 2
    assert "pytest" in data["repro_command"]
    assert "tests/test_alpha.py::test_one" in data["repro_command"]
    assert "tests/test_beta.py::test_two" in data["repro_command"]
    assert "-q" in data["repro_command"]

    by_node = {item["nodeid"]: item for item in data["failures"]}
    alpha = by_node["tests/test_alpha.py::test_one"]
    beta = by_node["tests/test_beta.py::test_two"]

    assert "AssertionError: assert 1 == 2" in (alpha.get("summary") or "")
    assert beta.get("summary") in ("", None)

    alpha_blob = json.dumps(alpha)
    beta_blob = json.dumps(beta)
    assert "AssertionError: assert 1 == 2" in alpha_blob
    assert "ValueError: bad input" in beta_blob


def test_stdin_omitted_and_dash_default_md() -> None:
    for args in ((), ("--input", "-"), ("--format", "md")):
        proc = _run(*args, stdin_text=SAMPLE_LOG)
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout
        assert "#" in out
        assert "tests/test_alpha.py::test_one" in out
        assert "tests/test_beta.py::test_two" in out
        assert "AssertionError: assert 1 == 2" in out
        assert "ValueError: bad input" in out
        assert "pytest" in out and "-q" in out


def test_empty_log_exits_zero_md_and_json() -> None:
    md = _run("--format", "md", stdin_text="")
    assert md.returncode == 0, md.stderr
    assert md.stdout.strip()

    js = _run("--format", "json", stdin_text="")
    assert js.returncode == 0, js.stderr
    data = json.loads(js.stdout)
    assert data["failure_count"] == 0
    assert data["nodeids"] == []
    assert data["failures"] == []


def test_no_failed_lines_exits_zero_md_and_json() -> None:
    clean_log = """\
============================= test session starts =============================
collected 3 items
tests/test_ok.py ...                                                     [100%]
============================== 3 passed in 0.05s ==============================
"""
    md = _run(stdin_text=clean_log)
    assert md.returncode == 0, md.stderr
    assert md.stdout.strip()

    js = _run("--format", "json", stdin_text=clean_log)
    assert js.returncode == 0, js.stderr
    data = json.loads(js.stdout)
    assert data["failure_count"] == 0
    assert data["nodeids"] == []
    assert data["failures"] == []
