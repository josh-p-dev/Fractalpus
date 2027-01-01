"""Behavioral falsification tests for air-gap local-only telemetry wall."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.security.airgap_telemetry_wall import (
    DEFAULT_TELEMETRY_MODE,
    OPT_IN_CONSENTED_MODE,
    enforce_airgap_telemetry_wall,
)
from fractalpus.security.egress_redactor import enforce_airgap_telemetry_egress


def _synth_secret() -> str:
    return "sk-" + "projAirgapTestSecret9876543210"


def _synth_local_path() -> str:
    return ("C" + ":" + "\\") + ("U" + "sers") + "\\alice\\repo\\telemetry.json"


def test_default_local_only_blocks_outbound_dispatch() -> None:
    assert DEFAULT_TELEMETRY_MODE == "local_only"
    called: list[dict[str, Any]] = []
    decision = enforce_airgap_telemetry_wall(
        {"event_count": 42},
        transport=called.append,
    )
    assert decision.allowed is False
    assert decision.mode == "local_only"
    assert decision.sockets_opened == 0
    assert decision.dp_applied is False
    assert decision.scrubbed_payload is None
    assert called == []


def test_non_consented_and_unknown_modes_fail_closed() -> None:
    called: list[dict[str, Any]] = []
    for bad_mode in ("opt_out", "", None, "enabled", "telemetry_on"):
        decision = enforce_airgap_telemetry_wall(
            {"event_count": 10},
            mode=bad_mode,
            transport=called.append,
        )
        assert decision.allowed is False
        assert decision.sockets_opened == 0
        assert decision.dp_applied is False
        assert decision.scrubbed_payload is None
    assert called == []


def test_opt_in_consented_blocks_secrets_and_local_paths_without_echoing() -> None:
    secret = _synth_secret()
    local_path = _synth_local_path()
    called: list[dict[str, Any]] = []

    secret_decision = enforce_airgap_telemetry_wall(
        {"event_count": 12, "note": f"token={secret}"},
        mode=OPT_IN_CONSENTED_MODE,
        transport=called.append,
    )
    assert secret_decision.allowed is False
    assert secret_decision.sockets_opened == 0
    assert secret_decision.scrubbed_payload is None
    assert secret_decision.reason == "bucket_a_redaction_blocked"
    assert len(secret_decision.redaction_hits) >= 1
    assert secret not in json.dumps(secret_decision.to_dict())

    path_decision = enforce_airgap_telemetry_wall(
        {"event_count": 12, local_path: 1},
        mode=OPT_IN_CONSENTED_MODE,
        transport=called.append,
    )
    assert path_decision.allowed is False
    assert path_decision.sockets_opened == 0
    assert path_decision.scrubbed_payload is None
    assert path_decision.reason == "bucket_a_redaction_blocked"
    assert len(path_decision.redaction_hits) >= 1
    assert local_path not in json.dumps(path_decision.to_dict())
    assert called == []


def test_opt_in_consented_applies_deterministic_dp_bucketing() -> None:
    payload = {
        "service": "cli",
        "ok": True,
        "counts": {
            "runs": 17,
            "errors": 0,
            "nested": [3, 29],
        },
    }
    sent: list[dict[str, Any]] = []
    first = enforce_airgap_telemetry_wall(
        payload,
        mode=OPT_IN_CONSENTED_MODE,
        dp_seed="seed-alpha",
        bucket_size=5,
        transport=sent.append,
    )
    second = enforce_airgap_telemetry_wall(
        payload,
        mode=OPT_IN_CONSENTED_MODE,
        dp_seed="seed-alpha",
        bucket_size=5,
    )

    assert first.allowed is True
    assert first.dp_applied is True
    assert first.sockets_opened == 0
    assert first.scrubbed_payload is not None
    assert first.scrubbed_payload == second.scrubbed_payload
    assert len(sent) == 1
    assert sent[0] == first.scrubbed_payload
    assert first.scrubbed_payload["service"] == "cli"
    assert first.scrubbed_payload["ok"] is True

    counts = first.scrubbed_payload["counts"]
    assert counts["runs"] >= 0 and counts["runs"] % 5 == 0
    assert counts["errors"] >= 0 and counts["errors"] % 5 == 0
    assert all(val >= 0 and val % 5 == 0 for val in counts["nested"])


def test_egress_redactor_wired_entrypoint_end_to_end() -> None:
    blocked = enforce_airgap_telemetry_egress({"runs": 5})
    assert blocked.allowed is False
    assert blocked.sockets_opened == 0

    allowed = enforce_airgap_telemetry_egress(
        {"runs": 22},
        mode=OPT_IN_CONSENTED_MODE,
        dp_seed="wired-seed",
        bucket_size=5,
    )
    assert allowed.allowed is True
    assert allowed.dp_applied is True
    assert allowed.scrubbed_payload is not None
    assert allowed.scrubbed_payload["runs"] >= 0
    assert allowed.scrubbed_payload["runs"] % 5 == 0
