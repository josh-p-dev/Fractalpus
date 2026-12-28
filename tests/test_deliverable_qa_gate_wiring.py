"""Fail-closed behavioral tests for DeliverableQAReceiptV1 wiring (#3220, #3223)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.humanizer_cmd import COMMAND_SPEC as HUMANIZER_SPEC
from fractalpus.humanizer.investigative_engine import investigate_and_humanize
from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast
from fractalpus.podcast.pipeline import render_episode
from fractalpus.quality.deliverable_qa_gate import (
    _canonical_receipt_digest,
    verify_deliverable_qa,
    verify_receipt_signature,
    write_deliverable_qa_receipt,
)


def _signed_copy_with(base: dict[str, Any], **updates: Any) -> dict[str, Any]:
    """Return a copy of a receipt dict with updated fields and a fresh valid signature."""
    payload = dict(base)
    payload.update(updates)
    payload["receipt_sha256"] = _canonical_receipt_digest(payload)
    return payload


def _make_podcast_source() -> str:
    return (
        "## Bounty Architecture Update\n\n"
        "- The program budget is $58K in verified payout capacity.\n"
        "- Release v5.2.0 shipped the new fail-closed receipt verification contract.\n"
        "- Tracking reference #3053 links the original audit findings to the fix.\n"
    )


def _make_script_text(*, ungrounded: bool = False) -> str:
    if ungrounded:
        body = (
            "**Maya:** Looking at release v5.2.0 and the $58K budget tied to #3053, "
            "it was fine for weeks before anything broke, and people started chasing 58K bounties.\n\n"
            "**Leo:** Checking the actual baseline on $58K and v5.2.0 keeps us honest "
            "about what changed in #3053 rather than relying on vague impressions."
        )
    else:
        body = (
            "**Maya:** Release v5.2.0 keeps the $58K payout budget explicitly tied to #3053 "
            "so every verification step can trace directly back to the source notes.\n\n"
            "**Leo:** Separating receipt checks from synthesis means v5.2.0 never renders "
            "ungrounded claims about the $58K budget referenced in #3053."
        )
    return f"## Bounty Architecture Update\n\n{body}\n"


def _make_llm_stub(dialogue: str) -> Any:
    def _client(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("tools"):
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Grounded summary covering $58K, v5.2.0, and #3053.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        return {
            "choices": [{"message": {"role": "assistant", "content": dialogue}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 40},
        }

    return _client


def _run_humanizer_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    HUMANIZER_SPEC.register_parser(subparsers)
    args = parser.parse_args(["humanizer", *argv])
    return int(args.func(args))


def test_longform_podcast_portal_blocks_kokoro_before_synthesis(tmp_path: Path) -> None:
    """#3220: Un-grounded dialogue blocks render_fn BEFORE synthesis; grounded dialogue passes."""
    source_text = _make_podcast_source()

    # Blocked path: hallucinated timeline + currency-to-count distortion
    blocked_dir = tmp_path / "blocked_episode"
    blocked_render_calls: list[dict[str, Any]] = []

    def _blocked_render_spy(script_path: Path, out_dir: Path, **kwargs: Any) -> dict[str, Any]:
        blocked_render_calls.append({"script_path": script_path, "out_dir": out_dir, **kwargs})
        return {"ok": True, "voice_counts": {"af_heart": 2, "am_michael": 2}}

    bad_dialogue = (
        "**Maya:** Looking at release v5.2.0 and the $58K budget tied to #3053, "
        "it was fine for weeks before anything broke, and teams filed 58K bounties.\n\n"
        "**Leo:** Checking the actual baseline on $58K and v5.2.0 keeps us grounded "
        "about the scope documented under #3053."
    )
    blocked_receipt = produce_longform_podcast(
        topic="Bounty Architecture Update",
        out_dir=blocked_dir,
        source_text=source_text,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        wpm=40,
        render=True,
        deterministic=False,
        client_fn=_make_llm_stub(bad_dialogue),
        render_fn=_blocked_render_spy,
    )

    assert blocked_receipt["ok"] is False
    assert blocked_receipt["deliverable_qa_pre_render_ok"] is False
    assert blocked_render_calls == []

    qa_path = blocked_dir / "deliverable_qa_receipt.json"
    assert qa_path.is_file()
    qa_data = json.loads(qa_path.read_text(encoding="utf-8"))
    assert qa_data["ok"] is False
    assert qa_data["status"] == "fail"
    assert verify_receipt_signature(qa_data) is True

    # Passing path: clean grounded dialogue invokes render_fn with signed qa_receipt
    passing_dir = tmp_path / "passing_episode"
    passing_render_calls: list[dict[str, Any]] = []

    def _passing_render_spy(script_path: Path, out_dir: Path, **kwargs: Any) -> dict[str, Any]:
        passing_render_calls.append({"script_path": script_path, "out_dir": out_dir, **kwargs})
        return {"ok": True, "voice_counts": {"af_heart": 2, "am_michael": 2}}

    good_dialogue = (
        "**Maya:** Release v5.2.0 keeps the $58K payout budget explicitly tied to #3053 "
        "so every verification check traces directly back to the provided source notes. "
        "Engineers can inspect the raw receipt before anything moves downstream.\n\n"
        "**Leo:** Separating pre-render verification from audio synthesis means v5.2.0 "
        "enforces factual grounding on the $58K budget referenced in #3053 before spending "
        "GPU time on narration, while keeping the script straightforward to audit."
    )
    passing_receipt = produce_longform_podcast(
        topic="Bounty Architecture Update",
        out_dir=passing_dir,
        source_text=source_text,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        wpm=40,
        render=True,
        deterministic=False,
        client_fn=_make_llm_stub(good_dialogue),
        render_fn=_passing_render_spy,
    )

    assert passing_receipt["deliverable_qa_pre_render_ok"] is True
    pre_qa = passing_receipt["deliverable_qa_receipt"]
    assert pre_qa["ok"] is True
    assert pre_qa["status"] == "pass"
    assert verify_receipt_signature(pre_qa) is True
    assert len(passing_render_calls) == 1
    assert passing_render_calls[0].get("qa_receipt") is not None


def test_podcast_pipeline_blocks_kokoro_before_synthesis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3220: render_episode rejects every invalid receipt mode before Kokoro runs."""
    script_path = tmp_path / "script.md"
    script_path.write_text(_make_script_text(ungrounded=False), encoding="utf-8")
    script_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()

    kokoro_calls: list[dict[str, Any]] = []

    def _kokoro_spy(cue_path: Path, out_dir: Path, **kwargs: Any) -> dict[str, Any]:
        kokoro_calls.append({"cue_path": cue_path, "out_dir": out_dir, **kwargs})
        return {
            "ok": True,
            "chapters": [],
            "missing_segments": 0,
            "silent_chapters": 0,
            "voice_counts": {"af_heart": 1, "am_michael": 1},
        }

    monkeypatch.setattr("fractalpus.podcast.pipeline.run_kokoro_batch", _kokoro_spy)

    valid_receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=script_path,
        source_text=_make_podcast_source(),
        attested_sha256=script_sha,
        reviewer="qa_verifier",
        author="test_author",
        pre_render=True,
        deterministic_only=True,
    )
    assert valid_receipt.ok is True
    valid_dict = valid_receipt.to_dict()

    # 1. Tampered signature
    tampered = dict(valid_dict)
    tampered["receipt_sha256"] = "0" * 64

    # 2. Stale timestamp
    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    stale = _signed_copy_with(valid_dict, timestamp_utc=stale_ts)

    # 3. Content-mismatched SHA-256
    mismatch = _signed_copy_with(valid_dict, content_sha256="f" * 64)

    # 4. Failing receipt
    failing = _signed_copy_with(
        valid_dict,
        ok=False,
        status="fail",
        errors=["HALLUCINATED_TIMELINE_FABRICATION"],
    )

    # 5. Wrong kind
    wrong_kind = _signed_copy_with(valid_dict, kind="investigative_brief")

    # 6. Corrupt JSON file
    corrupt_path = tmp_path / "corrupt_qa.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")

    # 7. Missing receipt path
    missing_path = tmp_path / "does_not_exist_qa.json"

    cases: list[tuple[str, dict[str, Any], str]] = [
        ("tampered", {"qa_receipt": tampered}, "INVALID_QA_RECEIPT_SIGNATURE"),
        ("stale", {"qa_receipt": stale}, "STALE_QA_RECEIPT"),
        ("mismatch", {"qa_receipt": mismatch}, "QA_RECEIPT_CONTENT_MISMATCH"),
        ("failing", {"qa_receipt": failing}, "QA_RECEIPT_FAILED"),
        ("wrong_kind", {"qa_receipt": wrong_kind}, "QA_RECEIPT_KIND_MISMATCH"),
        ("corrupt_path", {"qa_receipt_path": corrupt_path}, "CORRUPT_QA_RECEIPT"),
        ("missing_path", {"qa_receipt_path": missing_path}, "MISSING_QA_RECEIPT"),
    ]

    for label, kwargs, expected_error in cases:
        kokoro_calls.clear()
        case_out = tmp_path / f"out_{label}"
        result = render_episode(
            script_path,
            case_out,
            min_minutes=1,
            output_format="wav",
            **kwargs,
        )
        assert result["ok"] is False, f"expected blocked for {label}"
        assert expected_error in result["deliverable_qa_errors"], f"missing {expected_error} for {label}"
        assert kokoro_calls == [], f"kokoro must not run for {label}"
        podcast_receipt_file = case_out / "podcast_receipt.json"
        assert podcast_receipt_file.is_file()
        persisted = json.loads(podcast_receipt_file.read_text(encoding="utf-8"))
        assert persisted["ok"] is False

    # Passing case: fresh valid signed receipt invokes Kokoro exactly once
    kokoro_calls.clear()
    pass_out = tmp_path / "out_pass"
    render_episode(
        script_path,
        pass_out,
        min_minutes=1,
        output_format="wav",
        qa_receipt=valid_receipt,
    )
    assert len(kokoro_calls) == 1


def test_investigative_engine_blocks_brief_emission(tmp_path: Path) -> None:
    """#3223: investigate_and_humanize blocks fabricated paths and unsupported numeric claims."""
    real_file = tmp_path / "fractalpus" / "real_mod.py"
    real_file.parent.mkdir(parents=True, exist_ok=True)
    real_file.write_text('"""Real module used for grounding tests."""\nVALUE = 1\n', encoding="utf-8")

    source_text = (
        "Release v5.2.0 shipped under #3053 with a $58K budget cap and 12/12 checks passing. "
        "Status is MERGED."
    )

    # Case A: fabricated repo file path
    out_a = tmp_path / "out_a" / "brief.md"
    qa_a = tmp_path / "out_a" / "qa.json"
    prose_a = (
        "Like a tight restaurant kitchen, release v5.2.0 under #3053 keeps the $58K budget "
        "and 12/12 checks passing (MERGED). We inspected fractalpus/nonexistent/ghost_module.py "
        "to confirm the shutdown sequence stayed clean."
    )
    res_a = investigate_and_humanize(
        topic="Release v5.2.0",
        source_text=source_text,
        repo_root=tmp_path,
        client_fn=_make_llm_stub(prose_a),
        output_path=out_a,
        qa_receipt_path=qa_a,
    )
    assert res_a["ok"] is False
    assert res_a["deliverable_qa_ok"] is False
    assert res_a["deliverable_qa_status"] == "fail"
    assert res_a["blocked"] is True
    assert "FABRICATED_FILE_PATH_DETECTED" in res_a["deliverable_qa_errors"]
    assert any(
        span.get("span") == "fractalpus/nonexistent/ghost_module.py"
        for span in res_a["offending_spans"]
    )
    assert not out_a.exists()
    assert qa_a.is_file()
    qa_a_json = json.loads(qa_a.read_text(encoding="utf-8"))
    assert verify_receipt_signature(qa_a_json) is True
    assert qa_a_json["status"] == "fail"

    # Case B: unsupported numeric/metric claims ($999,000 and 420ms)
    out_b = tmp_path / "out_b" / "brief.md"
    qa_b = tmp_path / "out_b" / "qa.json"
    prose_b = (
        "Like a tight restaurant kitchen, release v5.2.0 under #3053 keeps the $58K budget "
        "and 12/12 checks passing (MERGED), saving $999,000 and running in 420ms."
    )
    res_b = investigate_and_humanize(
        topic="Release v5.2.0",
        source_text=source_text,
        repo_root=tmp_path,
        client_fn=_make_llm_stub(prose_b),
        output_path=out_b,
        qa_receipt_path=qa_b,
    )
    assert res_b["ok"] is False
    assert res_b["blocked"] is True
    assert "UNSUPPORTED_NUMERIC_CLAIM" in res_b["deliverable_qa_errors"]
    offending_tokens = {str(span.get("span")) for span in res_b["offending_spans"]}
    assert "$999,000" in offending_tokens
    assert "420ms" in offending_tokens
    assert not out_b.exists()
    assert qa_b.is_file()
    assert json.loads(qa_b.read_text(encoding="utf-8"))["status"] == "fail"

    # Case C: grounded brief referencing only real file and source metrics
    out_c = tmp_path / "out_c" / "brief.md"
    qa_c = tmp_path / "out_c" / "qa.json"
    prose_c = (
        "Like a tight restaurant kitchen, release v5.2.0 under #3053 keeps the $58K budget "
        "and 12/12 checks passing (MERGED). Verification inspected fractalpus/real_mod.py "
        "directly and confirmed zero ungrounded additions."
    )
    res_c = investigate_and_humanize(
        topic="Release v5.2.0",
        source_text=source_text,
        repo_root=tmp_path,
        client_fn=_make_llm_stub(prose_c),
        output_path=out_c,
        qa_receipt_path=qa_c,
    )
    assert res_c["ok"] is True
    assert res_c["deliverable_qa_ok"] is True
    assert res_c["deliverable_qa_status"] == "pass"
    assert res_c["blocked"] is False
    assert verify_receipt_signature(res_c["deliverable_qa_receipt"]) is True
    assert out_c.is_file()
    assert qa_c.is_file()


