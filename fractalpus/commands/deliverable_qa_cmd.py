"""Cellular CLI command: ``fractalpus deliverable-qa``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.quality.deliverable_qa_gate import (
    SUPPORTED_DELIVERABLE_KINDS,
    verify_deliverable_qa,
    verify_receipt_signature,
    write_deliverable_qa_receipt,
)


def cmd_deliverable_qa(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "deliverable_qa_cmd", None)

    if subcmd == "verify":
        receipt = verify_deliverable_qa(
            kind=str(getattr(args, "kind")),
            artifact_path=str(getattr(args, "artifact")),
            source_path=getattr(args, "source", None),
            gh_receipt_path=getattr(args, "gh_receipt", None),
            readback_attestation_path=getattr(args, "readback_attestation", None),
            attested_sha256=getattr(args, "attested_sha256", None),
            reviewer=getattr(args, "reviewer", None),
            audio_path=getattr(args, "audio", None),
            synth_manifest_path=getattr(args, "synth_manifest", None),
            deterministic_only=bool(getattr(args, "deterministic", False)),
        )
        out_path = getattr(args, "out", None)
        if out_path:
            write_deliverable_qa_receipt(receipt, out_path)
        print(receipt.to_json(indent=2))
        return 0 if receipt.ok else 1

    if subcmd == "verify-receipt":
        receipt_path = Path(str(getattr(args, "receipt")))
        if not receipt_path.is_file():
            payload = {
                "ok": False,
                "signature_valid": False,
                "error": "RECEIPT_FILE_NOT_FOUND",
                "receipt_path": str(receipt_path),
            }
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 1
        try:
            data = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception as exc:
            payload = {
                "ok": False,
                "signature_valid": False,
                "error": f"INVALID_RECEIPT_JSON: {exc}",
                "receipt_path": str(receipt_path),
            }
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 1

        sig_valid = isinstance(data, dict) and verify_receipt_signature(data)
        receipt_ok = bool(data.get("ok")) if isinstance(data, dict) else False
        payload = {
            "ok": bool(sig_valid and receipt_ok),
            "signature_valid": sig_valid,
            "receipt_ok": receipt_ok,
            "receipt_path": str(receipt_path),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if (sig_valid and receipt_ok) else 1

    print(
        json.dumps(
            {"ok": False, "error": "MISSING_SUBCOMMAND", "supported": ["verify", "verify-receipt"]},
            indent=2,
            sort_keys=True,
        )
    )
    return 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_qa = subparsers.add_parser(
        "deliverable-qa",
        help="Fail-closed DeliverableQAGate verification and receipt signing.",
    )
    qa_sub = p_qa.add_subparsers(dest="deliverable_qa_cmd")

    p_verify = qa_sub.add_parser(
        "verify",
        help="Run fail-closed QA checks on a deliverable and emit a signed DeliverableQAReceiptV1.",
    )
    p_verify.add_argument(
        "--kind",
        required=True,
        help=f"Deliverable kind ({', '.join(SUPPORTED_DELIVERABLE_KINDS)}).",
    )
    p_verify.add_argument("--artifact", required=True, help="Artifact file or episode directory.")
    p_verify.add_argument("--source", default=None, help="Optional source briefing/ground-truth file.")
    p_verify.add_argument("--gh-receipt", dest="gh_receipt", default=None, help="GhostHands JSON or JSONL receipt.")
    p_verify.add_argument(
        "--readback-attestation",
        dest="readback_attestation",
        default=None,
        help="Independent reviewer readback attestation JSON path.",
    )
    p_verify.add_argument("--attested-sha256", dest="attested_sha256", default=None, help="Attested SHA-256 hex digest.")
    p_verify.add_argument("--reviewer", default=None, help="Independent reviewer identifier.")
    p_verify.add_argument("--audio", default=None, help="Optional podcast audio file path (.wav/.mp3).")
    p_verify.add_argument("--synth-manifest", dest="synth_manifest", default=None, help="Optional synth_manifest.json path.")
    p_verify.add_argument("--deterministic", action="store_true", help="Force deterministic S0 fallback (skip Jev S1).")
    p_verify.add_argument("--out", default=None, help="Optional output path for signed DeliverableQAReceiptV1 JSON.")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(func=cmd_deliverable_qa)

    p_vr = qa_sub.add_parser(
        "verify-receipt",
        help="Verify the canonical SHA-256 signature of a saved DeliverableQAReceiptV1.",
    )
    p_vr.add_argument("--receipt", required=True, help="Path to saved DeliverableQAReceiptV1 JSON file.")
    p_vr.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_vr.set_defaults(func=cmd_deliverable_qa)

    p_qa.set_defaults(func=cmd_deliverable_qa)
    return p_qa


COMMAND_SPEC = CommandSpec(
    name="deliverable-qa",
    help="Fail-closed DeliverableQAGate verification and receipt signing.",
    register_parser=register_parser,
    handler=cmd_deliverable_qa,
    group="ops",
)
