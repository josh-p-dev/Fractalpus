"""Behavioral edge tests for federation airlock and consent fail-closed hardening."""

from __future__ import annotations

import math
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation import airlock, consent
from fractalpus.federation_consent.consent_store import ConsentRecord
from fractalpus.federation_v2.types import ConsentRequiredError


@dataclass
class _ValidDataclassPayload:
    summary: str
    score: float


class _ValidToDictPayload:
    def to_dict(self) -> dict[str, Any]:
        return {"summary": "clean entry", "count": 2}


class _ExplodingToDictPayload:
    def to_dict(self) -> dict[str, Any]:
        raise RuntimeError("SECRET_EXCEPTION_LEAK_TOKEN_999")


class _UnsupportedObject:
    pass


# ---------------------------------------------------------------------------
# Airlock valid behavior
# ---------------------------------------------------------------------------


def test_airlock_allows_valid_payloads() -> None:
    for payload in (
        {"summary": "clean benchmark result", "score": 0.95, "note": None},
        _ValidDataclassPayload(summary="clean dataclass", score=1.0),
        _ValidToDictPayload(),
        "clean non-empty string",
        42,
        3.14,
        True,
    ):
        decision = airlock.scan_bucket_a_airlock(payload, stage="publish")
        assert decision.allowed is True
        assert decision.receipt is None
        assert decision.stage == "publish"


# ---------------------------------------------------------------------------
# Airlock fail-closed edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [None, {}, [], (), set(), frozenset(), "", "   \t\n", b"", bytearray()],
)
def test_airlock_rejects_empty_and_none_payloads(payload: Any) -> None:
    decision = airlock.scan_bucket_a_airlock(payload, stage="publish")
    assert decision.allowed is False
    assert "empty_payload" in decision.codes
    assert decision.receipt is not None
    assert decision.receipt.rejected is True


@pytest.mark.parametrize(
    "payload",
    [_UnsupportedObject(), lambda x: x, types.SimpleNamespace(a=1)],
)
def test_airlock_rejects_unsupported_root_types(payload: Any) -> None:
    decision = airlock.scan_bucket_a_airlock(payload, stage="publish")
    assert decision.allowed is False
    assert "unsupported_payload_type" in decision.codes


def test_airlock_rejects_exploding_to_dict_without_leaking_error() -> None:
    decision = airlock.scan_bucket_a_airlock(_ExplodingToDictPayload(), stage="publish")
    assert decision.allowed is False
    assert "invalid_payload_serialization" in decision.codes
    assert decision.receipt is not None
    assert "SECRET_EXCEPTION_LEAK_TOKEN_999" not in decision.receipt.summary


@pytest.mark.parametrize("bad_stage", ["", "   ", None, 123])
def test_airlock_rejects_invalid_stage(bad_stage: Any) -> None:
    decision = airlock.scan_bucket_a_airlock({"ok": True}, stage=bad_stage)
    assert decision.allowed is False
    assert decision.stage == "invalid_stage"
    assert "invalid_stage" in decision.codes


@pytest.mark.parametrize(
    "payload",
    [
        math.nan,
        math.inf,
        -math.inf,
        {"score": math.nan},
        {"nested": [{"values": [1.0, math.inf]}]},
        (1, -math.inf),
        {math.nan},
    ],
)
def test_airlock_rejects_non_finite_numbers(payload: Any) -> None:
    decision = airlock.scan_bucket_a_airlock(payload, stage="publish")
    assert decision.allowed is False
    assert "non_finite_number" in decision.codes


@pytest.mark.parametrize(
    "payload",
    [
        {123: "val"},
        {"": "val"},
        {"   ": "val"},
        {"outer": {None: "val"}},
    ],
)
def test_airlock_rejects_invalid_metadata_keys(payload: Any) -> None:
    decision = airlock.scan_bucket_a_airlock(payload, stage="publish")
    assert decision.allowed is False
    assert "invalid_metadata_key" in decision.codes


def test_airlock_rejects_circular_references() -> None:
    cyclic_dict: dict[str, Any] = {"a": 1}
    cyclic_dict["self"] = cyclic_dict
    dec_dict = airlock.scan_bucket_a_airlock(cyclic_dict, stage="publish")
    assert dec_dict.allowed is False
    assert "circular_reference" in dec_dict.codes

    cyclic_list: list[Any] = [1]
    cyclic_list.append(cyclic_list)
    dec_list = airlock.scan_bucket_a_airlock(cyclic_list, stage="publish")
    assert dec_list.allowed is False
    assert "circular_reference" in dec_list.codes


def test_airlock_rejects_unsupported_nested_object() -> None:
    decision = airlock.scan_bucket_a_airlock({"meta": _UnsupportedObject()}, stage="publish")
    assert decision.allowed is False
    assert "unsupported_nested_type" in decision.codes


def test_assert_bucket_a_airlock_raises_on_invalid_payload() -> None:
    with pytest.raises(airlock.AirlockRejectedError) as exc_info:
        airlock.assert_bucket_a_airlock({"score": math.inf}, stage="publish")
    assert "non_finite_number" in exc_info.value.decision.codes
    assert exc_info.value.receipt.rejected is True


# ---------------------------------------------------------------------------
# Consent valid behavior
# ---------------------------------------------------------------------------


