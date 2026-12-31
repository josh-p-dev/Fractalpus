"""Contract tests ensuring hook stdout/stderr writers are UTF-8/ASCII safe under cp1252."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "hooks"
_NON_ASCII_SAMPLE = "em-dash \u2014 arrow \u2192 emoji \U0001f680 CJK \u4e2d\u6587"


def _cp1252_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    return env


@pytest.mark.parametrize(
    "hook_name",
    [
        "session_start.py",
        "pre_invocation_dispatcher.py",
        "pre_tool_use_dispatcher.py",
        "session_end_octopus_hook.py",
        "dogfood_telemetry_hook.py",
        "pcp_recovery_hook.py",
    ],
)
def test_hook_cli_survives_cp1252_non_ascii_payload(hook_name: str, tmp_path: Path) -> None:
    script = _HOOKS_DIR / hook_name
    assert script.is_file()
    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(tmp_path),
        "conversation_id": "conv-cp1252-test",
        "tool_name": "read_file",
        "tool_input": {"Path": str(tmp_path / "note.md"), "note": _NON_ASCII_SAMPLE},
        "lastUserInput": _NON_ASCII_SAMPLE,
    }
    args = [sys.executable, "-B", str(script)]
    if hook_name == "dogfood_telemetry_hook.py":
        args.extend(["--event", "pre"])
    proc = subprocess.run(
        args,
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=_cp1252_env(),
        timeout=20,
        check=False,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"{hook_name} exited {proc.returncode}: {stderr_text}"
    assert "UnicodeEncodeError" not in stderr_text

    stdout_bytes = proc.stdout
    # Must be valid ASCII (ensure_ascii=True) and valid JSON.
    stdout_ascii = stdout_bytes.decode("ascii")
    parsed = json.loads(stdout_ascii)
    assert isinstance(parsed, dict)


def test_direct_emit_and_stderr_helpers_cp1252() -> None:
    code = f"""
import importlib.util, json, sys
from pathlib import Path

sample = {_NON_ASCII_SAMPLE!r}
hooks_dir = Path({str(_HOOKS_DIR)!r})

def load(name):
    spec = importlib.util.spec_from_file_location(name, hooks_dir / f"{{name}}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

ptd = load("pre_tool_use_dispatcher")
ptd._log_stderr("test", sample)
ptd._emit_utf8_json({{"msg": sample}})

pid = load("pre_invocation_dispatcher")
pid._log_stderr("test", sample)

octo = load("session_end_octopus_hook")
octo._emit_response({{"msg": sample}})

dt = load("dogfood_telemetry_hook")
out = dt._format_advisory_output(
    [{{"scar_id": "s1", "trigger": sample, "advisory": sample}}],
    antibody_mode=True,
)
parsed = json.loads(out)
assert parsed["additionalContext"]
out.encode("ascii")

pcp = load("pcp_recovery_hook")
pcp._warn_degraded("test", ValueError(sample))
pcp._emit_response({{"msg": sample}})
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        env=_cp1252_env(),
        timeout=20,
        check=False,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stderr_text
    assert "UnicodeEncodeError" not in stderr_text
    lines = [ln for ln in proc.stdout.decode("ascii").splitlines() if ln.strip()]
    assert len(lines) >= 2
    for line in lines:
        # Handle concatenated JSON objects from pcp._emit_response without trailing newline
        assert line.startswith("{")
