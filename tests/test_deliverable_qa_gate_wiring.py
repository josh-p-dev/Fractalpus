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

    qa_path = blocked_dir / "deliverable_qa_pre_render_receipt.json"
    assert qa_path.is_file()
    assert not (blocked_dir / "deliverable_qa_receipt.json").exists()
    qa_data = json.loads(qa_path.read_text(encoding="utf-8"))
    assert qa_data["ok"] is False
    assert qa_data["status"] == "fail"
    assert qa_data["phase"] == "pre_render"
    assert verify_receipt_signature(qa_data) is True

    # Passing path: clean grounded dialogue invokes render_fn with signed qa_receipt
    passing_dir = tmp_path / "passing_episode"
    passing_render_calls: list[dict[str, Any]] = []

    def _passing_render_spy(script_path: Path, out_dir: Path, **kwargs: Any) -> dict[str, Any]:
        passing_render_calls.append({"script_path": script_path, "out_dir": out_dir, **kwargs})
        (out_dir / "podcast.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVE")
        (out_dir / "synth_manifest.json").write_text(
            json.dumps({"missing_segments": 0, "silent_chapters": 0, "leaked_speaker_prefixes": 0}),
            encoding="utf-8",
        )
        final_qa = verify_deliverable_qa(
            kind="podcast_episode",
            artifact_path=out_dir,
            source_text=source_text,
            attested_sha256=hashlib.sha256(script_path.read_bytes()).hexdigest(),
            reviewer="spy_post_render",
            author="test_author",
            pre_render=False,
            deterministic_only=True,
        )
        write_deliverable_qa_receipt(final_qa, out_dir / "deliverable_qa_receipt.json")
        return {
            "ok": True,
            "voice_counts": {"af_heart": 2, "am_michael": 2},
            "deliverable_qa_receipt": final_qa.to_dict(),
        }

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


def test_finding1_and_2_no_self_validation_and_empty_prose_on_reject(tmp_path: Path) -> None:
    """Findings 1 & 2: LLM summary cannot self-validate claims; empty source fails closed; rejected prose is cleared."""
    def _hallucinating_client(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("tools"):
            # LLM investigation summary invents $777,000 and fractalpus/fake_mod.py
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "We saved $777,000 in fractalpus/fake_mod.py.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": (
                            "Like a busy kitchen, our update saved $777,000 by editing "
                            "fractalpus/fake_mod.py with zero downtime across the fleet."
                        ),
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }

    # Empty source_text + hallucinating LLM summary must fail closed AND clear prose to ""
    res = investigate_and_humanize(
        topic="Fleet update",
        source_text="",
        repo_root=tmp_path,
        client_fn=_hallucinating_client,
    )
    assert res["ok"] is False
    assert res["blocked"] is True
    assert res["prose"] == ""
    assert "FABRICATED_FILE_PATH_DETECTED" in res["deliverable_qa_errors"]
    assert "UNSUPPORTED_NUMERIC_CLAIM" in res["deliverable_qa_errors"]


