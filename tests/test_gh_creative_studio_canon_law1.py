"""Canon Law 1 anti-hollowing contract tests for creative-studio SmartScript v2 packs.

Verifies that ``fractalpus/smartscripts/creative_packs/`` and its discovered
pack manifests uphold Canon Law 1 (hybrid read-only perception + 100% OS
hardware input writes), contain zero invented concurrency caps, and reject
invalid entrypoints.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from fractalpus.smartscripts.creative_packs import (
    CREATIVE_PACK_DOMAINS,
    discover_creative_packs,
    resolve_entrypoint,
)
from fractalpus.smartscripts.creative_packs.hands import run_live_app_qa

CREATIVE_PACKS_DIR = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "smartscripts"
    / "creative_packs"
)

CANON_LAW_1_HOLLOWING_PATTERNS: dict[str, re.Pattern[str]] = {
    "blender_background_or_bpy": re.compile(
        r"blender\s+--background|--background\s+--python|\bimport\s+bpy\b|\bfrom\s+bpy\b",
        re.IGNORECASE,
    ),
    "fluidsynth_cli": re.compile(r"\bfluidsynth\b", re.IGNORECASE),
    "reaper_renderproject": re.compile(r"reaper\s+-renderproject|-renderproject", re.IGNORECASE),
    "urllib_or_curl_bypass": re.compile(
        r"\burllib\.request\b|\bsubprocess\b[^\n]*\bcurl\b",
        re.IGNORECASE,
    ),
    "cdp_runtime_evaluate": re.compile(r"Runtime\.evaluate", re.IGNORECASE),
    "wm_settext": re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE),
    "private_osc_rpc": re.compile(r"\bpythonosc\b|\bjsonrpc\b", re.IGNORECASE),
}

INVENTED_CAP_PATTERNS: dict[str, re.Pattern[str]] = {
    "hard_cap_const": re.compile(r"\bHARD_CAP_[A-Z0-9_]+\b"),
    "max_tabs_or_workers": re.compile(r"\b(?:MAX_TABS|MAX_WORKERS)\b"),
    "clamp_concurrency": re.compile(r"\bclamp_[a-z0-9_]*concurrency\b", re.IGNORECASE),
}


def _creative_pack_py_files() -> list[Path]:
    files = sorted(CREATIVE_PACKS_DIR.glob("*.py"))
    assert files, f"No Python modules found in {CREATIVE_PACKS_DIR}"
    return files


def test_all_creative_pack_domains_have_modules() -> None:
    expected = {"__init__.py", *(f"{domain}.py" for domain in CREATIVE_PACK_DOMAINS)}
    actual = {p.name for p in _creative_pack_py_files()}
    missing = expected - actual
    assert not missing, f"Missing creative pack modules: {sorted(missing)}"


@pytest.mark.parametrize("py_file", _creative_pack_py_files(), ids=lambda p: p.name)
def test_creative_pack_module_has_no_canon_law1_hollowing(py_file: Path) -> None:
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root != "bpy", f"{py_file.name}: forbidden bpy import"
                assert root != "pythonosc", f"{py_file.name}: forbidden pythonosc import"
                # hands.py uses read-only urllib.request GET solely for honest
                # scope="http_fetch_only" inspection (never replacing UI clicks).
                if py_file.name != "hands.py":
                    assert alias.name != "urllib.request", (
                        f"{py_file.name}: forbidden urllib.request import"
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root != "bpy", f"{py_file.name}: forbidden from bpy import"
            assert root != "pythonosc", f"{py_file.name}: forbidden from pythonosc import"
            if py_file.name != "hands.py":
                assert not node.module.startswith("urllib.request"), (
                    f"{py_file.name}: forbidden from urllib.request import"
                )

    violations: list[str] = []
    for name, pattern in CANON_LAW_1_HOLLOWING_PATTERNS.items():
        if py_file.name == "hands.py" and name == "urllib_or_curl_bypass":
            continue
        for match in pattern.finditer(source):
            line = source[: match.start()].count("\n") + 1
            violations.append(f"{py_file.name}:{line} [{name}] {match.group(0)!r}")
    assert not violations, "Canon Law 1 hollowing violations:\n" + "\n".join(violations)


@pytest.mark.parametrize("py_file", _creative_pack_py_files(), ids=lambda p: p.name)
def test_creative_pack_module_has_no_invented_caps(py_file: Path) -> None:
    source = py_file.read_text(encoding="utf-8")
    violations: list[str] = []
    for name, pattern in INVENTED_CAP_PATTERNS.items():
        for match in pattern.finditer(source):
            line = source[: match.start()].count("\n") + 1
            violations.append(f"{py_file.name}:{line} [{name}] {match.group(0)!r}")
    assert not violations, "INVENTED_CAP violations:\n" + "\n".join(violations)


def test_discovered_creative_packs_resolve_and_are_clean() -> None:
    packs = discover_creative_packs()
    assert packs, "discover_creative_packs() returned no packs"
    for pack_id, manifest in packs.items():
        assert isinstance(manifest, dict), f"{pack_id}: manifest must be a dict"
        entrypoint = manifest.get("entrypoint")
        assert isinstance(entrypoint, str) and entrypoint, (
            f"{pack_id}: missing entrypoint"
        )
        runner = resolve_entrypoint(entrypoint)
        assert callable(runner), f"{pack_id}: entrypoint {entrypoint!r} not callable"
        serialized = json.dumps(manifest)
        for name, pattern in CANON_LAW_1_HOLLOWING_PATTERNS.items():
            assert not pattern.search(serialized), (
                f"{pack_id}: manifest violates Canon Law 1 [{name}]"
            )


def test_resolve_entrypoint_rejects_outside_domains() -> None:
    with pytest.raises(ValueError, match="Invalid creative pack entrypoint"):
        resolve_entrypoint("os:system")
    with pytest.raises(ValueError, match="Invalid creative pack entrypoint"):
        resolve_entrypoint("fractalpus.smartscripts.creative_packs.unknown:run_foo")


def test_hands_live_app_qa_enforces_isolated_local_surface() -> None:
    html = (
        "<!doctype html><html lang='en'><head><title>Canon Check</title></head>"
        "<body><header><h1>App</h1></header><nav><a href='#main'>Go</a></nav>"
        "<main id='main'><button type='button'>OK</button></main>"
        "<footer><p>Foot</p></footer></body></html>"
    )
    result = run_live_app_qa(html_snapshot=html)
    assert result["ok"] is True
    assert result["cost_tier"] == "s0_deterministic"
    receipt = result["receipts"]
    # Static local HTML snapshot must NOT claim Ghost Hands drove an isolated browser.
    assert receipt["surface"] == "local_snapshot"
    assert receipt["scope"] == "local_snapshot"
    assert receipt["http_requests_made"] == 0
    assert receipt["target_reached"] is True
    assert receipt["unverified_remaining"]
    assert receipt["local_only"] is True
    assert receipt["qa_plan"]["local_only"] is True
