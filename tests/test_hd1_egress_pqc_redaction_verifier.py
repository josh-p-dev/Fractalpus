"""Behavioral tests for HD-1 Bucket-A egress redaction completeness & SHA-384 attestation."""

from __future__ import annotations

import json

from fractalpus.security import egress_redactor
from fractalpus.security.egress_pqc_redaction_verifier import (
    EgressRedactionAttestation,
    verify_egress_redaction_completeness,
)

# Construct synthetic sensitive fixtures via concatenation (Bucket-A public hygiene).
_SYNTH_WIN_PATH = "C:" + "\\U" + "sers" + "\\alice" + "\\secret.txt"
_SYNTH_POSIX_PATH = "/" + "h" + "ome" + "/alice" + "/.env"
_SYNTH_SK_TOKEN = "sk" + "-proj1234567890abcdef"
_SYNTH_PEM_BLOCK = (
    "-----BEGIN " + "PRIVATE KEY-----\n"
    + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n"
    + "-----END " + "PRIVATE KEY-----"
)
_FIXED_TS = "2027-01-01T00:00:00+00:00"


def test_clean_text_and_nested_mapping_emit_deterministic_sha384() -> None:
    text_payload = f"path={_SYNTH_WIN_PATH} token={_SYNTH_SK_TOKEN}"
    att1 = verify_egress_redaction_completeness(text_payload, attested_at_utc=_FIXED_TS)
    att2 = egress_redactor.verify_egress_redaction_completeness(
        text_payload, attested_at_utc=_FIXED_TS
    )

    assert isinstance(att1, EgressRedactionAttestation)
    assert att1.passed is True
    assert att1.payload_kind == "text"
    assert att1.fail_closed_triggered is False
    assert att1.residual_hits == []
    assert len(att1.sha384_digest) == 96
    assert len(att1.redacted_sha384) == 96
    assert att1.to_dict() == att2.to_dict()
    assert _SYNTH_WIN_PATH not in json.dumps(att1.to_dict())
    assert _SYNTH_SK_TOKEN not in json.dumps(att1.to_dict())

    nested = {
        "user_file": _SYNTH_POSIX_PATH,
        "items": [_SYNTH_SK_TOKEN, {"note": "ok", "count": 2}],
        "tuple_vals": (_SYNTH_WIN_PATH, True),
    }
    m1 = verify_egress_redaction_completeness(nested, attested_at_utc=_FIXED_TS)
    m2 = verify_egress_redaction_completeness(nested, attested_at_utc=_FIXED_TS)
    assert m1.passed is True
    assert m1.payload_kind == "mapping"
    assert m1.sha384_digest == m2.sha384_digest
    assert m1.redacted_sha384 == m2.redacted_sha384


def test_already_redacted_residual_leaks_fail_closed_without_echo() -> None:
    for payload in (_SYNTH_WIN_PATH, _SYNTH_POSIX_PATH, _SYNTH_SK_TOKEN, _SYNTH_PEM_BLOCK):
        att = verify_egress_redaction_completeness(
            payload, already_redacted=True, attested_at_utc=_FIXED_TS
        )
        assert att.passed is False
        assert att.fail_closed_triggered is True
        assert len(att.residual_hits) >= 1
        serialized = json.dumps(att.to_dict())
        assert payload not in serialized


def test_incomplete_custom_scrubber_and_scrubber_exception_fail_closed() -> None:
    def leaky_scrubber(val: object) -> object:
        return val

    att = verify_egress_redaction_completeness(
        {"leak": _SYNTH_SK_TOKEN},
        custom_scrubber=leaky_scrubber,
        attested_at_utc=_FIXED_TS,
    )
    assert att.passed is False
    assert att.fail_closed_triggered is True
    assert _SYNTH_SK_TOKEN not in json.dumps(att.to_dict())

    def exploding_scrubber(_val: object) -> object:
        raise RuntimeError(_SYNTH_SK_TOKEN)

    err_att = verify_egress_redaction_completeness(
        "hello",
        custom_scrubber=exploding_scrubber,
        attested_at_utc=_FIXED_TS,
    )
    assert err_att.passed is False
    assert err_att.fail_closed_triggered is True
    assert err_att.residual_hits[0]["rule_id"] == "custom_scrubber_exception"
    assert _SYNTH_SK_TOKEN not in json.dumps(err_att.to_dict())


def test_invalid_and_unserializable_inputs_fail_closed() -> None:
    for bad_payload in (b"raw-bytes", {"a", "b"}, object(), {1: "non-string-key"}):
        att = verify_egress_redaction_completeness(bad_payload, attested_at_utc=_FIXED_TS)
        assert att.passed is False
        assert att.fail_closed_triggered is True
        assert att.residual_hits[0]["rule_id"] == "invalid_payload_type"
