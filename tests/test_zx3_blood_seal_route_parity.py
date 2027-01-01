"""Behavioral tests for ZX-3 native seal expiry and route scoring parity."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.routing.canonical_router import (
    CanonicalRouter,
    CanonicalRouteRequest,
    score_routes_with_parity,
)
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageTaskSignal,
    SubstrateCapacitySignal,
)
from fractalpus.smartscripts.native_verify_bridge import (
    canonicalize_smartscript_v2_pack,
    check_smartscript_seal_expiry,
    verify_smartscript_v2_pack,
)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_fake_native_script(tmp_path: Path, name: str, response_obj: dict[str, Any]) -> Path:
    """Create a cross-platform fake native executable that emits JSON on stdout."""
    payload_json = json.dumps(response_obj)
    py_script = tmp_path / f"{name}.py"
    py_script.write_text(
        f"import json, sys\n_ = sys.stdin.read()\nprint({payload_json!r})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper
    wrapper = tmp_path / f"{name}.sh"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
        encoding="utf-8",
    )
    mode = wrapper.stat().st_mode
    wrapper.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def _make_v2_pack(
    canonical_payload: str,
    *,
    issued_at_epoch: int | None = None,
    expires_at_epoch: int | None = None,
) -> dict[str, Any]:
    pack: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "pack_id": "pack-zx3-test",
        "steps": [{"id": "step-1", "action": "noop"}],
        "canonical_payload": canonical_payload,
    }
    if issued_at_epoch is not None:
        pack["issued_at_epoch"] = issued_at_epoch
    if expires_at_epoch is not None:
        pack["expires_at_epoch"] = expires_at_epoch
    pack["seal_sha256"] = _sha256_hex(canonicalize_smartscript_v2_pack(pack))
    return pack


class TestSmartscriptSealExpiryParity:
    def test_valid_seal_passes(self) -> None:
        payload = '{"rule":"allow"}'
        digest = _sha256_hex(payload)
        res = check_smartscript_seal_expiry(
            "pack-valid",
            payload,
            digest,
            issued_at_epoch=1000,
            expires_at_epoch=2000,
            now_epoch=1500,
            prefer_native=False,
        )
        assert res["ok"] is True
        assert res["valid"] is True
        assert res["expired"] is False
        assert res["reason_code"] == "SEAL_VALID"
        assert res["parity_ok"] is True
        assert res["elapsed_ms"] >= 0
        assert res["elapsed_us"] >= 0

    def test_expired_seal_fails_closed(self) -> None:
        payload = '{"rule":"allow"}'
        digest = _sha256_hex(payload)
        res = check_smartscript_seal_expiry(
            "pack-expired",
            payload,
            digest,
            issued_at_epoch=1000,
            expires_at_epoch=1500,
            now_epoch=1600,
            prefer_native=False,
        )
        assert res["ok"] is False
        assert res["valid"] is False
        assert res["expired"] is True
        assert res["reason_code"] == "SEAL_EXPIRED"

    @pytest.mark.parametrize(
        ("issued", "expires", "now", "max_ttl", "expected_reason"),
        [
            (2000, 1000, 1500, 0, "INVALID_WINDOW"),
            (1000, 2000, 1500, 500, "TTL_EXCEEDED"),
            (2000, 3000, 1500, 0, "NOT_YET_VALID"),
        ],
    )
    def test_window_and_ttl_errors_fail_closed(
        self,
        issued: int,
        expires: int,
        now: int,
        max_ttl: int,
        expected_reason: str,
    ) -> None:
        payload = '{"rule":"window"}'
        digest = _sha256_hex(payload)
        res = check_smartscript_seal_expiry(
            "pack-window",
            payload,
            digest,
            issued_at_epoch=issued,
            expires_at_epoch=expires,
            now_epoch=now,
            max_ttl_secs=max_ttl,
            prefer_native=False,
        )
        assert res["ok"] is False
        assert res["valid"] is False
        assert res["reason_code"] == expected_reason

    def test_digest_mismatch_fails_closed(self) -> None:
        payload = '{"rule":"digest"}'
        wrong_digest = "0" * 64
        res = check_smartscript_seal_expiry(
            "pack-digest-mismatch",
            payload,
            wrong_digest,
            issued_at_epoch=1000,
            expires_at_epoch=2000,
            now_epoch=1500,
            prefer_native=False,
        )
        assert res["ok"] is False
        assert res["valid"] is False
        assert res["reason_code"] == "DIGEST_MISMATCH"

    def test_missing_digest_fails_closed(self) -> None:
        payload = '{"rule":"missing"}'
        res = check_smartscript_seal_expiry(
            "pack-missing-digest",
            payload,
            "",
            issued_at_epoch=1000,
            expires_at_epoch=2000,
            now_epoch=1500,
            prefer_native=False,
        )
        assert res["ok"] is False
        assert res["valid"] is False
        assert res["reason_code"] == "MISSING_DIGEST"

    def test_native_parity_mismatch_fails_closed(self, tmp_path: Path) -> None:
        payload = '{"rule":"parity"}'
        digest = _sha256_hex(payload)
        fake_bin = _make_fake_native_script(
            tmp_path,
            "fake_seal_mismatch",
            {
                "ok": False,
                "valid": False,
                "expired": True,
                "tampered": False,
                "remaining_secs": 0,
                "reason_code": "SEAL_EXPIRED",
                "error": "mismatch",
                "sha256": digest,
                "pack_id": "pack-parity",
            },
        )
        res = check_smartscript_seal_expiry(
            "pack-parity",
            payload,
            digest,
            issued_at_epoch=1000,
            expires_at_epoch=2000,
            now_epoch=1500,
            prefer_native=True,
            native_bin=fake_bin,
        )
        assert res["ok"] is False
        assert res["valid"] is False
        assert res["parity_ok"] is False
        assert res["reason_code"] == "PARITY_MISMATCH"
        assert res["parity_mismatches"]

    def test_verify_v2_pack_expiry_integration(self) -> None:
        payload = '{"rule":"v2"}'

        # Backward compatible: no expiry metadata
        pack_no_expiry = _make_v2_pack(payload)
        res_plain = verify_smartscript_v2_pack(pack_no_expiry)
        assert res_plain["ok"] is True
        assert res_plain["verified"] is True

        # Valid expiry metadata
        pack_valid = _make_v2_pack(payload, issued_at_epoch=1000, expires_at_epoch=2000)
        res_valid = verify_smartscript_v2_pack(pack_valid, now_epoch=1500)
        assert res_valid["ok"] is True
        assert res_valid["verified"] is True
        assert "seal_expiry" in res_valid
        assert res_valid["seal_expiry"]["reason_code"] == "SEAL_VALID"

        # Expired metadata
        pack_expired = _make_v2_pack(payload, issued_at_epoch=1000, expires_at_epoch=1400)
        res_expired = verify_smartscript_v2_pack(pack_expired, now_epoch=1500)
        assert res_expired["ok"] is False
        assert res_expired["verified"] is False
        assert res_expired["reason"] == "SEAL_EXPIRED"


class TestSkillRouteScoringParity:
    def test_ranking_tie_break_disabled_and_penalty_clamping(self) -> None:
        candidates = [
            {
                "name": "zeta-exact",
                "keywords": ["code", "review"],
                "priority": 1,
                "latency_ms": -100,
                "cost_units": -5,
                "enabled": True,
            },
            {
                "name": "alpha-prefix",
                "keywords": ["code"],
                "priority": 2,
                "latency_ms": 50,
                "cost_units": 1,
                "enabled": True,
            },
            {
                "name": "beta-disabled",
                "keywords": ["code", "review"],
                "priority": 99,
                "latency_ms": 0,
                "cost_units": 0,
                "enabled": False,
            },
            {
                "name": "tie-b",
                "keywords": ["code"],
                "priority": 0,
                "latency_ms": 0,
                "cost_units": 0,
                "enabled": True,
            },
            {
                "name": "tie-a",
                "keywords": ["code"],
                "priority": 0,
                "latency_ms": 0,
                "cost_units": 0,
                "enabled": True,
            },
        ]
        res1 = score_routes_with_parity("zeta-exact", candidates, tokens=("code",), prefer_native=False)
        res2 = score_routes_with_parity("zeta-exact", candidates, tokens=("code",), prefer_native=False)
        assert res1["ok"] is True
        assert res1["parity_ok"] is True
        assert res1["elapsed_ms"] >= 0
        assert res1["elapsed_us"] >= 0
        assert res1["best_route"] == "zeta-exact"
        assert res1["ranked"] == res2["ranked"]

        ranked_names = [row["name"] for row in res1["ranked"]]
        assert "beta-disabled" not in ranked_names
        assert ranked_names.index("tie-a") < ranked_names.index("tie-b")

    def test_native_parity_mismatch_fails_closed(self, tmp_path: Path) -> None:
        candidates = [
            {
                "name": "route-one",
                "keywords": ["build"],
                "priority": 1,
                "latency_ms": 10,
                "cost_units": 1,
                "enabled": True,
            }
        ]
        fake_bin = _make_fake_native_script(
            tmp_path,
            "fake_route_mismatch",
            {
                "ok": True,
                "engine": "skill_route_s0.route_scorer",
                "ranked": [{"name": "route-one", "score": 999999}],
                "best_route": "route-one",
            },
        )
        res = score_routes_with_parity(
            "route-one",
            candidates,
            prefer_native=True,
            native_bin=fake_bin,
        )
        assert res["ok"] is False
        assert res["parity_ok"] is False
        assert res["reason"] == "PARITY_MISMATCH"
        assert res["parity_mismatches"]

    def test_canonical_router_attaches_route_score_receipt(self) -> None:
        router = CanonicalRouter()
        task = ArbitrageTaskSignal(task_id="zx3-route-test", semantic_class="code-review")
        capacities = [
            SubstrateCapacitySignal(
                substrate_id="code-review",
                pricing_tier="subscription",
                observed_latency_ms=20.0,
            ),
            SubstrateCapacitySignal(
                substrate_id="general",
                pricing_tier="free",
                observed_latency_ms=40.0,
            ),
        ]
        request = CanonicalRouteRequest(task=task, capacities=capacities)
        result = router.route(request)
        assert result.route_score_receipt is not None
        assert result.route_score_receipt["parity_ok"] is True
        assert result.route_score_receipt["elapsed_ms"] >= 0
        assert result.route_score_receipt["elapsed_us"] >= 0