def test_consent_valid_all_local_repos_and_selected_peer_repos(tmp_path: Path) -> None:
    repo = tmp_path / "repo_a"
    repo.mkdir()
    global_cfg = tmp_path / "global_consent.json"

    consent.grant_repo_consent(
        repo,
        scope="all_local_repos",
        global_consent_path=global_cfg,
        persist_global=False,
    )
    ok, reason = consent.check_repo_consent(
        repo,
        operation="sync_patterns",
        global_consent_path=global_cfg,
    )
    assert (ok, reason) == (True, "consent_granted")
    consent.require_explicit_consent(
        repo,
        operation="sync_patterns",
        global_consent_path=global_cfg,
    )

    consent.grant_repo_consent(
        repo,
        scope="selected_peer_repos",
        allowed_peer_repos=("peer_ok",),
        global_consent_path=global_cfg,
        persist_global=False,
    )
    ok_peer, reason_peer = consent.check_repo_consent(
        repo,
        operation="sync_patterns",
        peer_repo="peer_ok",
        global_consent_path=global_cfg,
    )
    assert (ok_peer, reason_peer) == (True, "consent_granted")


# ---------------------------------------------------------------------------
# Consent fail-closed edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_op", ["", "   ", None, 42])
def test_consent_rejects_invalid_operation(tmp_path: Path, bad_op: Any) -> None:
    ok, reason = consent.check_repo_consent(tmp_path, operation=bad_op)
    assert (ok, reason) == (False, "invalid_operation")

    with pytest.raises(ConsentRequiredError):
        consent.require_explicit_consent(tmp_path, operation=bad_op)


@pytest.mark.parametrize("bad_path", ["", "   ", None, 42])
def test_consent_rejects_invalid_repo_path(bad_path: Any) -> None:
    ok, reason = consent.check_repo_consent(bad_path, operation="sync_patterns")
    assert (ok, reason) == (False, "invalid_repo_path")

    with pytest.raises(ConsentRequiredError):
        consent.require_explicit_consent(bad_path, operation="sync_patterns")


@pytest.mark.parametrize(
    "bad_record",
    [
        "not_a_record",
        ConsentRecord(consent_state="unknown", enabled=True, scope="all_local_repos", source="repo_config"),  # type: ignore[arg-type]
        ConsentRecord(consent_state="granted", enabled="yes", scope="all_local_repos", source="repo_config"),  # type: ignore[arg-type]
        ConsentRecord(consent_state="granted", enabled=True, scope="unknown_scope", source="repo_config"),  # type: ignore[arg-type]
        ConsentRecord(consent_state="granted", enabled=True, scope="   ", source="repo_config"),  # type: ignore[arg-type]
        ConsentRecord(consent_state="granted", enabled=True, scope="all_local_repos", source=""),
        ConsentRecord(
            consent_state="granted",
            enabled=True,
            scope="selected_peer_repos",
            allowed_peer_repos="peer_a",  # type: ignore[arg-type]
            source="repo_config",
        ),
        ConsentRecord(
            consent_state="granted",
            enabled=True,
            scope="selected_peer_repos",
            allowed_peer_repos=(),
            source="repo_config",
        ),
        ConsentRecord(
            consent_state="granted",
            enabled=True,
            scope="all_local_repos",
            decided_utc="not-a-timestamp",
            source="repo_config",
        ),
    ],
)
def test_consent_rejects_malformed_consent_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_record: Any,
) -> None:
    monkeypatch.setattr(consent, "load_consent_record", lambda *args, **kwargs: bad_record)
    ok, reason = consent.check_repo_consent(tmp_path, operation="sync_patterns")
    assert ok is False
    assert reason == "consent_invalid"


@pytest.mark.parametrize("bad_peer", [None, "", "   ", 123])
def test_consent_selected_peer_repos_rejects_missing_or_invalid_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_peer: Any,
) -> None:
    record = ConsentRecord(
        consent_state="granted",
        enabled=True,
        scope="selected_peer_repos",
        allowed_peer_repos=("peer_a",),
        source="repo_config",
    )
    monkeypatch.setattr(consent, "load_consent_record", lambda *args, **kwargs: record)
    ok, reason = consent.check_repo_consent(tmp_path, operation="sync_patterns", peer_repo=bad_peer)
    assert (ok, reason) == (False, "peer_not_allowed")


def test_consent_revoked_state_takes_precedence_over_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked_record = ConsentRecord(
        consent_state="revoked",  # type: ignore[arg-type]
        enabled=True,
        scope="all_local_repos",
        source="repo_config",
    )
    monkeypatch.setattr(consent, "load_consent_record", lambda *args, **kwargs: revoked_record)
    ok, reason = consent.check_repo_consent(tmp_path, operation="sync_patterns")
    assert (ok, reason) == (False, "consent_declined")


def test_consent_receipt_rejects_expired_revoked_and_invalid_timestamps(tmp_path: Path) -> None:
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    ok_exp, reason_exp = consent.check_repo_consent(
        tmp_path,
        operation="sync_patterns",
        consent_receipt={"expires_at": past},
    )
    assert (ok_exp, reason_exp) == (False, "consent_expired")

    ok_rev, reason_rev = consent.check_repo_consent(
        tmp_path,
        operation="sync_patterns",
        consent_receipt={"revoked_at": now},
    )
    assert (ok_rev, reason_rev) == (False, "consent_revoked")

    ok_bad_ts, reason_bad_ts = consent.check_repo_consent(
        tmp_path,
        operation="sync_patterns",
        consent_receipt={"expires_at": "2026-01-01T00:00:00"},  # naive timestamp
    )
    assert (ok_bad_ts, reason_bad_ts) == (False, "consent_invalid_timestamp")
