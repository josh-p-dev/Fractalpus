"""Behavioral tests verifying fractalpus.commands.cost_cmd imports cleanly without scripts/."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_without_scripts(code: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    script = f"""
import importlib.abc
import sys

repo_root = {str(REPO_ROOT)!r}
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

class _BlockScripts(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "scripts" or fullname.startswith("scripts."):
            raise ModuleNotFoundError(f"Blocked {{fullname!r}} to simulate wheel site-packages")
        return None

sys.meta_path.insert(0, _BlockScripts())
{code}
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-B", "-W", "error::RuntimeWarning", "-c", script],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cost_cmd_imports_and_registers_without_scripts(tmp_path: Path) -> None:
    proc = _run_without_scripts(
        """
import argparse
import fractalpus.commands.cost_cmd as cost_cmd
import fractalpus.cost.roi as roi
import fractalpus.cost.swarm_roi_forensics as forensics
import fractalpus.cascade
import fractalpus.cost_arbitrage

assert roi.MODEL_SLUG_JEV_1_16_0
assert forensics.MODEL_SLUG_JEV_1_16_0
assert roi.MODEL_SLUG_JEV_1_16_0 == forensics.MODEL_SLUG_JEV_1_16_0

spec = cost_cmd.COMMAND_SPEC
assert spec.name == "cost"

parser = argparse.ArgumentParser()
sub = parser.add_subparsers(dest="command")
cost_cmd.register_parser(sub)
args = parser.parse_args(["cost", "--json"])
assert args.command == "cost"
assert args.json is True
print("OK")
""",
        cwd=tmp_path,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    assert "OK" in proc.stdout
    assert "RuntimeWarning" not in proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr
