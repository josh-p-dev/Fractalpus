"""Cellular CLI command: ``fractalpus humanizer`` (composable jargon translator)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec


def _read_input_text(args: argparse.Namespace, *, allow_implicit_stdin: bool = True) -> str:
    inline = getattr(args, "text", None)
    if inline is not None:
        return str(inline)
    input_path = getattr(args, "input", None)
    if input_path == "-":
        return sys.stdin.read()
    if input_path:
        return Path(input_path).read_text(encoding="utf-8")
    if allow_implicit_stdin and not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _emit(payload: dict[str, Any], *, as_json: bool, plain_key: str | None = None) -> None:
    if as_json or not plain_key or plain_key not in payload:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(str(payload[plain_key]))


def _write_qa_receipt_if_requested(
    qa_receipt: Any,
    qa_receipt_out: str | None,
) -> None:
    if not qa_receipt_out:
        return
    out_path = Path(qa_receipt_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if qa_receipt is None:
        return
    if hasattr(qa_receipt, "receipt_sha256") and hasattr(qa_receipt, "to_dict"):
        from fractalpus.quality.deliverable_qa_gate import write_deliverable_qa_receipt

        write_deliverable_qa_receipt(qa_receipt, out_path)
    elif isinstance(qa_receipt, dict):
        out_path.write_text(
            json.dumps(qa_receipt, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _emit_qa_blocked(
    result: dict[str, Any],
    qa_errors: list[str] | tuple[str, ...],
    offending_spans: list[dict[str, Any]],
    qa_receipt_dict: dict[str, Any] | None,
    *,
    as_json: bool,
) -> int:
    err_list = list(qa_errors)
    # Build rejection payload from an explicit diagnostic allowlist so rejected
    # prose/translation/dialogue never leaks through CLI stdout or stderr.
    payload: dict[str, Any] = {
        "ok": False,
        "blocked": True,
        "deliverable_qa_ok": False,
        "deliverable_qa_status": "fail",
        "deliverable_qa_errors": err_list,
        "offending_spans": list(offending_spans),
        "deliverable_qa_receipt": qa_receipt_dict,
        "error": f"deliverable_qa_blocked: {', '.join(err_list)}",
    }
    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if as_json:
        print(rendered)
    else:
        print(rendered, file=sys.stderr)
    return 1


def _write_output_if_requested(content: str, output_path: str | None) -> None:
    if not output_path:
        return
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(content.encode("utf-8"))


def _gate_humanizer_report(
    result: dict[str, Any],
    *,
    emitted_text: str,
    source_text: str,
    output_path: str | None,
    qa_receipt_out: str | None,
    as_json: bool,
    plain_key: str,
) -> int:
    from fractalpus.quality.deliverable_qa_gate import (
        validate_deliverable_qa_receipt,
        verify_deliverable_qa,
    )

    out_sha256 = hashlib.sha256(emitted_text.encode("utf-8")).hexdigest()
    qa_receipt = verify_deliverable_qa(
        kind="humanizer_report",
        artifact_path=Path(output_path) if output_path else Path("humanizer_report.md"),
        content_text=emitted_text,
        source_text=source_text,
        repo_root=Path.cwd(),
        attested_sha256=out_sha256,
        reviewer="humanizer_cmd_qa_gate",
        author="humanizer_cmd",
        deterministic_only=True,
    )
    qa_ok, qa_errors = validate_deliverable_qa_receipt(
        qa_receipt,
        expected_content_sha256=out_sha256,
        expected_kind="humanizer_report",
    )
    merged_qa_errors = list(dict.fromkeys([*qa_receipt.errors, *qa_errors]))
    _write_qa_receipt_if_requested(qa_receipt, qa_receipt_out)
    qa_dict = qa_receipt.to_dict()
    offending_spans = list(
        (qa_dict.get("checks") or {}).get("factual_grounding", {}).get("offending_spans") or []
    )
    result.update(
        {
            "ok": qa_ok,
            "deliverable_qa_ok": qa_ok,
            "deliverable_qa_status": qa_receipt.status,
            "deliverable_qa_errors": merged_qa_errors,
            "offending_spans": offending_spans,
            "deliverable_qa_receipt": qa_dict,
        }
    )
    if not qa_ok:
        return _emit_qa_blocked(result, merged_qa_errors, offending_spans, qa_dict, as_json=as_json)
    _write_output_if_requested(emitted_text, output_path)
    _emit(result, as_json=as_json, plain_key=plain_key)
    return 0


def cmd_humanizer(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "humanizer_cmd", None) or "score"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "score":
        from fractalpus.humanizer.bridge import score_text

        text = _read_input_text(args)
        result = score_text(text)
        _emit(result, as_json=True)
        return 0

    if subcmd == "translate":
        from fractalpus.smartscripts.ops_pack import run_ops_pack_skill

        text = _read_input_text(args)
        result = run_ops_pack_skill(
            "humanize-briefing",
            text=text,
            metaphor=str(getattr(args, "metaphor", "kitchen") or "kitchen"),
            style=str(getattr(args, "style", "warm_banter") or "warm_banter"),
            as_dialogue=False,
            deterministic=bool(getattr(args, "deterministic", False)),
        )
        return _gate_humanizer_report(
            result,
            emitted_text=str(result.get("translated_text") or ""),
            source_text=text,
            output_path=getattr(args, "output", None),
            qa_receipt_out=getattr(args, "qa_receipt_out", None),
            as_json=as_json,
            plain_key="translated_text",
        )

    if subcmd == "metaphor":
        from fractalpus.humanizer.bridge import get_metaphor_pack

        result = get_metaphor_pack(
            str(getattr(args, "metaphor", "kitchen") or "kitchen"),
            deterministic=bool(getattr(args, "deterministic", False)),
        )
        _emit(result, as_json=True)
        return 0

    if subcmd == "dialogue":
        from fractalpus.smartscripts.ops_pack import run_ops_pack_skill

        text = _read_input_text(args)
        raw_hosts = str(getattr(args, "hosts", "Maya,Leo") or "Maya,Leo")
        hosts = tuple(h.strip() for h in raw_hosts.split(",") if h.strip()) or ("Maya", "Leo")
        result = run_ops_pack_skill(
            "humanize-briefing",
            text=text,
            hosts=hosts,
            metaphor=str(getattr(args, "metaphor", "kitchen") or "kitchen"),
            as_dialogue=True,
            deterministic=bool(getattr(args, "deterministic", False)),
        )
        return _gate_humanizer_report(
            result,
            emitted_text=str(result.get("markdown") or ""),
            source_text=text,
            output_path=getattr(args, "output", None),
            qa_receipt_out=getattr(args, "qa_receipt_out", None),
            as_json=as_json,
            plain_key="markdown",
        )

    if subcmd == "investigate":
        from fractalpus.quality.deliverable_qa_gate import validate_deliverable_qa_receipt
        from fractalpus.smartscripts.humanizer_portal_pack import (
            run_investigative_humanizer_portal,
        )

        text = _read_input_text(args, allow_implicit_stdin=False)
        output_path = getattr(args, "output", None)
        qa_receipt_out = getattr(args, "qa_receipt_out", None)
        result = run_investigative_humanizer_portal(
            topic=str(getattr(args, "topic", "") or "engineering update"),
            source_text=text,
            repo_root=str(getattr(args, "repo_root", ".") or "."),
            metaphor=getattr(args, "metaphor", None),
            audience=str(getattr(args, "audience", "exhausted_founder") or "exhausted_founder"),
            deterministic=bool(getattr(args, "deterministic", False)),
        )
        prose = str(result.get("prose") or "")
        prose_sha256 = hashlib.sha256(prose.encode("utf-8")).hexdigest()
        qa_receipt = result.get("deliverable_qa_receipt")
        qa_ok, qa_errors = validate_deliverable_qa_receipt(
            qa_receipt,
            expected_content_sha256=prose_sha256,
            expected_kind="investigative_brief",
        )
        if isinstance(qa_receipt, dict):
            _write_qa_receipt_if_requested(qa_receipt, qa_receipt_out)
        elif qa_receipt_out:
            _write_qa_receipt_if_requested(
                {"ok": False, "status": "fail", "errors": list(qa_errors)},
                qa_receipt_out,
            )
        qa_dict = qa_receipt if isinstance(qa_receipt, dict) else None
        raw_receipt_errors = qa_dict.get("errors") if qa_dict else None
        merged_qa_errors = list(
            dict.fromkeys(
                [
                    *(raw_receipt_errors if isinstance(raw_receipt_errors, list) else []),
                    *qa_errors,
                ]
            )
        )
        offending_spans = list(
            ((qa_dict or {}).get("checks") or {}).get("factual_grounding", {}).get("offending_spans")
            or result.get("offending_spans")
            or []
        )
        if not qa_ok:
            return _emit_qa_blocked(result, merged_qa_errors, offending_spans, qa_dict, as_json=as_json)
        _write_output_if_requested(prose, output_path)
        _emit(result, as_json=as_json, plain_key="prose")
        return 0

    if subcmd == "audit-slop":
        from fractalpus.humanizer.anti_slop_prose_gate import audit_prose_slop

        text = _read_input_text(args)
        result = audit_prose_slop(
            text,
            strict_zero=bool(getattr(args, "strict_zero", False)),
        )
        _emit(result, as_json=True)
        return 0 if result.get("ok") else 1

    print(json.dumps({"error": f"Unknown humanizer subcommand: {subcmd}"}), file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_hum = subparsers.add_parser(
        "humanizer",
        help="Translate engineering jargon into plain human language (Blood-first, Unix-pipeable).",
    )
    hum_sub = p_hum.add_subparsers(dest="humanizer_cmd")

    p_score = hum_sub.add_parser("score", help="Score jargon density and readability.")
    p_score.add_argument("--input", default=None, help="Input file path or '-' for stdin.")
    p_score.add_argument("--text", default=None, help="Inline text to score.")
    p_score.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_score.set_defaults(func=cmd_humanizer)

    p_trans = hum_sub.add_parser("translate", help="Translate technical text using a metaphor pack.")
    p_trans.add_argument("--input", default=None, help="Input file path or '-' for stdin.")
    p_trans.add_argument("--text", default=None, help="Inline text to translate.")
    p_trans.add_argument(
        "--metaphor",
        choices=("kitchen", "pit_crew", "organism"),
        default="kitchen",
        help="Metaphor pack to use.",
    )
    p_trans.add_argument(
        "--style",
        choices=("warm_banter", "executive_plain"),
        default="warm_banter",
        help="Voice style for translated output.",
    )
    p_trans.add_argument("--deterministic", action="store_true", help="Force Blood S0 / deterministic stdlib only.")
    p_trans.add_argument("--output", default=None, help="Optional path to write gated translated text.")
    p_trans.add_argument("--qa-receipt-out", dest="qa_receipt_out", default=None, help="Optional path to write DeliverableQAReceiptV1 JSON.")
    p_trans.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_trans.set_defaults(func=cmd_humanizer)

    p_meta = hum_sub.add_parser("metaphor", help="Inspect a metaphor pack glossary.")
    p_meta.add_argument(
        "--metaphor",
        choices=("kitchen", "pit_crew", "organism"),
        default="kitchen",
        help="Metaphor pack to inspect.",
    )
    p_meta.add_argument("--deterministic", action="store_true", help="Force Blood S0 / deterministic stdlib only.")
    p_meta.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_meta.set_defaults(func=cmd_humanizer)

    p_dial = hum_sub.add_parser("dialogue", help="Generate a two-host conversational script.")
    p_dial.add_argument("--input", default=None, help="Input file path or '-' for stdin.")
    p_dial.add_argument("--text", default=None, help="Inline text to turn into dialogue.")
    p_dial.add_argument("--hosts", default="Maya,Leo", help="Comma-separated host names.")
    p_dial.add_argument(
        "--metaphor",
        choices=("kitchen", "pit_crew", "organism"),
        default="kitchen",
        help="Metaphor pack to use.",
    )
    p_dial.add_argument("--deterministic", action="store_true", help="Force Blood S0 / deterministic stdlib only.")
    p_dial.add_argument("--output", default=None, help="Optional path to write gated dialogue markdown.")
    p_dial.add_argument("--qa-receipt-out", dest="qa_receipt_out", default=None, help="Optional path to write DeliverableQAReceiptV1 JSON.")
    p_dial.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dial.set_defaults(func=cmd_humanizer)

    p_inv = hum_sub.add_parser(
        "investigate",
        help="Run the standalone 5-stage Sovereign Investigative Humanizer outside Antigravity.",
    )
    p_inv.add_argument("--topic", required=True, help="Topic or headline to investigate and humanize.")
    p_inv.add_argument("--input", default=None, help="Input file path or '-' for stdin.")
    p_inv.add_argument("--text", default=None, help="Inline source notes.")
    p_inv.add_argument("--repo-root", default=".", help="Repository root for read-only investigation.")
    p_inv.add_argument(
        "--metaphor",
        choices=("kitchen", "pit_crew", "organism"),
        default=None,
        help="Optional extensible metaphor pack.",
    )
    p_inv.add_argument(
        "--audience",
        choices=("exhausted_founder", "downstream_dev", "executive"),
        default="exhausted_founder",
        help="Target audience fatigue profile.",
    )
    p_inv.add_argument("--deterministic", action="store_true", help="Force Blood S0 / deterministic stdlib only.")
    p_inv.add_argument("--output", default=None, help="Optional path to write gated investigative prose.")
    p_inv.add_argument("--qa-receipt-out", dest="qa_receipt_out", default=None, help="Optional path to write DeliverableQAReceiptV1 JSON.")
    p_inv.add_argument("--json", action="store_true", help="Emit full InvestigativeHumanizeReceipt JSON.")
    p_inv.set_defaults(func=cmd_humanizer)

    p_slop = hum_sub.add_parser(
        "audit-slop",
        help="Audit prose or podcast scripts for AI slop clichés, sycophancy, metaphor reuse, and leaks.",
    )
    p_slop.add_argument("--input", default=None, help="Input file path or '-' for stdin.")
    p_slop.add_argument("--text", default=None, help="Inline text to audit.")
    p_slop.add_argument("--strict-zero", action="store_true", help="Enforce zero tolerance for slop findings.")
    p_slop.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_slop.set_defaults(func=cmd_humanizer)

    p_hum.set_defaults(func=cmd_humanizer)
    return p_hum


COMMAND_SPEC = CommandSpec(
    name="humanizer",
    help="Translate engineering jargon into plain human language (Blood-first, Unix-pipeable).",
    register_parser=register_parser,
    handler=cmd_humanizer,
    group="ops",
)