def test_finding3_podcast_pipeline_toctou_single_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: render_episode reads script bytes ONCE so post-validation mutation cannot affect compile_cues."""
    script_path = tmp_path / "script.md"
    original_script = _make_script_text(ungrounded=False)
    script_path.write_bytes(original_script.encode("utf-8"))
    script_sha = hashlib.sha256(original_script.encode("utf-8")).hexdigest()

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

    compiled_inputs: list[str] = []
    real_compile = __import__("fractalpus.podcast.pipeline", fromlist=["compile_cues"]).compile_cues

    def _spy_compile(markdown_text: str, **kwargs: Any) -> dict[str, Any]:
        compiled_inputs.append(markdown_text)
        return real_compile(markdown_text, **kwargs)

    # Mutate script.md on disk right inside validate_deliverable_qa_receipt
    real_validate = __import__(
        "fractalpus.podcast.pipeline", fromlist=["validate_deliverable_qa_receipt"]
    ).validate_deliverable_qa_receipt

    def _mutating_validate(*args: Any, **kwargs: Any) -> tuple[bool, list[str]]:
        res = real_validate(*args, **kwargs)
        script_path.write_text("## MUTATED\n\n**Maya:** TAMPERED CONTENT!\n", encoding="utf-8")
        return res

    monkeypatch.setattr("fractalpus.podcast.pipeline.validate_deliverable_qa_receipt", _mutating_validate)
    monkeypatch.setattr("fractalpus.podcast.pipeline.compile_cues", _spy_compile)
    monkeypatch.setattr(
        "fractalpus.podcast.pipeline.run_kokoro_batch",
        lambda *a, **kw: {"ok": True, "chapters": [], "missing_segments": 0, "silent_chapters": 0},
    )

    render_episode(
        script_path,
        tmp_path / "out_toctou",
        min_minutes=1,
        output_format="wav",
        qa_receipt=valid_receipt,
        source_text=_make_podcast_source(),
    )
    assert len(compiled_inputs) == 1
    assert compiled_inputs[0] == original_script
    assert "TAMPERED CONTENT" not in compiled_inputs[0]


def test_finding4_and_5_source_grounding_binding_and_phase_separation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings 4 & 5: Missing source_path fails closed; source-free receipt cannot bypass grounding; phase separation."""
    script_path = tmp_path / "script.md"
    script_path.write_bytes(_make_script_text(ungrounded=False).encode("utf-8"))
    script_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()

    kokoro_calls: list[Any] = []
    monkeypatch.setattr(
        "fractalpus.podcast.pipeline.run_kokoro_batch",
        lambda *a, **kw: kokoro_calls.append(a) or {"ok": True, "chapters": []},
    )

    # 4a. Missing explicit source_path -> MISSING_SOURCE_PATH
    missing_src = tmp_path / "missing_source.md"
    qa_missing = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=script_path,
        source_path=missing_src,
        attested_sha256=script_sha,
        reviewer="qa_verifier",
        author="test_author",
        pre_render=True,
        deterministic_only=True,
    )
    assert qa_missing.ok is False
    assert "MISSING_SOURCE_PATH" in qa_missing.errors

    render_missing = render_episode(
        script_path,
        tmp_path / "out_missing_src",
        min_minutes=1,
        output_format="wav",
        source_path=missing_src,
    )
    assert render_missing["ok"] is False
    assert "MISSING_SOURCE_PATH" in render_missing["deliverable_qa_errors"]
    assert kokoro_calls == []

    # 4b. Source-free passing receipt CANNOT bypass grounding when source_text is present
    source_free_receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=script_path,
        source_text=None,
        attested_sha256=script_sha,
        reviewer="qa_verifier",
        author="test_author",
        pre_render=True,
        deterministic_only=True,
    )
    assert source_free_receipt.ok is True
    assert source_free_receipt.source_sha256 is None

    bypass_attempt = render_episode(
        script_path,
        tmp_path / "out_bypass",
        min_minutes=1,
        output_format="wav",
        qa_receipt=source_free_receipt,
        source_text=_make_podcast_source(),
    )
    assert bypass_attempt["ok"] is False
    assert "QA_RECEIPT_GROUNDING_MISSING" in bypass_attempt["deliverable_qa_errors"]
    assert kokoro_calls == []

    # 5. Pre-render receipt is written to deliverable_qa_pre_render_receipt.json, NOT deliverable_qa_receipt.json;
    #    a 'final' phase receipt is rejected at pre-render (QA_RECEIPT_PHASE_MISMATCH).
    wrong_phase = _signed_copy_with(source_free_receipt.to_dict(), phase="final")
    phase_res = render_episode(
        script_path,
        tmp_path / "out_wrong_phase",
        min_minutes=1,
        output_format="wav",
        qa_receipt=wrong_phase,
    )
    assert phase_res["ok"] is False
    assert "QA_RECEIPT_PHASE_MISMATCH" in phase_res["deliverable_qa_errors"]
    assert not (tmp_path / "out_wrong_phase" / "deliverable_qa_receipt.json").exists()


