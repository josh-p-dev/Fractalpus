"""Behavioral and adversarial tests for Mission Control RBAC token scopes (#8462)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fractalpus.mission_control.server import create_cockpit_server
from fractalpus.security.consent_redaction_fuzzer import run_rbac_boundary_fuzz_audit
from fractalpus.security.rbac import RBACTokenRegistry, RoleScope


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object], str]:
    headers: dict[str, str] = {"Origin": base_url}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), raw
    except HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw), raw


def _start_server(
    tmp_path: Path,
    *,
    registry: RBACTokenRegistry | None = None,
    default_token: str | None = None,
):
    server, _url, session_token = create_cockpit_server(
        tmp_path,
        host="127.0.0.1",
        port=0,
        token=default_token,
        include_prs=False,
        token_registry=registry,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    base_url = f"http://{host}:{port}"
    return server, thread, base_url, session_token


def test_rbac_scope_isolation_and_spoof_rejection(tmp_path: Path) -> None:
    viewer_tok = "tok_" + "viewer_" + ("v" * 16)
    operator_tok = "tok_" + "operator_" + ("o" * 16)
    admin_tok = "tok_" + "admin_" + ("a" * 16)
    expired_tok = "tok_" + "expired_" + ("e" * 16)

    registry = RBACTokenRegistry()
    registry.register(viewer_tok, role=RoleScope.VIEWER)
    registry.register(operator_tok, role=RoleScope.OPERATOR)
    registry.register(admin_tok, role=RoleScope.ADMIN)
    registry.register(
        expired_tok,
        role=RoleScope.ADMIN,
        expires_utc=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
    )

    server, thread, base_url, _ = _start_server(tmp_path, registry=registry)
    try:
        # viewer: read/events succeeds, mutations and admin denied
        status, _, _ = _http_request(base_url, "/api/events", token=viewer_tok)
        assert status == 200

        status, payload, raw = _http_request(
            base_url,
            "/api/actions/pause",
            method="POST",
            token=viewer_tok,
            body={"reason": "test"},
        )
        assert status == 403
        assert payload["error"] == "insufficient_scope"
        assert viewer_tok[:8] not in raw
        assert str(tmp_path) not in raw

        # Crafted X-Role: admin header with viewer token is ignored -> 403
        status, payload, raw = _http_request(
            base_url,
            "/api/admin/policy/rotate",
            method="POST",
            token=viewer_tok,
            extra_headers={"X-Role": "admin"},
            body={},
        )
        assert status == 403
        assert payload["error"] == "insufficient_scope"
        assert viewer_tok[:8] not in raw

        # operator: pause succeeds, admin policy rotate denied
        status, payload, _ = _http_request(
            base_url,
            "/api/actions/pause",
            method="POST",
            token=operator_tok,
            body={"reason": "maintenance"},
        )
        assert status == 200
        assert payload["ok"] is True

        status, payload, raw = _http_request(
            base_url,
            "/api/admin/policy/rotate",
            method="POST",
            token=operator_tok,
            body={},
        )
        assert status == 403
        assert payload["error"] == "insufficient_scope"
        assert operator_tok[:8] not in raw

        # admin: policy rotate succeeds
        status, payload, _ = _http_request(
            base_url,
            "/api/admin/policy/rotate",
            method="POST",
            token=admin_tok,
            body={},
        )
        assert status == 200
        assert payload["ok"] is True
        assert payload["action"] == "policy_rotate"

        # expired token fails closed with 401 token_expired
        status, payload, raw = _http_request(base_url, "/api/events", token=expired_tok)
        assert status == 401
        assert payload["error"] == "token_expired"
        assert expired_tok[:8] not in raw
        assert str(tmp_path) not in raw
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_default_single_session_token_is_admin(tmp_path: Path) -> None:
    server, thread, base_url, session_token = _start_server(tmp_path)
    try:
        status, payload, _ = _http_request(
            base_url,
            "/api/admin/policy/rotate",
            method="POST",
            token=session_token,
            body={},
        )
        assert status == 200
        assert payload["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_rbac_boundary_fuzzer_zero_leakage() -> None:
    report = run_rbac_boundary_fuzz_audit()
    assert report["all_passed"] is True
    assert report["failed_cases"] == 0
    assert report["total_cases"] >= 9
