"""Behavioral & live wiring tests for MG13 bus_cells integration.

Verifies real default-ON invocation of ``fractalpus.multimodal_qa`` (via
``done_honesty_cell``) and ``fractalpus.tablets_federated`` (via
``specialist_capsule_cell`` and ``federated_tablet_and_qa_cell``), plus
AST subpackage wiring coverage confirming zero unwired subpackages.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fractalpus.bus_cells import done_honesty_cell, specialist_capsule_cell
from fractalpus.bus_cells.federated_tablet_and_qa_cell import (
    hydrate_federated_tablet_packs,
    validate_done_multimodal_qa_artifacts,
)
from fractalpus.federation_consent import record_consent_decision
from fractalpus.organ_probes.subpackage_wiring_coverage import audit_subpackage_wiring
from fractalpus.tablets_federated import (
    DEFAULT_TABLETS_SUBDIR,
    TabletKeyring,
    TabletTrustPolicy,
    export_signed_tablet,
    get_curated_tablet,
    list_curated_packs,
    sign_tablet_capsule,
)
import org_bus


def _write_valid_html(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<!doctype html>\n"
        "<html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>QA Probe</title>"
        "<style>body{color:#111111;background:#ffffff;font-family:sans-serif;}</style>"
        "</head><body><main><h1>OK</h1><p>Accessible contrast sample.</p></main></body></html>\n",
        encoding="utf-8",
    )
    return path


def _make_done_payload(
    tmp_path: Path,
    extra: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("abc1234\n1 file changed, 1 insertion(+)\n1 passed\nexit code 0\n", encoding="utf-8")
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": "test-cid-mg13",
        "parent_conversation_id": "parent-cid-mg13",
        "slot": "mg13-slot",
        "level": "L3",
        "role": "builder",
        "model": "test-model",
        "status": "completed",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-27T12:00:00Z",
        "verification": {
            "command": "pytest -q",
            "exit_code": 0,
            "tests_passed": 1,
            "tests_failed": 0,
        },
        "gh_issue_updated": True,
    }
    if extra:
        payload.update(extra)
    done_path = tmp_path / "DONE.json"
    done_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return done_path, payload


def _grant_consent(repo_root: Path, global_consent: Path) -> None:
    record_consent_decision(
        repo_root,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
        actor="test-user",
    )


def test_done_honesty_cell_multimodal_qa_absent_is_clean_noop(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    done_path, payload = _make_done_payload(tmp_path)

    res = org_bus.assess_done_honesty(done_path, payload)
    mmqa = res["honesty_score"]["multimodal_qa"]

    assert mmqa["status"] == "absent"
    assert mmqa["checked"] == 0
    assert mmqa["errors"] == []
    assert mmqa["warnings"] == []


def test_done_honesty_cell_invokes_real_multimodal_qa_on_html_artifact(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    html_path = _write_valid_html(tmp_path / "reports" / "sample.html")
    done_path, payload = _make_done_payload(
        tmp_path,
        extra={
            "multimodal_qa": {
                "visual_path": str(html_path),
                "provenance": "synthetic_render",
            }
        },
    )

    report = org_bus.validate_done_sentinel(done_path, strict=False)
    mmqa = report["honesty_score"]["multimodal_qa"]

    assert report["valid"] is True
    assert mmqa["status"] == "PASS"
    assert mmqa["checked"] == 1
    assert mmqa["passed"] is True
    assert mmqa["decision"] == "act"
    assert mmqa["errors"] == []
    assert len(mmqa["artifacts"]) == 1
    assert mmqa["artifacts"][0]["visual"]["asset_type"] == "html"
    assert mmqa["artifacts"][0]["visual"]["status"] == "PASS"


def test_done_honesty_cell_missing_optional_media_is_fail_open(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    done_path, payload = _make_done_payload(
        tmp_path,
        extra={
            "qa_artifacts": [
                {"path": "docs/nonexistent_optional.png", "provenance": "repo_static_asset"}
            ]
        },
    )

    res = done_honesty_cell.assess_done_honesty(done_path, payload)
    mmqa = res["honesty_score"]["multimodal_qa"]

    assert mmqa["status"] == "missing_optional"
    assert mmqa["checked"] == 0
    assert mmqa["errors"] == []
    assert any("missing_optional_visual" in w for w in mmqa["warnings"])


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"visual_path": "screen.cul-capture.png", "provenance": "synthetic_render"},
        {"visual_path": "notes.html", "provenance": "disallowed_webcam_feed"},
    ],
)
def test_done_honesty_cell_fails_closed_on_privacy_and_provenance_violations(
    tmp_path: Path,
    bad_spec: dict[str, str],
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    done_path, _ = _make_done_payload(tmp_path, extra={"multimodal_qa": bad_spec})

    report = org_bus.validate_done_sentinel(done_path, strict=False)
    mmqa = report["honesty_score"]["multimodal_qa"]

    assert report["valid"] is False
    assert mmqa["status"] == "HOLD"
    assert mmqa["passed"] is False
    assert mmqa["errors"]
    assert report["errors"]


def test_direct_multimodal_qa_helper_matches_expected_contract(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    html_path = _write_valid_html(tmp_path / "ui.html")
    done_path, payload = _make_done_payload(
        tmp_path,
        extra={"visual_path": str(html_path), "capture_provenance": "repo_static_asset"},
    )

    res = validate_done_multimodal_qa_artifacts(
        done_path,
        payload,
        repo_root=tmp_path,
        emit_ledger=False,
    )
    assert res["status"] == "PASS"
    assert res["checked"] == 1
    assert res["artifacts"][0]["provenance"] == "repo_static_asset"


def test_specialist_capsule_cell_no_tablet_store_is_clean_noop(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    cs_res = specialist_capsule_cell._resolve_cartridge_and_squad_overlays(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        role="builder",
        tags=("video",),
    )

    assert cs_res["instructions"] == ""
    assert cs_res["federated_tablets_overlay"] is None


def test_hydrate_tablets_respects_consent_gate_fail_closed(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    fed_dir = ops_dir / "federation"
    tablets_dir = fed_dir / DEFAULT_TABLETS_SUBDIR
    tablets_dir.mkdir(parents=True, exist_ok=True)
    global_consent = tmp_path / "global_consent.json"

    res = hydrate_federated_tablet_packs(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        global_consent_path=global_consent,
        record_ledger=False,
    )

    assert res["status"] == "blocked"
    assert res["checked"] == 0
    assert res["admitted"] == []
    assert res["instructions"] == ""
    assert res["available_curated_packs"] == list(list_curated_packs())


def test_specialist_capsule_cell_rejects_unsigned_tablet_fail_closed(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    fed_dir = ops_dir / "federation"
    tablets_dir = fed_dir / DEFAULT_TABLETS_SUBDIR
    tablets_dir.mkdir(parents=True, exist_ok=True)
    global_consent = tmp_path / "global_consent.json"
    _grant_consent(tmp_path, global_consent)

    # Drop an unsigned/malformed JSON capsule into the store.
    (tablets_dir / "unsigned.json").write_text(
        json.dumps({"capsule_kind": "domain_pack_c5_arrival_tablet", "tablet": {}}),
        encoding="utf-8",
    )

    cs_res = specialist_capsule_cell._resolve_cartridge_and_squad_overlays(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        role="builder",
    )

    overlay = cs_res["federated_tablets_overlay"]
    assert cs_res["instructions"] == ""
    assert overlay is not None
    assert overlay["status"] == "rejected"
    assert overlay["admitted_count"] == 0
    assert overlay["rejected_count"] == 1


def test_hydrate_tablets_admits_signed_curated_and_rejects_tampered(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    fed_dir = ops_dir / "federation"
    global_consent = tmp_path / "global_consent.json"
    _grant_consent(tmp_path, global_consent)

    pack_name = list_curated_packs()[0]
    tablet = get_curated_tablet(pack_name)
    keyring = TabletKeyring(hmac_keys={"k-main": b"super-secret-signing-key-32bytes"})
    policy = TabletTrustPolicy(trusted_key_ids=("k-main",), require_signature=True)
    capsule = sign_tablet_capsule(tablet, keyring, "k-main")

    exp = export_signed_tablet(
        tmp_path,
        capsule,
        trust_policy=policy,
        keyring=keyring,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        provenance="synthetic_test",
        record_ledger=False,
    )
    assert exp.status == "EXPORTED"

    # Also drop a tampered capsule alongside the valid signed one.
    tampered = capsule.to_dict()
    tampered["publisher_id"] = "evil-actor"
    tampered_path = fed_dir / DEFAULT_TABLETS_SUBDIR / ("0" * 64 + ".json")
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")

    res = hydrate_federated_tablet_packs(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        trust_policy=policy,
        keyring=keyring,
        global_consent_path=global_consent,
        now_utc="2026-12-27T12:00:00Z",
        record_ledger=False,
    )

    assert res["status"] == "hydrated"
    assert res["checked"] == 2
    assert len(res["admitted"]) == 1
    assert res["admitted"][0]["domain_pack"] == pack_name
    assert len(res["rejected"]) == 1
    assert f"[FederatedTablet:{pack_name}]" in res["instructions"]
    assert res["overlay_id"] == f"tablets:{pack_name}"


def test_build_selection_receipt_without_overlay_succeeds() -> None:
    receipt = specialist_capsule_cell.build_selection_receipt(
        card={"level": "l3", "role": "builder", "model": "test-model"},
        overlay={"federated_tablets_overlay": {"packs": ["video_ffmpeg_webgpu"]}},
    )
    assert receipt["overlay_id"] == "tablets:video_ffmpeg_webgpu"

    bare = specialist_capsule_cell.build_selection_receipt(
        card={"level": "l3", "role": "builder", "model": "test-model"},
        overlay={},
    )
    assert bare["overlay_id"] == ""


def test_specialist_capsule_cell_hydrates_signed_tablet_via_env_keyring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    fed_dir = ops_dir / "federation"
    global_consent = tmp_path / "global_consent.json"
    _grant_consent(tmp_path, global_consent)

    pack_name = list_curated_packs()[0]
    tablet = get_curated_tablet(pack_name)
    secret_env = "FRACTALPUS_TEST_MG13_HMAC_KEY"
    secret_val = "runtime-env-signing-key-32-bytes"
    monkeypatch.setenv(secret_env, secret_val)

    keyring = TabletKeyring(hmac_keys={"k-runtime": secret_val.encode("utf-8")})
    policy = TabletTrustPolicy(trusted_key_ids=("k-runtime",), require_signature=True)
    capsule = sign_tablet_capsule(tablet, keyring, "k-runtime")

    exp = export_signed_tablet(
        tmp_path,
        capsule,
        trust_policy=policy,
        keyring=keyring,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        provenance="synthetic_test",
        record_ledger=False,
    )
    assert exp.status == "EXPORTED"

    # Configure runtime trust_policy.json referencing env var name (zero inline secret).
    (fed_dir / "trust_policy.json").write_text(
        json.dumps(
            {
                "trusted_key_ids": ["k-runtime"],
                "require_signature": True,
                "hmac_key_envs": {"k-runtime": secret_env},
            }
        ),
        encoding="utf-8",
    )

    cs_res = specialist_capsule_cell._resolve_cartridge_and_squad_overlays(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        role="builder",
    )

    assert f"[FederatedTablet:{pack_name}]" in cs_res["instructions"]
    assert cs_res["overlay_id"] == f"tablets:{pack_name}"
    assert cs_res["federated_tablets_overlay"]["status"] == "hydrated"
    assert cs_res["federated_tablets_overlay"]["admitted_count"] == 1
    assert cs_res["federated_tablets_overlay"]["rejected_count"] == 0


@pytest.mark.parametrize(
    "bad_extra",
    [
        {"multimodal_qa": {"artifacts": {"path": "a.html"}}},
        {"qa_artifacts": [{}]},
        {"visual_path": "docs/nonexistent.html", "capture_provenance": ""},
        {"multimodal_qa": {"visual_path": "docs/nonexistent.html", "provenance": ""}},
    ],
)
def test_done_honesty_cell_fails_closed_on_malformed_and_empty_provenance(
    tmp_path: Path,
    bad_extra: dict[str, Any],
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    done_path, _ = _make_done_payload(tmp_path, extra=bad_extra)

    report = org_bus.validate_done_sentinel(done_path, strict=False)
    mmqa = report["honesty_score"]["multimodal_qa"]

    assert report["valid"] is False
    assert mmqa["status"] == "HOLD"
    assert mmqa["passed"] is False
    assert mmqa["errors"]
    assert report["errors"]


def test_ledger_suppression_honored_and_rejections_have_zero_crash_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    def _read_ledger_events() -> list[dict[str, Any]]:
        if not ledger_path.is_file():
            return []
        return [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # 1. emit_ledger=False writes zero capability_ledger.jsonl events even on validation failure.
    done_path, bad_payload = _make_done_payload(
        tmp_path,
        extra={"qa_artifacts": [{}]},
    )
    res_suppressed = validate_done_multimodal_qa_artifacts(
        done_path,
        bad_payload,
        repo_root=tmp_path,
        emit_ledger=False,
    )
    assert res_suppressed["status"] == "HOLD"
    assert _read_ledger_events() == []

    # 2. emit_ledger=True records real JSONL event with crash_count=0 and caller provenance.
    res_emitted = validate_done_multimodal_qa_artifacts(
        done_path,
        bad_payload,
        repo_root=tmp_path,
        emit_ledger=True,
        ledger_provenance="synthetic_test",
    )
    assert res_emitted["status"] == "HOLD"
    events = _read_ledger_events()
    mmqa_events = [
        ev for ev in events
        if "federated_tablet_and_qa_cell" in str(ev.get("capability_id") or ev.get("organ_id") or "")
    ]
    assert mmqa_events
    assert all(ev.get("provenance") == "synthetic_test" for ev in mmqa_events)
    effects = [
        ev.get("decision_effect") or (ev.get("detail") or {}).get("decision_effect")
        for ev in mmqa_events
    ]
    effects = [eff for eff in effects if isinstance(eff, dict)]
    assert effects
    assert all(eff.get("crash_count") == 0 for eff in effects)

    # 3. record_ledger=False writes zero additional capability_ledger.jsonl events on tablet hydration.
    before_count = len(_read_ledger_events())
    fed_dir = ops_dir / "federation"
    tablets_dir = fed_dir / DEFAULT_TABLETS_SUBDIR
    tablets_dir.mkdir(parents=True, exist_ok=True)
    global_consent = tmp_path / "global_consent.json"
    _grant_consent(tmp_path, global_consent)
    (tablets_dir / "bad.json").write_text("{}", encoding="utf-8")

    tab_res = hydrate_federated_tablet_packs(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        global_consent_path=global_consent,
        record_ledger=False,
    )
    assert tab_res["status"] == "rejected"
    assert len(_read_ledger_events()) == before_count


def test_live_repo_subpackage_wiring_has_zero_unwired() -> None:
    report = audit_subpackage_wiring(REPO_ROOT)

    assert report["unit_only_unwired"] == []
    assert report["cli_only_shelfware"] == []
    for pkg in ("multimodal_qa", "tablets_federated"):
        assert pkg in report["wired_in_default_loop"]
        entry = report["subpackages"][pkg]
        assert entry["classification"] == "WIRED_IN_DEFAULT_LOOP"
        assert any("federated_tablet_and_qa_cell" in c for c in entry["runtime_callers"])
