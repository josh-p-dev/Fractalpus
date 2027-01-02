"""SING-7B (#9716): Pure-Blood S0 --version stamp & native hook JSONL telemetry parity."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
BUILD_STAMP = NATIVE_ROOT / "cli" / "build_stamp.blood"
HEALTH_BLOOD = NATIVE_ROOT / "cli" / "health.blood"
ROUTER_BLOOD = NATIVE_ROOT / "cli" / "router.blood"
POLICY_POST = NATIVE_ROOT / "hooks" / "policy_post.blood"
DISPATCHERS = NATIVE_ROOT / "hooks" / "dispatchers.blood"


def test_build_stamp_matches_generator_dry_run() -> None:
    assert BUILD_STAMP.is_file(), "fractalpus-native/cli/build_stamp.blood must exist"
    proc = subprocess.run(
        [sys.executable, "scripts/build_native.py", "--stamp-only", "--dry-run"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    expected = proc.stdout.strip().replace("\r\n", "\n")
    actual = BUILD_STAMP.read_text(encoding="utf-8").strip().replace("\r\n", "\n")
    # git_sha() reflects the commit at stamp-generation time; compare normalized format.
    sha_pat = r'(pub fn git_sha\(\) -> str \{ ")[0-9a-f]+(" \})'
    assert re.sub(sha_pat, r"\1<SHA>\2", actual) == re.sub(sha_pat, r"\1<SHA>\2", expected)


def test_version_receipt_and_human_format_contract() -> None:
    health_src = HEALTH_BLOOD.read_text(encoding="utf-8")
    router_src = ROUTER_BLOOD.read_text(encoding="utf-8")
    assert "pub git_sha: str" in health_src
    assert "pub verb_digest: str" in health_src
    assert "git_sha: git_sha()" in health_src
    assert "verb_digest: verb_digest()" in health_src
    assert "fractalpus-native 0.1.0+$sha (blood 0.0.23, verbs=$digest, crates=$n)" in health_src
    assert "version_human()" in router_src


def test_native_version_binary_output_when_present() -> None:
    candidates = [
        NATIVE_ROOT / "target" / "release" / "fractalpus-native.exe",
        NATIVE_ROOT / "target" / "release" / "fractalpus-native",
    ]
    binary = next((p for p in candidates if p.is_file()), None)
    if binary is None:
        return
    stamp_text = BUILD_STAMP.read_text(encoding="utf-8")
    sha_m = re.search(r'git_sha\(\)\s*->\s*str\s*\{\s*"([^"]+)"', stamp_text)
    dig_m = re.search(r'verb_digest\(\)\s*->\s*str\s*\{\s*"([^"]+)"', stamp_text)
    assert sha_m and dig_m
    sha, digest = sha_m.group(1), dig_m.group(1)

    human = subprocess.run([str(binary), "--version"], capture_output=True, text=True, check=True)
    assert f"0.1.0+{sha}" in human.stdout
    assert f"verbs={digest}" in human.stdout

    as_json = subprocess.run([str(binary), "--version", "--json"], capture_output=True, text=True, check=True)
    payload = json.loads(as_json.stdout)
    assert payload["ok"] is True
    assert payload["git_sha"] == sha
    assert payload["verb_digest"] == digest
    assert isinstance(payload["crates"], int)


def test_hooks_telemetry_parity_source_contract() -> None:
    policy_src = POLICY_POST.read_text(encoding="utf-8")
    disp_src = DISPATCHERS.read_text(encoding="utf-8")
    assert "pub fn build_hook_telemetry_jsonl(" in policy_src
    assert 'push_json_str_field(mut out, false, "source", "native_hook")' in policy_src
    assert 'emit_hook_telemetry(event.cwd, "stop"' in disp_src
    assert 'emit_hook_telemetry(event.cwd, "post_tool_use"' in disp_src
    assert "telemetry.jsonl" in disp_src