def test_finding6_numeric_punctuation_and_currency_magnitude(tmp_path: Path) -> None:
    """Finding 6: Trailing sentence punctuation matches; $58 does NOT match $58K or $58.99; $58K == $58,000."""
    source = "Release v5.2.0. Tracked in #3053. Latency is 420ms. Budget is $58K."

    # Exact claims with trailing punctuation + $58,000 equivalence -> PASS
    good_text = (
        "Release v5.2.0 shipped under #3053 with 420ms latency and a $58,000 budget cap "
        "verified end to end with zero regressions across the pipeline."
    )
    good_sha = hashlib.sha256(good_text.encode("utf-8")).hexdigest()
    good_qa = verify_deliverable_qa(
        kind="investigative_brief",
        artifact_path=tmp_path / "good.md",
        content_text=good_text,
        source_text=source,
        attested_sha256=good_sha,
        reviewer="qa_verifier",
        author="test_author",
        deterministic_only=True,
    )
    assert good_qa.ok is True, f"unexpected errors: {good_qa.errors}"

    # $58 must NOT match $58K -> FAIL
    bad_text = (
        "Release v5.2.0 shipped under #3053 with 420ms latency and only a $58 budget cap "
        "verified end to end with zero regressions across the pipeline."
    )
    bad_sha = hashlib.sha256(bad_text.encode("utf-8")).hexdigest()
    bad_qa = verify_deliverable_qa(
        kind="investigative_brief",
        artifact_path=tmp_path / "bad.md",
        content_text=bad_text,
        source_text=source,
        attested_sha256=bad_sha,
        reviewer="qa_verifier",
        author="test_author",
        deterministic_only=True,
    )
    assert bad_qa.ok is False
    assert "UNSUPPORTED_NUMERIC_CLAIM" in bad_qa.errors


def test_finding7_and_8_exact_utf8_bytes_and_short_humanizer_report(tmp_path: Path) -> None:
    """Findings 7 & 8: Exact UTF-8 bytes (no CRLF drift) and short humanizer_report translations pass."""
    # Finding 7: multiline output bytes match receipt content_sha256 exactly (no \r\n drift)
    out_file = tmp_path / "report.md"
    qa_file = tmp_path / "report_qa.json"
    source = "Line one.\nLine two."
    rc = _run_humanizer_cli(
        [
            "translate",
            "--text",
            source,
            "--deterministic",
            "--output",
            str(out_file),
            "--qa-receipt-out",
            str(qa_file),
            "--json",
        ]
    )
    assert rc == 0
    assert out_file.is_file()
    qa_data = json.loads(qa_file.read_text(encoding="utf-8"))
    assert hashlib.sha256(out_file.read_bytes()).hexdigest() == qa_data["content_sha256"]

    # Also verify investigative_engine writes exact LF bytes with no Windows CRLF translation
    inv_out = tmp_path / "inv_lf.md"
    inv_qa = tmp_path / "inv_lf_qa.json"
    lf_prose = (
        "Release v5.2.0 keeps the $58K budget tied to #3053.\n"
        "All verification checks passed cleanly with zero regressions across the pipeline."
    )
    inv_res = investigate_and_humanize(
        topic="Release v5.2.0",
        source_text="Release v5.2.0 keeps the $58K budget tied to #3053.",
        repo_root=tmp_path,
        client_fn=_make_llm_stub(lf_prose),
        output_path=inv_out,
        qa_receipt_path=inv_qa,
    )
    assert inv_res["ok"] is True
    assert inv_out.is_file()
    assert b"\r\n" not in inv_out.read_bytes()
    assert (
        hashlib.sha256(inv_out.read_bytes()).hexdigest()
        == inv_res["deliverable_qa_receipt"]["content_sha256"]
    )

    # Finding 8: short non-empty humanizer_report passes without hitting 80-char/15-word floor
    short_out = tmp_path / "short.md"
    short_qa = tmp_path / "short_qa.json"
    rc_short = _run_humanizer_cli(
        [
            "translate",
            "--text",
            "Short kitchen update.",
            "--deterministic",
            "--output",
            str(short_out),
            "--qa-receipt-out",
            str(short_qa),
            "--json",
        ]
    )
    assert rc_short == 0
    assert short_out.is_file()
