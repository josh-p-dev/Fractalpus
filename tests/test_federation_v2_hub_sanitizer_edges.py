"""Edge-case behavioral tests for Federation v2 hub & sanitizer fail-closed hardening."""

from __future__ import annotations

import math
from pathlib import Path
from types import MappingProxyType

import pytest

from fractalpus.federation_v2.cross_repo_compounding_hub import (
    DEPOT_PROTOCOL_VERSION,
    HUB_SCHEMA_VERSION,
    SMARTSCRIPT_V2_FORMAT,
    CompoundingPack,
    CrossRepoCompoundingHub,
    SmartScriptV2Capsule,
    compute_dynamic_concurrency,
    sanitize_and_redact_payload,
)
from fractalpus.federation_v2.sanitizer import sanitize_item
from fractalpus.federation_v2.types import BucketAViolationError, IntegrityError


def _synthetic_win_path() -> str:
    return "C:\\" + "Users\\" + "alice\\workspace\\demo"


def _synthetic_secret() -> str:
    return "s" + "k-" + "syntheticedgevalue1234567890"


def _base_pack_dict() -> dict:
    return {
        "schema_version": HUB_SCHEMA_VERSION,
        "depot_version": DEPOT_PROTOCOL_VERSION,
        "pack_id": "pack-edge0001",
        "kind": "scar",
        "name": "edge-scar",
        "summary": "Valid summary",
        "payload": {"note": "clean"},
        "source_repo_hash": "a" * 64,
        "published_at": "2026-12-31T00:00:00Z",
        "tags": ["edge"],
        "redaction_summary": {"secrets": 1},
        "content_digest": "b" * 64,
        "signature": "sha256:" + "c" * 64,
    }


def _base_capsule_dict() -> dict:
    return {
        "schema_version": HUB_SCHEMA_VERSION,
        "capsule_format": SMARTSCRIPT_V2_FORMAT,
        "capsule_id": "cap-edge0001",
        "capsule_kind": SMARTSCRIPT_V2_FORMAT,
        "name": "edge-capsule",
        "summary": "Valid summary",
        "payload": {"steps": []},
        "source_repo_hash": "a" * 64,
        "published_at": "2026-12-31T00:00:00Z",
        "tags": ["edge"],
        "redaction_summary": {"local_paths": 0},
        "content_digest": "b" * 64,
        "signature": "sha256:" + "c" * 64,
    }


