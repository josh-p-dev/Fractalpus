"""Tests for MM-2 (#9970) Zero-Silent-Zero Exorcism Gate."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from fractalpus.bus import fast_spawn, session_pool
from fractalpus.docs_sync import s0_fact_extractors
from fractalpus.vitals import (
    checks_core,
    checks_hygiene,
    friction_radar,
    zero_silent_zero_gate,
)
from fractalpus.vitals.zero_silent_zero_gate import main, run_gate, scan_source

REPO_ROOT = Path(__file__).resolve().parent.parent

_CURED_MODULES = (
    zero_silent_zero_gate,
    s0_fact_extractors,
    checks_core,
    checks_hygiene,
    friction_radar,
    fast_spawn,
    session_pool,
)


def _discover_cured_module_paths() -> tuple[str, ...]:
    return tuple(
        Path(inspect.getfile(mod)).resolve().relative_to(REPO_ROOT).as_posix()
        for mod in _CURED_MODULES
    )


def test_owned_modules_pass_zero_silent_zero_gate() -> None:
    targets = _discover_cured_module_paths()
    report = run_gate(repo_root=REPO_ROOT, files=targets)
    assert report["ok"] is True, json.dumps(report, indent=2)
    assert report["status"] == "pass"
    assert report["violation_count"] == 0
    assert report["parse_error_count"] == 0
    assert report["scanned_files"] == len(targets)


def test_checks_hygiene_zero_silent_zero_gate_wiring(tmp_path: Path) -> None:
    bad_file = tmp_path / "silent_mod.py"
    bad_file.write_text(
        "def bad():\n    try:\n        return 1\n    except Exception:\n        return 0\n",
        encoding="utf-8",
    )
    failing = checks_hygiene.check_zero_silent_zero_gate(tmp_path, files=[str(bad_file)])
    assert failing["ok"] is False
    assert failing["status"] == "advisory"
    assert len(failing["violations"]) == 1
    assert failing["alarms"][0]["code"] == "SILENT_RETURN_ZERO_OR_EMPTY"

    clean_file = tmp_path / "clean_mod.py"
    clean_file.write_text(
        "def good():\n    try:\n        return {'status': 'ok'}\n"
        "    except Exception as exc:\n        return {'status': 'degraded', 'degraded_reason': f'DEGRADED:{exc}'}\n",
        encoding="utf-8",
    )
    passing = checks_hygiene.check_zero_silent_zero_gate(tmp_path, files=[str(clean_file)])
    assert passing["ok"] is True
    assert passing["status"] == "ok"
    assert passing["alarms"] == []


@pytest.mark.parametrize(
    ("source", "expected_code"),
    [
        (
            "def f():\n    try:\n        return 1\n    except Exception:\n        return 0\n",
            "SILENT_RETURN_ZERO_OR_EMPTY",
        ),
        (
            "def f():\n    try:\n        return 1\n    except Exception:\n        pass\n",
            "SILENT_PASS",
        ),
        (
            "def f():\n    try:\n        return 1\n    except Exception:\n        ...\n",
            "SILENT_PASS",
        ),
        (
            "def f():\n    try:\n        return 1\n    except BaseException:\n        return None\n",
            "SILENT_RETURN_ZERO_OR_EMPTY",
        ),
        (
            "def f():\n    try:\n        return 1\n    except:\n        return []\n",
            "SILENT_RETURN_ZERO_OR_EMPTY",
        ),
        (
            "def f():\n    try:\n        return 1\n    except Exception:\n        return False\n",
            "SILENT_RETURN_ZERO_OR_EMPTY",
        ),
        (
            "def f():\n    try:\n        return 1\n    except Exception:\n        return ''\n",
            "SILENT_RETURN_ZERO_OR_EMPTY",
        ),
    ],
)
def test_broad_silent_zero_handlers_fail_closed(source: str, expected_code: str) -> None:
    violations = scan_source(source, file_label="synthetic.py")
    assert len(violations) == 1
    assert violations[0].violation_code == expected_code


def test_logging_only_theater_still_fails_closed() -> None:
    src_return_dict = (
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        "def f():\n"
        "    try:\n"
        "        return {'a': 1}\n"
        "    except Exception as exc:\n"
        "        logger.debug('%s', exc)\n"
        "        return {}\n"
    )
    violations = scan_source(src_return_dict, file_label="theater.py")
    assert len(violations) == 1
    assert violations[0].violation_code == "LOGGING_ONLY_THEATER"
    assert violations[0].has_logging is True

    src_pass = (
        "import logging\n"
        "def f():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception as exc:\n"
        "        logging.warning('failed: %s', exc)\n"
        "        pass\n"
    )
    violations_pass = scan_source(src_pass, file_label="theater_pass.py")
    assert len(violations_pass) == 1
    assert violations_pass[0].violation_code == "LOGGING_ONLY_THEATER"
    assert violations_pass[0].has_logging is True


def test_structured_degraded_receipt_passes_default_and_fails_strict() -> None:
    src = (
        "def f():\n"
        "    try:\n"
        "        return {'status': 'ok'}\n"
        "    except Exception as exc:\n"
        "        return {'status': 'degraded', 'degraded_reason': str(exc)}\n"
    )
    assert scan_source(src, file_label="degraded.py", strict=False) == []
    strict_violations = scan_source(src, file_label="degraded.py", strict=True)
    assert len(strict_violations) == 1
    assert strict_violations[0].violation_code == "STRICT_BROAD_EXCEPT"


def test_reraise_and_narrow_exception_pass() -> None:
    src_reraise = (
        "def f():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        raise\n"
    )
    assert scan_source(src_reraise, strict=True) == []

    src_narrow = (
        "def f():\n"
        "    try:\n"
        "        return 1\n"
        "    except (ImportError, OSError):\n"
        "        return None\n"
    )
    assert scan_source(src_narrow, strict=True) == []


def test_cli_exit_code_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_file = tmp_path / "bad_mod.py"
    bad_file.write_text(
        "def bad():\n    try:\n        return 1\n    except Exception:\n        return 0\n",
        encoding="utf-8",
    )
    rc_bad = main(["--repo-root", str(tmp_path), "--files", str(bad_file)])
    assert rc_bad == 1
    payload_bad = json.loads(capsys.readouterr().out)
    assert payload_bad["ok"] is False
    assert payload_bad["violation_count"] == 1
    assert payload_bad["violations"][0]["violation_code"] == "SILENT_RETURN_ZERO_OR_EMPTY"

    good_file = tmp_path / "good_mod.py"
    good_file.write_text(
        "def good():\n"
        "    try:\n"
        "        return {'status': 'ok'}\n"
        "    except Exception as exc:\n"
        "        return {'status': 'degraded', 'degraded_reason': f'DEGRADED:{exc}'}\n",
        encoding="utf-8",
    )
    rc_good = main(["--repo-root", str(tmp_path), "--files", str(good_file)])
    assert rc_good == 0
    payload_good = json.loads(capsys.readouterr().out)
    assert payload_good["ok"] is True
    assert payload_good["violation_count"] == 0


def test_checks_core_compiled_guards_runs_unmocked(tmp_path: Path) -> None:
    result = checks_core._check_compiled_code_guards(tmp_path)
    assert isinstance(result, dict)
    assert result.get("status") in {"healthy", "pending", "degraded", "ok"}
    if result.get("status") == "degraded":
        assert str(result.get("degraded_reason", "")).startswith("DEGRADED:")
