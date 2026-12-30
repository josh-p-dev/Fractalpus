"""Tests for anti-CLI-shelfware wiring gate in scripts/check_organ_wiring.py (#5146)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run_gate(repo: Path, *extra: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(GATE_SCRIPT),
            "--repo-root",
            str(repo),
            "--json",
            "--no-ledger",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}"
    return proc.returncode, json.loads(proc.stdout)


def _init_minimal_repo(repo: Path) -> None:
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "autopilot" / "__init__.py", "")
    _write(repo / "fractalpus" / "vitals" / "__init__.py", "")
    _write(repo / "fractalpus" / "commands" / "__init__.py", "")
    _write(
        repo / "fractalpus" / "cli.py",
        "from fractalpus.commands import fake_cmd\n"
        "def main() -> int:\n"
        "    return fake_cmd.run()\n",
    )


@pytest.mark.parametrize(
    "organ_rel,organ_mod",
    [
        ("fractalpus/autopilot/fake_organ.py", "fractalpus.autopilot.fake_organ"),
        ("fractalpus/vitals/fake_organ.py", "fractalpus.vitals.fake_organ"),
    ],
)
def test_cli_only_autonomic_module_fails_diff_gate(
    tmp_path: Path, organ_rel: str, organ_mod: str
) -> None:
    repo = tmp_path / "repo"
    _init_minimal_repo(repo)
    _write(repo / organ_rel, "def compute(x: int) -> int:\n    return x + 1\n")
    _write(
        repo / "fractalpus" / "commands" / "fake_cmd.py",
        f"from {organ_mod} import compute\n"
        "def run() -> int:\n"
        "    return compute(1)\n",
    )
    _write(
        repo / "tests" / "test_fake_organ.py",
        f"from {organ_mod} import compute\n"
        "def test_compute() -> None:\n"
        "    assert compute(1) == 2\n",
    )

    rc, report = _run_gate(repo, "--changed-files", organ_rel, "--today", "2026-06-01")
    assert rc == 1
    assert report["passed"] is False
    matching = [
        f
        for f in report["findings"]
        if f["rule"] == "cli_only_autonomic_shelfware" and f["file"] == organ_rel
    ]
    assert matching, f"expected cli_only_autonomic_shelfware finding, got {report['findings']}"
    assert "daemon_supervisor.py" in matching[0]["message"]


@pytest.mark.parametrize(
    "seam_rel",
    [
        "fractalpus/autopilot/daemon_supervisor.py",
        "hooks/post_tool_use_dispatcher.py",
    ],
)
def test_live_runtime_seam_caller_passes_diff_gate(tmp_path: Path, seam_rel: str) -> None:
    repo = tmp_path / "repo"
    _init_minimal_repo(repo)
    organ_rel = "fractalpus/autopilot/fake_organ.py"
    _write(repo / organ_rel, "def compute(x: int) -> int:\n    return x + 1\n")
    _write(
        repo / "fractalpus" / "commands" / "fake_cmd.py",
        "from fractalpus.autopilot.fake_organ import compute\n"
        "def run() -> int:\n"
        "    return compute(1)\n",
    )
    _write(
        repo / seam_rel,
        "from fractalpus.autopilot.fake_organ import compute\n"
        "def tick() -> int:\n"
        "    return compute(41)\n",
    )
    if seam_rel.startswith("hooks/"):
        _write(
            repo / "hooks.json",
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            {"type": "command", "command": f"python ./{seam_rel}"}
                        ]
                    }
                }
            ),
        )

    rc, report = _run_gate(repo, "--changed-files", organ_rel, "--today", "2026-06-01")
    assert rc == 0, report["findings"]
    assert report["passed"] is True
    assert report["findings"] == []


def test_cli_only_intentional_annotation_valid_expired_and_malformed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_minimal_repo(repo)
    organ_rel = "fractalpus/autopilot/fake_organ.py"
    _write(
        repo / "fractalpus" / "commands" / "fake_cmd.py",
        "from fractalpus.autopilot.fake_organ import compute\n"
        "def run() -> int:\n"
        "    return compute(1)\n",
    )

    # Valid annotation passes.
    _write(
        repo / organ_rel,
        "# cli-only-intentional: reason=operator audit tool expiry=2027-06-01\n"
        "def compute(x: int) -> int:\n"
        "    return x + 1\n",
    )
    rc_ok, rep_ok = _run_gate(repo, "--changed-files", organ_rel, "--today", "2026-06-01")
    assert rc_ok == 0, rep_ok["findings"]
    assert rep_ok["passed"] is True

    # Expired annotation fails cleanly.
    _write(
        repo / organ_rel,
        "# cli-only-intentional: reason=operator audit tool expiry=2020-01-01\n"
        "def compute(x: int) -> int:\n"
        "    return x + 1\n",
    )
    rc_exp, rep_exp = _run_gate(repo, "--changed-files", organ_rel, "--today", "2026-06-01")
    assert rc_exp == 1
    assert any(
        f["rule"] == "cli_only_autonomic_shelfware"
        and "Expired" in f["message"]
        for f in rep_exp["findings"]
    )

    # Malformed annotation fails cleanly.
    _write(
        repo / organ_rel,
        "# cli-only-intentional: missing fields\n"
        "def compute(x: int) -> int:\n"
        "    return x + 1\n",
    )
    rc_bad, rep_bad = _run_gate(repo, "--changed-files", organ_rel, "--today", "2026-06-01")
    assert rc_bad == 1
    assert any(
        f["rule"] == "cli_only_autonomic_shelfware"
        and "Malformed" in f["message"]
        for f in rep_bad["findings"]
    )


def test_audit_cli_shelfware_json_report_structure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_minimal_repo(repo)
    _write(
        repo / "fractalpus" / "autopilot" / "fake_organ.py",
        "def compute(x: int) -> int:\n    return x + 1\n",
    )
    _write(
        repo / "fractalpus" / "commands" / "fake_cmd.py",
        "from fractalpus.autopilot.fake_organ import compute\n"
        "def run() -> int:\n"
        "    return compute(1)\n",
    )

    rc, report = _run_gate(repo, "--audit-cli-shelfware")
    assert rc == 0
    assert "shelfware_modules" in report
    assert "count" in report
    assert report["count"] == len(report["shelfware_modules"])
    assert report["count"] >= 1
    item = next(
        m for m in report["shelfware_modules"] if m["file"] == "fractalpus/autopilot/fake_organ.py"
    )
    assert item["organ_id"] == "fractalpus.autopilot.fake_organ"
    assert isinstance(item["reachable_from"], list)
    assert isinstance(item["suggested_seams"], list)
    assert "fractalpus/autopilot/daemon_supervisor.py" in item["suggested_seams"]


def test_repo_wide_default_check_exits_zero() -> None:
    rc, report = _run_gate(REPO_ROOT)
    assert rc == 0
    assert report["mode"] == "full_audit"
