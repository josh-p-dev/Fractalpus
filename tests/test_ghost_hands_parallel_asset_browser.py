"""Behavioral tests for Ghost Hands parallel asset browser & SmartScript pack."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SMARTSCRIPT_PATH = (
    REPO_ROOT / "smartscripts" / "packs" / "parallel_asset_acquire.smartscript.json"
)


def _import_module() -> Any:
    import fractalpus.ghost_hands.parallel_asset_browser as mod

    return mod


def _is_license_allowed(result: Any) -> bool:
    if isinstance(result, bool):
        return result
    if isinstance(result, tuple) and result:
        return bool(result[0])
    if hasattr(result, "allowed"):
        return bool(result.allowed)
    if isinstance(result, dict) and "allowed" in result:
        return bool(result["allowed"])
    return bool(result)


def _is_tier_b_gated(result: Any) -> bool:
    if isinstance(result, bool):
        return result
    if isinstance(result, tuple) and result:
        return bool(result[0])
    if hasattr(result, "gated"):
        return bool(result.gated)
    if hasattr(result, "is_gated"):
        return bool(result.is_gated)
    if isinstance(result, dict):
        if "gated" in result:
            return bool(result["gated"])
        if "is_gated" in result:
            return bool(result["is_gated"])
    return bool(result)


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


@pytest.mark.parametrize(
    "license_text",
    [
        "CC0",
        "CC0 1.0 Universal",
        "Public Domain",
        "CC-BY-4.0",
        "MIT",
    ],
)
def test_evaluate_license_accepts_permissive(license_text: str) -> None:
    mod = _import_module()
    assert _is_license_allowed(mod.evaluate_license(license_text)) is True


@pytest.mark.parametrize(
    "license_text",
    [
        "All Rights Reserved",
        "Proprietary",
        "",
        "   ",
    ],
)
def test_evaluate_license_rejects_restricted_or_empty(license_text: str) -> None:
    mod = _import_module()
    assert _is_license_allowed(mod.evaluate_license(license_text)) is False


@pytest.mark.parametrize(
    ("body", "status_code"),
    [
        ("Please complete the CAPTCHA to continue.", 200),
        ("<div class='cf-turnstile'>Cloudflare Turnstile</div>", 200),
        ("Sign in to your account - Login required", 200),
        ("Enter your MFA verification code", 200),
        ("Subscribe to unlock this paywall content", 200),
        ("Unauthorized", 401),
        ("Payment Required", 402),
        ("Forbidden", 403),
    ],
)
def test_detect_tier_b_gate_flags_challenges(body: str, status_code: int) -> None:
    mod = _import_module()
    try:
        res = mod.detect_tier_b_gate(body, status_code=status_code)
    except TypeError:
        res = mod.detect_tier_b_gate(body, status_code)
    assert _is_tier_b_gated(res) is True


def test_detect_tier_b_gate_passes_clean_cc0_page() -> None:
    mod = _import_module()
    body = "<html><body><h1>Open Asset</h1><p>License: CC0 Public Domain</p></body></html>"
    try:
        res = mod.detect_tier_b_gate(body, status_code=200)
    except TypeError:
        res = mod.detect_tier_b_gate(body, 200)
    assert _is_tier_b_gated(res) is False


def test_parallel_acquire_loopback_server_and_cache_dedup(tmp_path: Path) -> None:
    mod = _import_module()

    asset_1_bytes = b"RIFF....WAVEfmt dummy-sword-clash-audio-payload"
    asset_2_bytes = b"\x89PNG\r\n\x1a\ndummy-shield-sprite-payload"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/cc0_audio.wav":
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("X-License", "CC0")
                self.end_headers()
                self.wfile.write(asset_1_bytes)
            elif self.path == "/cc0_sprite.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("X-License", "CC-BY-4.0")
                self.end_headers()
                self.wfile.write(asset_2_bytes)
            elif self.path == "/gated_captcha":
                body = b"<html><body>Please solve the CAPTCHA / Turnstile check</body></html>"
                self.send_response(403)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/proprietary_asset":
                body = b"<html><body>Proprietary - All Rights Reserved</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("X-License", "All Rights Reserved")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base = f"http://127.0.0.1:{port}"
        request_cls = mod.AssetRequest
        requests = [
            request_cls(
                asset_id="sword_clash",
                name="Sword Clash SFX",
                category="audio",
                page_url=f"{base}/cc0_audio.wav",
                download_url=f"{base}/cc0_audio.wav",
                source="loopback_test",
                expected_license="CC0",
                filename="sword_clash.wav",
            ),
            request_cls(
                asset_id="shield_sprite",
                name="Shield Sprite",
                category="image",
                page_url=f"{base}/cc0_sprite.png",
                download_url=f"{base}/cc0_sprite.png",
                source="loopback_test",
                expected_license="CC-BY-4.0",
                filename="shield_sprite.png",
            ),
            request_cls(
                asset_id="gated_item",
                name="Gated Asset",
                category="image",
                page_url=f"{base}/gated_captcha",
                download_url=f"{base}/gated_captcha",
                source="loopback_test",
                expected_license="CC0",
                filename="gated_item.png",
            ),
            request_cls(
                asset_id="prop_item",
                name="Proprietary Asset",
                category="image",
                page_url=f"{base}/proprietary_asset",
                download_url=f"{base}/proprietary_asset",
                source="loopback_test",
                expected_license="All Rights Reserved",
                filename="prop_item.png",
            ),
        ]

        browser = mod.ParallelAssetBrowser(output_dir=tmp_path, use_chrome=False)
        first_run = browser.acquire(requests)
        first_results = first_run.receipts
        by_id = {_get_field(r, "asset_id"): r for r in first_results}

        # Valid CC0 / CC-BY-4.0 assets downloaded with matching SHA-256
        for aid, expected_bytes, fname in [
            ("sword_clash", asset_1_bytes, "sword_clash.wav"),
            ("shield_sprite", asset_2_bytes, "shield_sprite.png"),
        ]:
            rec = by_id[aid]
            assert _get_field(rec, "status") in {"downloaded", "ok", "acquired"}
            saved_path = tmp_path / fname
            assert saved_path.exists()
            expected_sha = hashlib.sha256(expected_bytes).hexdigest()
            assert mod.compute_sha256(saved_path) == expected_sha
            assert _get_field(rec, "sha256") == expected_sha

        # Tier-B gated URL must NOT be saved
        assert _get_field(by_id["gated_item"], "status") == "tier_b_gated"
        assert not (tmp_path / "gated_item.png").exists()

        # Proprietary URL must NOT be saved
        assert _get_field(by_id["prop_item"], "status") == "license_rejected"
        assert not (tmp_path / "prop_item.png").exists()

        # Manifest written with provenance
        manifest_path = tmp_path / "assets_manifest.json"
        assert manifest_path.exists()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest

        # Second run hits local cache (0ms/$0 dedup)
        second_run = browser.acquire(requests)
        second_results = second_run.receipts
        by_id_second = {_get_field(r, "asset_id"): r for r in second_results}
        for aid in ("sword_clash", "shield_sprite"):
            rec = by_id_second[aid]
            assert _get_field(rec, "status") == "cache_hit"
            assert _get_field(rec, "cache_hit") is True
    finally:
        server.shutdown()
        server.server_close()


def test_smartscript_pack_schema_and_acyclic_dag() -> None:
    assert SMARTSCRIPT_PATH.exists(), f"Missing {SMARTSCRIPT_PATH}"
    data = json.loads(SMARTSCRIPT_PATH.read_text(encoding="utf-8"))

    assert data["schema"] == "smartscript.v2"
    assert data["id"] == "parallel-asset-acquire"
    assert data["standalone_outside_harness"] is True
    assert isinstance(data["name"], str) and data["name"].strip()
    assert isinstance(data["runtime"], dict) and data["runtime"]

    stages = data["stages"]
    assert isinstance(stages, list) and len(stages) >= 1

    stage_ids: list[str] = []
    deps: dict[str, list[str]] = {}
    required_keys = {"id", "tier", "kind", "entrypoint", "depends_on", "description"}

    for stage in stages:
        assert required_keys.issubset(stage.keys())
        sid = stage["id"]
        assert sid not in deps, f"Duplicate stage id: {sid}"
        stage_ids.append(sid)
        deps[sid] = list(stage["depends_on"])
        assert ":" in stage["entrypoint"]
        assert stage["entrypoint"].startswith("fractalpus.ghost_hands.parallel_asset_browser:")

    # All depends_on references must exist
    id_set = set(stage_ids)
    for sid, stage_deps in deps.items():
        for dep in stage_deps:
            assert dep in id_set, f"Stage {sid} depends on unknown stage {dep}"

    # Verify DAG is acyclic (3-color DFS)
    state: dict[str, int] = {}

    def _visit(node: str) -> None:
        st = state.get(node, 0)
        if st == 1:
            raise AssertionError(f"Cycle detected involving stage {node}")
        if st == 2:
            return
        state[node] = 1
        for dep in deps[node]:
            _visit(dep)
        state[node] = 2

    for sid in stage_ids:
        _visit(sid)
