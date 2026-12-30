"""Drop-in CLI cell: ``fractalpus truth-check run|verify`` (SWB-02 #3477)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.pilots.truth_check.gauntlet_runner import (
    DEFAULT_SMOKE_TIMEOUT_S,
    run_truth_check_gauntlet,
    verify_truth_check_receipt,
)
from fractalpus.quality.deliverable_qa_gate import SUPPORTED_DELIVERABLE_KINDS


def _load_optional_json(raw_json: str | None, file_path: str | None) -> Any | None:
    if raw_json is not None:
        return json.loads(raw_json)
    if file_path is not None:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    return None


def cmd_truth_check(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "truth_check_cmd", None)

    if subcmd == "run":
        try:
            spec = _load_optional_json(
                getattr(args, "spec_json", None),
                getattr(args, "spec_file", None),
            )
            evidence = _load_optional_json(
                getattr(args, "evidence_json", None),
                getattr(args, "evidence_file", None),
            )
        except (OSError, json.JSONDecodeError) as exc:
            print(
                json.dumps(
                    {"ok": False, "verdict": "failed_live_truth", "error": f"INVALID_INPUT_JSON: {exc}"},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        receipt = run_truth_check_gauntlet(
            repo_root=str(getattr(args, "repo")),
            artifact_path=str(getattr(args, "artifact")),
            kind=str(getattr(args, "kind")),
            spec=spec,
            evidence=evidence,
            strict_isolation=bool(getattr(args, "strict_isolation", False)),
            allow_s0_without_judge=bool(getattr(args, "allow_s0_without_judge", False)),
            smoke_command=getattr(args, "smoke_cmd", None),
            smoke_timeout_s=float(getattr(args, "smoke_timeout", DEFAULT_SMOKE_TIMEOUT_S)),
            gh_receipt_path=getattr(args, "gh_receipt", None),
            source_path=getattr(args, "source", None),
            readback_attestation_path=getattr(args, "readback_attestation", None),
            attested_sha256=getattr(args, "attested_sha256", None),
            reviewer=getattr(args, "reviewer", None),
            author=getattr(args, "author", None),
            deterministic_only=bool(getattr(args, "deterministic", False)),
            deliverable_qa_out_path=getattr(args, "qa_out", None),
            out_path=getattr(args, "out", None),
            head_sha=getattr(args, "head_sha", None),
        )
        print(receipt.to_json(indent=2))
        return 0 if receipt.ok else 1

    if subcmd == "verify":
        receipt_path = Path(str(getattr(args, "receipt")))
        if not receipt_path.is_file():
            print(
                json.dumps(
                    {
                        "ok": False,
                        "signature_valid": False,
                        "errors": ["RECEIPT_FILE_NOT_FOUND"],
                        "receipt_path": str(receipt_path),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        try:
            data = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(
                json.dumps(
                    {
                        "ok": False,
                        "signature_valid": False,
                        "errors": [f"INVALID_RECEIPT_JSON: {exc}"],
                        "receipt_path": str(receipt_path),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        if not isinstance(data, dict):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "signature_valid": False,
                        "errors": ["INVALID_RECEIPT_TYPE"],
                        "receipt_path": str(receipt_path),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        sig_valid, sig_errors = verify_truth_check_receipt(data)
        receipt_ok = data.get("ok") is True
        payload = {
            "ok": bool(sig_valid and receipt_ok),
            "signature_valid": sig_valid,
            "receipt_ok": receipt_ok,
            "errors": sig_errors,
            "receipt_path": str(receipt_path),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if (sig_valid and receipt_ok) else 1

    print(
        json.dumps(
            {"ok": False, "error": "MISSING_SUBCOMMAND", "supported": ["run", "verify"]},
            indent=2,
            sort_keys=True,
        )
    )
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_tc = subparsers.add_parser(
        "truth-check",
        help="Run the 3-stage fail-closed Truth-Check gauntlet and verify signed receipts.",
    )
    tc_sub = p_tc.add_subparsers(dest="truth_check_cmd")

    p_run = tc_sub.add_parser(
        "run",
        help="Execute Blind-Witness + real smoke/GhostHands + DeliverableQA gauntlet.",
    )
    p_run.add_argument("--repo", default=".", help="Repository root path (default: .).")
    p_run.add_argument("--artifact", required=True, help="Deliverable artifact file or directory.")
    p_run.add_argument(
        "--kind",
        default="external_oss_bounty_pr",
        help=f"Deliverable kind ({', '.join(SUPPORTED_DELIVERABLE_KINDS)}).",
    )
    p_run.add_argument("--spec-file", default=None, help="JSON file with original specification.")
    p_run.add_argument("--spec-json", default=None, help="Inline JSON string with original specification.")
    p_run.add_argument("--evidence-file", default=None, help="JSON file with observed evidence.")
    p_run.add_argument("--evidence-json", default=None, help="Inline JSON string with observed evidence.")
    p_run.add_argument(
        "--strict-isolation",
        action="store_true",
        default=False,
        help="Fail closed if builder prose or diffs appear in spec/evidence.",
    )
    p_run.add_argument(
        "--allow-s0-without-judge",
        action="store_true",
        default=False,
        help="Explicitly allow S0 structural pass when no blind-witness judge is supplied.",
    )
    p_run.add_argument("--smoke-cmd", default=None, help="Real subprocess smoke command to execute.")
    p_run.add_argument(
        "--smoke-timeout",
        type=float,
        default=DEFAULT_SMOKE_TIMEOUT_S,
        help=f"Timeout in seconds for --smoke-cmd (default: {DEFAULT_SMOKE_TIMEOUT_S}).",
    )
    p_run.add_argument("--gh-receipt", default=None, help="Ghost Hands JSON or JSONL receipt path.")
    p_run.add_argument("--source", default=None, help="Optional source briefing/ground-truth file.")
    p_run.add_argument(
        "--readback-attestation",
        default=None,
        help="Independent reviewer readback attestation JSON path.",
    )
    p_run.add_argument("--attested-sha256", default=None, help="Attested SHA-256 hex digest.")
    p_run.add_argument("--reviewer", default=None, help="Independent reviewer identifier.")
    p_run.add_argument("--author", default=None, help="Artifact author identifier (blocks self-attestation).")
    p_run.add_argument(
        "--deterministic",
        action="store_true",
        default=False,
        help="Force deterministic S0 fallback inside DeliverableQAGate.",
    )
    p_run.add_argument("--head-sha", default=None, help="Optional explicit HEAD SHA binding override.")
    p_run.add_argument("--qa-out", default=None, help="Optional output path for inner DeliverableQAReceiptV1.")
    p_run.add_argument("--out", default=None, help="Optional output path for signed TruthCheckReceiptV1.")
    p_run.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output.")
    p_run.set_defaults(func=cmd_truth_check)

    p_verify = tc_sub.add_parser(
        "verify",
        help="Verify the canonical SHA-256 signature and stage bindings of a TruthCheckReceiptV1.",
    )
    p_verify.add_argument("--receipt", required=True, help="Path to saved TruthCheckReceiptV1 JSON file.")
    p_verify.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output.")
    p_verify.set_defaults(func=cmd_truth_check)

    p_tc.set_defaults(func=cmd_truth_check)
    return p_tc


COMMAND_SPEC = CommandSpec(
    name="truth-check",
    help="Run the 3-stage fail-closed Truth-Check gauntlet and verify signed receipts.",
    register_parser=register_parser,
    handler=cmd_truth_check,
    group="ops",
)