class TestMalformedPayloads:
    def test_pack_from_dict_rejects_non_dict_and_missing_fields(self) -> None:
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]
        data = _base_pack_dict()
        del data["pack_id"]
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(data)

    @pytest.mark.parametrize("bad_value", [True, False, 123, ["x"], None, "   "])
    def test_pack_from_dict_rejects_invalid_required_strings(self, bad_value: object) -> None:
        data = _base_pack_dict()
        data["name"] = bad_value
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(data)

    def test_pack_from_dict_rejects_non_string_tags(self) -> None:
        data = _base_pack_dict()
        data["tags"] = ["ok", 42]
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(data)

    def test_capsule_from_dict_rejects_invalid_types(self) -> None:
        data = _base_capsule_dict()
        data["summary"] = 99
        with pytest.raises(IntegrityError):
            SmartScriptV2Capsule.from_dict(data)
        data = _base_capsule_dict()
        data["tags"] = "not-a-list"
        with pytest.raises(IntegrityError):
            SmartScriptV2Capsule.from_dict(data)

    def test_publish_pack_rejects_non_mapping_and_bad_types(self, tmp_path: Path) -> None:
        hub = CrossRepoCompoundingHub(tmp_path / "hub")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(IntegrityError):
            hub.publish_pack(repo, "not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(IntegrityError):
            hub.publish_pack(repo, {"kind": True, "name": "x", "payload": {}})
        with pytest.raises(IntegrityError):
            hub.publish_pack(repo, {"kind": "scar", "name": "x", "summary": 1, "payload": {}})
        with pytest.raises(IntegrityError):
            hub.publish_pack(repo, {"kind": "scar", "name": "x", "payload": {}, "tags": [True]})


class TestTenantIdValidation:
    @pytest.mark.parametrize("bad_repo_id", ["", "   ", "\t\n", True, 42])
    def test_enroll_repo_rejects_empty_whitespace_or_non_string_repo_id(
        self, tmp_path: Path, bad_repo_id: object
    ) -> None:
        hub = CrossRepoCompoundingHub(tmp_path / "hub")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(IntegrityError):
            hub.enroll_repo(repo, repo_id=bad_repo_id)  # type: ignore[arg-type]

    def test_enroll_repo_accepts_valid_repo_id_and_default_none(self, tmp_path: Path) -> None:
        hub = CrossRepoCompoundingHub(tmp_path / "hub")
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        entry_a = hub.enroll_repo(repo_a, repo_id="tenant-alpha")
        entry_b = hub.enroll_repo(repo_b, repo_id=None)
        assert entry_a["repo_id"] == "tenant-alpha"
        assert entry_b["repo_id"] == entry_b["repo_hash"][:12]


class TestSanitizerEdgeCases:
    def test_sanitize_item_scans_nested_mapping_proxy_and_frozenset(self) -> None:
        secret = _synthetic_secret()
        win_path = _synthetic_win_path()
        nested = MappingProxyType({"items": frozenset({secret, win_path})})
        report = sanitize_item(nested)
        assert not report.passed
        codes = {v.code for v in report.violations}
        assert "secret_sk_token" in codes
        assert "windows_path" in codes
        for v in report.violations:
            assert secret not in v.detail
            assert win_path not in v.detail

    def test_sanitize_and_redact_payload_redacts_set_and_frozenset_and_bytes(self) -> None:
        secret = _synthetic_secret()
        win_path = _synthetic_win_path()
        payload = {
            "s": {secret},
            "fs": frozenset({win_path}),
            "b": secret.encode("utf-8"),
            "n": 42,
            "flag": False,
            "empty": None,
        }
        cleaned, counts = sanitize_and_redact_payload(payload, redact=True)
        assert cleaned["s"] == ["[REDACTED_SECRET]"]
        assert cleaned["fs"] == ["[REDACTED_LOCAL_PATH]"]
        assert cleaned["b"] == "[REDACTED_SECRET]"
        assert cleaned["n"] == 42
        assert cleaned["flag"] is False
        assert cleaned["empty"] is None
        assert counts["secrets"] >= 2
        assert counts["local_paths"] >= 1

    def test_sanitize_and_redact_payload_strict_mode_never_leaks_raw_value(self) -> None:
        secret = _synthetic_secret()
        with pytest.raises(BucketAViolationError) as exc_info:
            sanitize_and_redact_payload({"note": secret}, redact=False)
        for v in exc_info.value.violations:
            assert secret not in v.detail

    def test_sanitize_item_accepts_empty_and_scalar_inputs(self) -> None:
        for val in ("", {}, [], (), set(), frozenset(), None, 0, True, 3.5):
            report = sanitize_item(val)
            assert report.passed


class TestNonFiniteMetricsAndConcurrency:
    @pytest.mark.parametrize("bad_count", [True, False, -1, 1.5, math.nan, math.inf, -math.inf, "1"])
    def test_pack_from_dict_rejects_bad_redaction_summary_counts(self, bad_count: object) -> None:
        data = _base_pack_dict()
        data["redaction_summary"] = {"secrets": bad_count}
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(data)

    @pytest.mark.parametrize("bad_metric", [math.nan, math.inf, -math.inf])
    def test_pack_and_publish_reject_non_finite_payload_metrics(
        self, tmp_path: Path, bad_metric: float
    ) -> None:
        data = _base_pack_dict()
        data["payload"] = {"metrics": {"latency_ms": bad_metric}}
        with pytest.raises(IntegrityError):
            CompoundingPack.from_dict(data)

        hub = CrossRepoCompoundingHub(tmp_path / "hub")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(IntegrityError):
            hub.publish_pack(
                repo,
                {"kind": "heuristic", "name": "non-finite", "payload": {"score": bad_metric}},
            )

    def test_compute_dynamic_concurrency_ignores_bool_requested(self) -> None:
        res_true = compute_dynamic_concurrency(requested=True)  # type: ignore[arg-type]
        res_false = compute_dynamic_concurrency(requested=False)  # type: ignore[arg-type]
        assert res_true["policy"] == "os_headroom_adaptive"
        assert res_false["policy"] == "os_headroom_adaptive"
        assert res_true["effective_concurrency"] >= 1
        assert res_false["effective_concurrency"] >= 1