def test_humanizer_cmd_blocks_markdown_html_emission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3223: CLI investigate & translate refuse writing --output on QA failure."""
    source_text = (
        "Release v5.2.0 shipped under #3053 with a $58K budget cap and 12/12 checks passing. "
        "Status is MERGED."
    )

    # 1. investigate with tampered/failing receipt -> exit 1, no --output, --qa-receipt-out written
    inv_bad_out = tmp_path / "inv_bad.md"
    inv_bad_qa = tmp_path / "inv_bad_qa.json"
    tampered_receipt = {
        "schema_version": "DeliverableQAReceiptV1",
        "kind": "investigative_brief",
        "ok": False,
        "status": "fail",
        "artifact_path": str(inv_bad_out),
        "content_path": str(inv_bad_out),
        "content_sha256": "a" * 64,
        "grounding_provenance": "deterministic_fallback",
        "checks": {"factual_grounding": {"offending_spans": []}},
        "errors": ["FABRICATED_FILE_PATH_DETECTED"],
        "warnings": [],
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "receipt_sha256": "0" * 64,
    }
    monkeypatch.setattr(
        "fractalpus.commands.humanizer_cmd.run_investigative_humanizer_portal",
        lambda **kwargs: {
            "prose": "Ungrounded prose citing a missing file.",
            "deliverable_qa_receipt": tampered_receipt,
            "offending_spans": [{"kind": "fabricated_file_path", "span": "fractalpus/ghost.py"}],
        },
    )
    rc_inv_bad = _run_humanizer_cli(
        [
            "investigate",
            "--topic",
            "Release v5.2.0",
            "--text",
            source_text,
            "--repo-root",
            str(tmp_path),
            "--output",
            str(inv_bad_out),
            "--qa-receipt-out",
            str(inv_bad_qa),
            "--json",
        ]
    )
    assert rc_inv_bad == 1
    assert not inv_bad_out.exists()
    assert inv_bad_qa.is_file()

    # 2. investigate clean grounded deterministic run -> exit 0, both files written
    monkeypatch.undo()
    inv_good_out = tmp_path / "inv_good.md"
    inv_good_qa = tmp_path / "inv_good_qa.json"
    rc_inv_good = _run_humanizer_cli(
        [
            "investigate",
            "--topic",
            "Release v5.2.0",
            "--text",
            source_text,
            "--repo-root",
            str(tmp_path),
            "--deterministic",
            "--output",
            str(inv_good_out),
            "--qa-receipt-out",
            str(inv_good_qa),
            "--json",
        ]
    )
    assert rc_inv_good == 0
    assert inv_good_out.is_file()
    assert inv_good_qa.is_file()
    inv_good_qa_json = json.loads(inv_good_qa.read_text(encoding="utf-8"))
    assert inv_good_qa_json["status"] == "pass"
    assert verify_receipt_signature(inv_good_qa_json) is True

    # 3. translate injecting unsupported $999,000 -> exit 1, no --output, --qa-receipt-out fail
    trans_bad_out = tmp_path / "trans_bad.md"
    trans_bad_qa = tmp_path / "trans_bad_qa.json"
    monkeypatch.setattr(
        "fractalpus.commands.humanizer_cmd.run_ops_pack_skill",
        lambda *args, **kwargs: {
            "translated_text": (
                "Like a busy kitchen, release v5.2.0 under #3053 keeps the $58K budget "
                "and 12/12 checks passing, somehow saving $999,000 overnight."
            )
        },
    )
    rc_trans_bad = _run_humanizer_cli(
        [
            "translate",
            "--text",
            source_text,
            "--deterministic",
            "--output",
            str(trans_bad_out),
            "--qa-receipt-out",
            str(trans_bad_qa),
            "--json",
        ]
    )
    assert rc_trans_bad == 1
    assert not trans_bad_out.exists()
    assert trans_bad_qa.is_file()
    trans_bad_qa_json = json.loads(trans_bad_qa.read_text(encoding="utf-8"))
    assert trans_bad_qa_json["status"] == "fail"
    assert "UNSUPPORTED_NUMERIC_CLAIM" in trans_bad_qa_json["errors"]

    # 4. translate clean grounded deterministic run -> exit 0, both files written
    monkeypatch.undo()
    trans_good_out = tmp_path / "trans_good.md"
    trans_good_qa = tmp_path / "trans_good_qa.json"
    rc_trans_good = _run_humanizer_cli(
        [
            "translate",
            "--text",
            source_text,
            "--deterministic",
            "--output",
            str(trans_good_out),
            "--qa-receipt-out",
            str(trans_good_qa),
            "--json",
        ]
    )
    assert rc_trans_good == 0
    assert trans_good_out.is_file()
    assert trans_good_qa.is_file()


def test_humanizer_cmd_does_not_double_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3223: cmd_humanizer investigate validates the engine receipt instead of double-gating."""
    verify_calls: list[dict[str, Any]] = []

    def _spy_verify(**kwargs: Any) -> Any:
        verify_calls.append(kwargs)
        raise AssertionError("humanizer_cmd must not call verify_deliverable_qa on investigate")

    monkeypatch.setattr("fractalpus.commands.humanizer_cmd.verify_deliverable_qa", _spy_verify)

    out_path = tmp_path / "brief.md"
    qa_path = tmp_path / "brief_qa.json"
    source_text = (
        "Release v5.2.0 shipped under #3053 with a $58K budget cap and 12/12 checks passing. "
        "Status is MERGED."
    )
    rc = _run_humanizer_cli(
        [
            "investigate",
            "--topic",
            "Release v5.2.0",
            "--text",
            source_text,
            "--repo-root",
            str(tmp_path),
            "--deterministic",
            "--output",
            str(out_path),
            "--qa-receipt-out",
            str(qa_path),
            "--json",
        ]
    )
    assert rc == 0
    assert verify_calls == []
    assert out_path.is_file()
    assert qa_path.is_file()


