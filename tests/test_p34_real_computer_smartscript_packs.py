"""Behavioral tests for P34 Real-Computer SmartScript Packs.

Covers:
1. SHA-256 sealing and fail-closed manifest/script verification.
2. Canon Law 1 (Hybrid Read / Hardware Write) step-purity validation.
3. Secret and machine-local path scrubbing before sealing.
4. Zero invented concurrency/tab/worker/seat caps.
5. Live ``seed_default_smartscripts`` integration and idempotency.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import real_computer_pack_library as pack_lib
from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_IDS,
    build_real_computer_pack_manifest,
    compute_pack_seal_sha256,
    materialize_real_computer_packs,
    scrub_pack_payload,
    validate_canon_law_1_step_purity,
    verify_sealed_pack_manifest,
)

EXPECTED_PACK_IDS = (
    "real-computer-creative-studio",
    "real-computer-dev-pr-verify",
    "real-computer-parallel-browser-research",
)

_LOCAL_PATH_PATTERNS = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"']+"),
    re.compile(r"/Users/[^/\s\"']+"),
    re.compile(r"/home/[^/\s\"']+"),
)

_INVENTED_CAP_PATTERNS = (
    re.compile(r"\bMAX_TABS\b"),
    re.compile(r"\bMAX_SEATS\b"),
    re.compile(r"\bMAX_WORKERS\b"),
    re.compile(r"\bHARD_CAP_[A-Z0-9_]+\b"),
    re.compile(r"\bclamp_[a-z0-9_]+_concurrency\b"),
)


def _load_materialized_pack(store_dir: Path, skill_id: str) -> tuple[dict[str, Any], Path]:
    pack_dir = store_dir / skill_id
    manifest_path = pack_dir / "v1.manifest.json"
    script_path = pack_dir / "v1_script.py"
    assert manifest_path.is_file(), f"Missing manifest for {skill_id}: {manifest_path}"
    assert script_path.is_file(), f"Missing script for {skill_id}: {script_path}"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    return payload, script_path


# ---------------------------------------------------------------------------
# 1. SHA-256 sealing & fail-closed verification
# ---------------------------------------------------------------------------


def test_materialize_and_verify_sealed_packs(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    result = materialize_real_computer_packs(store_dir)
    assert isinstance(result, dict)

    for skill_id in EXPECTED_PACK_IDS:
        assert skill_id in REAL_COMPUTER_PACK_IDS
        payload, script_path = _load_materialized_pack(store_dir, skill_id)

        seal = payload.get("pack_seal_sha256")
        assert isinstance(seal, str) and len(seal) == 64
        assert compute_pack_seal_sha256(payload) == seal

        ok, reason = verify_sealed_pack_manifest(payload, script_path=script_path)
        assert ok is True, f"{skill_id} failed seal verification: {reason}"


def test_verify_sealed_pack_fails_closed_when_seal_missing(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    materialize_real_computer_packs(store_dir, skill_ids=[EXPECTED_PACK_IDS[0]])
    payload, script_path = _load_materialized_pack(store_dir, EXPECTED_PACK_IDS[0])

    missing_seal = copy.deepcopy(payload)
    missing_seal.pop("pack_seal_sha256", None)

    ok, reason = verify_sealed_pack_manifest(missing_seal, script_path=script_path)
    assert ok is False
    assert reason


def test_verify_sealed_pack_fails_closed_on_tampered_manifest_field(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    materialize_real_computer_packs(store_dir, skill_ids=[EXPECTED_PACK_IDS[0]])
    payload, script_path = _load_materialized_pack(store_dir, EXPECTED_PACK_IDS[0])

    tampered = copy.deepcopy(payload)
    tampered["description"] = f"{tampered.get('description', '')} [tampered]"

    ok, reason = verify_sealed_pack_manifest(tampered, script_path=script_path)
    assert ok is False
    assert reason

    if tampered.get("steps"):
        tampered_step = copy.deepcopy(payload)
        tampered_step["steps"][0]["description"] = "tampered step"
        ok_step, reason_step = verify_sealed_pack_manifest(
            tampered_step, script_path=script_path
        )
        assert ok_step is False
        assert reason_step


def test_verify_sealed_pack_fails_closed_on_tampered_script(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    materialize_real_computer_packs(store_dir, skill_ids=[EXPECTED_PACK_IDS[0]])
    payload, script_path = _load_materialized_pack(store_dir, EXPECTED_PACK_IDS[0])

    script_path.write_text(
        script_path.read_text(encoding="utf-8") + "\n# tampered\n",
        encoding="utf-8",
    )

    ok, reason = verify_sealed_pack_manifest(payload, script_path=script_path)
    assert ok is False
    assert reason


# ---------------------------------------------------------------------------
# 2. Canon Law 1 step-purity validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", EXPECTED_PACK_IDS)
def test_builtin_packs_pass_canon_law_1_step_purity(skill_id: str) -> None:
    manifest, source = build_real_computer_pack_manifest(skill_id, version=1)
    assert source.strip()
    steps = manifest.steps if hasattr(manifest, "steps") else manifest["steps"]
    ok, violations = validate_canon_law_1_step_purity(steps)
    assert ok is True, f"{skill_id} violated Canon Law 1: {violations}"
    assert violations == []


@pytest.mark.parametrize(
    ("label", "bad_step"),
    [
        (
            "blender_background_python",
            {
                "step_id": "s1",
                "action": "shell",
                "command": "blender --background --python render_scene.py",
                "input_mode": "hardware_input",
            },
        ),
        (
            "bpy_bypass",
            {
                "step_id": "s2",
                "action": "python_callable",
                "target": "bpy.ops.render.render",
                "input_mode": "hardware_input",
            },
        ),
        (
            "fluidsynth_cli",
            {
                "step_id": "s3",
                "action": "shell",
                "command": "fluidsynth -ni soundfont.sf2 track.mid -F out.wav",
                "input_mode": "hardware_input",
            },
        ),
        (
            "reaper_renderproject",
            {
                "step_id": "s4",
                "action": "shell",
                "command": "reaper -renderproject session.rpp",
                "input_mode": "hardware_input",
            },
        ),
        (
            "curl_replacing_browser_ui",
            {
                "step_id": "s5",
                "action": "browser_download",
                "command": "curl -sL https://example.com/asset.zip -o asset.zip",
                "input_mode": "hardware_input",
            },
        ),
        (
            "urllib_replacing_browser_ui",
            {
                "step_id": "s6",
                "action": "browser_fetch",
                "command": "python -c \"import urllib.request; urllib.request.urlopen('https://example.com')\"",
                "input_mode": "hardware_input",
            },
        ),
        (
            "cdp_runtime_evaluate",
            {
                "step_id": "s7",
                "action": "browser_act",
                "method": "Runtime.evaluate",
                "args": {"expression": "document.querySelector('button').click()"},
                "input_mode": "hardware_input",
            },
        ),
        (
            "wm_settext_bypass",
            {
                "step_id": "s8",
                "action": "desktop_type",
                "method": "WM_SETTEXT",
                "input_mode": "hardware_input",
            },
        ),
        (
            "private_osc_rpc_bypass",
            {
                "step_id": "s9",
                "action": "desktop_act",
                "transport": "osc_rpc_bypass",
                "command": "send_osc /track/1/volume 0.8",
                "input_mode": "hardware_input",
            },
        ),
    ],
)
def test_canon_law_1_rejects_hollowing_bypasses(label: str, bad_step: dict[str, Any]) -> None:
    ok, violations = validate_canon_law_1_step_purity([bad_step])
    assert ok is False, f"Expected Canon Law 1 to reject hollowing bypass: {label}"
    assert violations


@pytest.mark.parametrize(
    "ui_step",
    [
        {
            "step_id": "ui_missing_mode",
            "action": "browser_click",
            "surface": "browser",
            "description": "Click submit button in Chrome",
        },
        {
            "step_id": "desktop_wrong_mode",
            "action": "desktop_click",
            "surface": "desktop",
            "input_mode": "dom_injection",
            "description": "Click export button in native app",
        },
    ],
)
def test_canon_law_1_rejects_ui_step_without_hardware_input_mode(
    ui_step: dict[str, Any],
) -> None:
    ok, violations = validate_canon_law_1_step_purity([ui_step])
    assert ok is False
    assert violations


# ---------------------------------------------------------------------------
# 3. Secret & local-path scrubbing before sealing
# ---------------------------------------------------------------------------


def test_scrub_pack_payload_removes_secrets_and_local_paths() -> None:
    fake_openai_token = "sk" + "-test-fake-key-1234567890abcdef"
    fake_gh_token = "ghp" + "_" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8"
    win_path = "C:\\Use" + "rs\\alice\\Documents\\project\\secret.txt"
    mac_path = "/Use" + "rs/alice/Projects/studio/render.blend"
    linux_path = "/ho" + "me/alice/work/repo/config.json"

    dirty_payload = {
        "skill_id": "test-scrub",
        "description": f"Uses {fake_openai_token} and {fake_gh_token}",
        "steps": [
            {
                "step_id": "s1",
                "args": {
                    "win": win_path,
                    "mac": mac_path,
                    "linux": linux_path,
                    "auth": f"Bearer {fake_openai_token}",
                },
            }
        ],
    }

    scrubbed = scrub_pack_payload(dirty_payload)
    serialized = json.dumps(scrubbed)

    assert fake_openai_token not in serialized
    assert fake_gh_token not in serialized
    assert "alice" not in serialized
    for pattern in _LOCAL_PATH_PATTERNS:
        assert not pattern.search(serialized), f"Unscrubbed local path matched {pattern.pattern}"


def test_materialized_packs_contain_no_local_paths_or_raw_secrets(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    materialize_real_computer_packs(store_dir)

    secret_prefix_re = re.compile(r"\b(?:" + "sk" + r"-[A-Za-z0-9_-]{12,}|" + "ghp" + r"_[A-Za-z0-9]{20,})\b")

    for skill_id in EXPECTED_PACK_IDS:
        payload, script_path = _load_materialized_pack(store_dir, skill_id)
        for text in (json.dumps(payload), script_path.read_text(encoding="utf-8")):
            assert not secret_prefix_re.search(text), f"Raw secret-like token in {skill_id}"
            for pattern in _LOCAL_PATH_PATTERNS:
                assert not pattern.search(text), (
                    f"Machine-local path ({pattern.pattern}) leaked in {skill_id}"
                )


# ---------------------------------------------------------------------------
# 4. Zero invented caps check
# ---------------------------------------------------------------------------


def test_zero_invented_caps_in_source_and_manifests(tmp_path: Path) -> None:
    source_text = inspect.getsource(pack_lib)
    for pattern in _INVENTED_CAP_PATTERNS:
        assert not pattern.search(source_text), (
            f"Invented cap pattern {pattern.pattern} found in real_computer_pack_library.py"
        )

    store_dir = tmp_path / "smartscripts"
    materialize_real_computer_packs(store_dir)
    for skill_id in EXPECTED_PACK_IDS:
        payload, script_path = _load_materialized_pack(store_dir, skill_id)
        for blob in (json.dumps(payload), script_path.read_text(encoding="utf-8")):
            for pattern in _INVENTED_CAP_PATTERNS:
                assert not pattern.search(blob), (
                    f"Invented cap pattern {pattern.pattern} found in materialized {skill_id}"
                )


# ---------------------------------------------------------------------------
# 5. Live seed_default_smartscripts integration test
# ---------------------------------------------------------------------------


def test_seed_default_smartscripts_includes_real_computer_packs_and_is_idempotent(
    tmp_path: Path,
) -> None:
    tmp_repo = tmp_path / "repo"
    tmp_repo.mkdir()
    tmp_store = tmp_path / "store"

    first = seed_default_smartscripts(
        tmp_repo,
        store_dir=tmp_store,
        include_stack_packs=False,
        record_ledger=False,
    )
    assert first["ok"] is True

    real_computer_seeded = first.get("real_computer_seeded") or []
    all_seeded = first.get("all_seeded") or []

    for skill_id in EXPECTED_PACK_IDS:
        assert skill_id in real_computer_seeded
        assert skill_id in all_seeded

        payload, script_path = _load_materialized_pack(tmp_store, skill_id)
        ok, reason = verify_sealed_pack_manifest(payload, script_path=script_path)
        assert ok is True, f"Seeded pack {skill_id} failed verification: {reason}"

    index_path = Path(first["capability_index_path"])
    assert index_path.is_file()
    index_text = index_path.read_text(encoding="utf-8")
    for skill_id in EXPECTED_PACK_IDS:
        assert skill_id in index_text, f"{skill_id} missing from capability_index.json"

    second = seed_default_smartscripts(
        tmp_repo,
        store_dir=tmp_store,
        overwrite=False,
        include_stack_packs=False,
        record_ledger=False,
    )
    assert second["ok"] is True
    assert second.get("real_computer_seeded") == []
