"""Comprehensive unit, adversarial, and live-dogfood tests for W26-D web asset contract capsule."""
from __future__ import annotations

import functools
import http.server
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from fractalpus import federated_tablets
from fractalpus.cockpit.static_ui import render_cockpit_html
from fractalpus.contracts.web_asset_contract import (
    DEFAULT_EXPECTED_MIME_TYPES,
    LOOPBACK_HOSTS,
    WEB_ASSET_CONTRACT_CAPSULE_NAME,
    WEB_ASSET_CONTRACT_GOLDEN_VECTORS,
    AssetReference,
    WebAssetContractReport,
    build_web_asset_contract_capsule,
    check_mime_contract,
    check_static_route_allowlist,
    extract_asset_references,
    probe_localhost_assets,
    run_web_asset_contract_capsule,
    verify_web_asset_contract,
    verify_web_asset_contract_capsule,
)
from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    CapsuleTrustPolicy,
)


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    """Silent static handler for local loopback probing tests."""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None


class _BrokenMimeHandler(http.server.BaseHTTPRequestHandler):
    """Serves / with HTML referencing /app.css, but serves /app.css as application/json."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            body = b'<html><head><link rel="stylesheet" href="/app.css"></head></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/app.css":
            body = b'{"error": "not css"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None


def _start_test_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> tuple[socketserver.TCPServer, str, threading.Thread]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}", thread


class TestAssetExtraction(unittest.TestCase):
    """1. Asset extraction from HTML and CSS, ignoring external/non-local schemes."""

    def test_extracts_html_and_css_refs_and_strips_query_and_fragment(self) -> None:
        html = """
        <!doctype html>
        <html>
          <head>
            <link rel="stylesheet" href="/static/app.css?v=123#top">
            <script src="/static/bundle.js?cache=bust"></script>
            <style>
              body { background: url('/static/bg.webp?q=1'); }
              .icon { mask: url("/static/icon.svg#glyph"); }
            </style>
          </head>
          <body>
            <img src="/static/logo.png?w=64" alt="logo">
          </body>
        </html>
        """
        refs = extract_asset_references(html)
        self.assertTrue(all(isinstance(r, AssetReference) for r in refs))
        paths = [r.normalized_path for r in refs]
        self.assertEqual(
            paths,
            [
                "/static/app.css",
                "/static/bundle.js",
                "/static/bg.webp",
                "/static/icon.svg",
                "/static/logo.png",
            ],
        )

    def test_ignores_external_and_special_schemes(self) -> None:
        html = """
        <link rel="stylesheet" href="https://cdn.example.com/app.css">
        <script src="http://insecure.example.com/app.js"></script>
        <script src="//cdn.example.com/proto-relative.js"></script>
        <img src="data:image/png;base64,AAAA">
        <img src="blob:https://localhost/1234">
        <a href="javascript:void(0)"></a>
        <a href="mailto:ops@example.com"></a>
        <link rel="icon" href="#local-anchor">
        <style>.x { background: url("data:image/svg+xml;utf8,<svg></svg>"); }</style>
        """
        refs = extract_asset_references(html)
        self.assertEqual(refs, [])


class TestRouteAllowlistAndTraversal(unittest.TestCase):
    """2. Route allowlist violations and path traversal rejection."""

    def test_rejects_path_traversal(self) -> None:
        for bad_path in ("/../etc/passwd", "/static/../../secret.js", "..\\windows\\win.ini"):
            ok, reason = check_static_route_allowlist(bad_path, allowed_routes=("/static/",))
            self.assertFalse(ok, f"Expected traversal rejection for {bad_path}")
            self.assertIn("traversal", reason.lower())

    def test_enforces_allowed_routes_and_static_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_dir = root / "static"
            static_dir.mkdir(parents=True)
            (static_dir / "app.css").write_text("body {}", encoding="utf-8")

            ok, _ = check_static_route_allowlist(
                "/static/app.css",
                allowed_routes=("/static/",),
                static_root=root,
            )
            self.assertTrue(ok)

            bad_route, _ = check_static_route_allowlist(
                "/admin/secret.js",
                allowed_routes=("/static/",),
                static_root=root,
            )
            self.assertFalse(bad_route)

            missing_file, _ = check_static_route_allowlist(
                "/static/missing.css",
                allowed_routes=("/static/",),
                static_root=root,
            )
            self.assertFalse(missing_file)


class TestMimeContract(unittest.TestCase):
    """3. MIME / Content-Type contract checks and HTTP status != 200."""

    def test_mime_contract_passes_for_expected_types(self) -> None:
        self.assertIn(".css", DEFAULT_EXPECTED_MIME_TYPES)
        valid_cases = [
            ("/app.css", "text/css; charset=utf-8"),
            ("/app.js", "application/javascript"),
            ("/mod.mjs", "text/javascript; charset=utf-8"),
            ("/logo.svg", "image/svg+xml"),
            ("/logo.png", "image/png"),
            ("/photo.jpg", "image/jpeg"),
            ("/bg.webp", "image/webp"),
            ("/engine.wasm", "application/wasm"),
            ("/data.json", "application/json"),
        ]
        for path, ctype in valid_cases:
            ok, reason = check_mime_contract(path, ctype)
            self.assertTrue(ok, f"Expected {path} with {ctype} to pass, got: {reason}")

    def test_mime_contract_fails_on_mismatches_and_missing_header(self) -> None:
        invalid_cases = [
            ("/app.css", "application/json"),
            ("/app.js", "text/plain"),
            ("/mod.mjs", "application/octet-stream"),
            ("/logo.svg", "text/plain"),
            ("/logo.png", "image/jpeg"),
            ("/photo.jpg", "image/png"),
            ("/bg.webp", "image/png"),
            ("/engine.wasm", "application/octet-stream"),
            ("/data.json", "text/html"),
            ("/app.css", None),
            ("/app.css", ""),
        ]
        for path, ctype in invalid_cases:
            ok, _ = check_mime_contract(path, ctype)
            self.assertFalse(ok, f"Expected {path} with {ctype!r} to fail")

    def test_verify_web_asset_contract_catches_http_errors_and_mime_mismatches(self) -> None:
        html = '<link rel="stylesheet" href="/static/app.css"><script src="/static/app.js"></script>'
        report = verify_web_asset_contract(
            html_sources=[html],
            allowed_routes=("/static/",),
            served_responses={
                "/static/app.css": (200, "application/json"),
                "/static/app.js": (404, "text/plain"),
            },
        )
        self.assertIsInstance(report, WebAssetContractReport)
        self.assertFalse(report.ok)
        self.assertEqual(len(report.mime_mismatches), 1)
        self.assertEqual(len(report.http_errors), 1)
        self.assertIn("findings", report.to_dict())


class TestLoopbackProbingAndSSRF(unittest.TestCase):
    """4. Loopback-only probe_localhost_assets and SSRF rejection."""

    def test_loopback_hosts_constant(self) -> None:
        self.assertIn("127.0.0.1", LOOPBACK_HOSTS)
        self.assertIn("localhost", LOOPBACK_HOSTS)

    def test_rejects_non_loopback_urls(self) -> None:
        for url in (
            "http://example.com",
            "https://169.254.169.254/latest/meta-data/",
            "http://" + "10.0." + "0.1:8080",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                probe_localhost_assets(url)

    def test_live_http_server_passing_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><head><link rel="stylesheet" href="/app.css">'
                '<script src="/app.js"></script></head></html>',
                encoding="utf-8",
            )
            (root / "app.css").write_text("body { color: #111; }", encoding="utf-8")
            (root / "app.js").write_text("console.log('ok');", encoding="utf-8")

            handler = functools.partial(_QuietStaticHandler, directory=str(root))
            server, base_url, thread = _start_test_server(handler)
            try:
                report = probe_localhost_assets(base_url, entry_paths=("/index.html",))
                self.assertTrue(report.ok, f"Expected passing report, got {report.to_dict()}")
                self.assertEqual(report.checked_count, 2)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)

    def test_live_http_server_failing_mime_case(self) -> None:
        server, base_url, thread = _start_test_server(_BrokenMimeHandler)
        try:
            report = probe_localhost_assets(base_url, entry_paths=("/",))
            self.assertFalse(report.ok)
            self.assertTrue(len(report.mime_mismatches) >= 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class TestWebAssetContractCapsule(unittest.TestCase):
    """5. Signed web_asset_contract Proof-Carrying Capsule & federated_tablets exports."""

    def test_golden_vectors_and_signed_capsule_lifecycle(self) -> None:
        self.assertEqual(WEB_ASSET_CONTRACT_CAPSULE_NAME, "web_asset_contract")
        self.assertGreaterEqual(len(WEB_ASSET_CONTRACT_GOLDEN_VECTORS), 2)

        keyring = CapsuleKeyring(hmac_keys={"w26d-key": "w26d-test-secret-material"})
        policy = CapsuleTrustPolicy(trusted_key_ids=("w26d-key",), require_signature=True)

        capsule = build_web_asset_contract_capsule(keyring=keyring, key_id="w26d-key")
        receipt = verify_web_asset_contract_capsule(capsule, policy, keyring=keyring)
        self.assertEqual(receipt.status, "ACCEPTED")

        # Clean run -> ok: true
        clean_result = run_web_asset_contract_capsule(
            capsule,
            policy,
            keyring=keyring,
            html_sources=['<link rel="stylesheet" href="/static/app.css">'],
            allowed_routes=("/static/",),
            served_responses={"/static/app.css": (200, "text/css")},
        )
        self.assertTrue(clean_result["ok"])
        self.assertEqual(clean_result["capsule_receipt"]["status"], "ACCEPTED")

        # Planted regression -> ok: false
        regression_result = run_web_asset_contract_capsule(
            capsule,
            policy,
            keyring=keyring,
            html_sources=['<link rel="stylesheet" href="/static/app.css"><script src="/evil.js"></script>'],
            allowed_routes=("/static/",),
            served_responses={
                "/static/app.css": (200, "application/json"),
                "/evil.js": (200, "application/javascript"),
            },
        )
        self.assertFalse(regression_result["ok"])

        # Tampered capsule -> REJECTED
        tampered = capsule.to_dict()
        tampered["publisher_id"] = "attacker.invalid"
        tampered_receipt = verify_web_asset_contract_capsule(tampered, policy, keyring=keyring)
        self.assertEqual(tampered_receipt.status, "REJECTED")

    def test_federated_tablets_exports_wired(self) -> None:
        self.assertTrue(hasattr(federated_tablets, "export_web_asset_contract_capsule"))
        self.assertTrue(hasattr(federated_tablets, "verify_web_asset_contract_capsule"))
        self.assertTrue(hasattr(federated_tablets, "run_web_asset_contract_capsule"))

        keyring = CapsuleKeyring(hmac_keys={"ft-key": "ft-secret-material"})
        policy = CapsuleTrustPolicy(trusted_key_ids=("ft-key",), require_signature=True)
        capsule = build_web_asset_contract_capsule(keyring=keyring, key_id="ft-key")
        with tempfile.TemporaryDirectory() as tmpdir:
            dest_path = Path(tmpdir) / "web_asset_contract.capsule.json"
            exported_path = federated_tablets.export_web_asset_contract_capsule(
                capsule,
                dest_path,
                cfg={"federated_tablets": {"export_enabled": True}},
            )
            self.assertTrue(Path(exported_path).exists())
            receipt = federated_tablets.verify_web_asset_contract_capsule(exported_path, policy, keyring=keyring)
            self.assertEqual(receipt.status, "ACCEPTED")

        res = federated_tablets.run_web_asset_contract_capsule(
            capsule,
            policy,
            keyring=keyring,
            html_sources=['<script src="/static/app.js"></script>'],
            allowed_routes=("/static/",),
            served_responses={"/static/app.js": (200, "application/javascript")},
        )
        self.assertTrue(res["ok"])


class TestCockpitLiveDogfood(unittest.TestCase):
    """6. Live dogfood test against render_cockpit_html() and cockpit.server."""

    def test_render_cockpit_html_passes_web_asset_contract(self) -> None:
        html = render_cockpit_html()
        self.assertIn("<html", html.lower())
        report = verify_web_asset_contract(html_sources=[html])
        self.assertTrue(report.ok, f"Cockpit HTML failed asset contract: {report.to_dict()}")


if __name__ == "__main__":
    unittest.main()