def test_env_var_cannot_disable_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bypass env vars cannot disable verify_deliverable_qa or render_episode."""
    for env_name in (
        "FRACTALPUS_SKIP_DELIVERABLE_QA",
        "FRACTALPUS_DISABLE_QA_GATE",
        "DELIVERABLE_QA_BYPASS",
        "SKIP_QA_GATE",
    ):
        monkeypatch.setenv(env_name, "1")

    script_path = tmp_path / "ungrounded.md"
    script_path.write_text(_make_script_text(ungrounded=True), encoding="utf-8")
    script_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()

    receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=script_path,
        source_text=_make_podcast_source(),
        attested_sha256=script_sha,
        reviewer="qa_verifier",
        author="test_author",
        pre_render=True,
        deterministic_only=True,
    )
    assert receipt.ok is False
    assert receipt.status == "fail"
    assert "HALLUCINATED_TIMELINE_FABRICATION" in receipt.errors
    assert "CURRENCY_TO_COUNT_DISTORTION" in receipt.errors

    bad_receipt_path = tmp_path / "bad_qa.json"
    write_deliverable_qa_receipt(receipt, bad_receipt_path)

    kokoro_calls: list[Any] = []
    monkeypatch.setattr(
        "fractalpus.podcast.pipeline.run_kokoro_batch",
        lambda *args, **kwargs: kokoro_calls.append(args),
    )

    render_res = render_episode(
        script_path,
        tmp_path / "out",
        min_minutes=1,
        output_format="wav",
        qa_receipt_path=bad_receipt_path,
    )
    assert render_res["ok"] is False
    assert "QA_RECEIPT_FAILED" in render_res["deliverable_qa_errors"]
    assert kokoro_calls == []
