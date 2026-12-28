"""Cellular CLI command: ``fractalpus fault-taxonomy`` (#3225)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.eval.fault_taxonomy_classifier import (
    FAULT_TAXONOMY,
    InvalidFaultLabelError,
    IsolationViolationError,
    classify_contested_failure,
    generate_cyclic_permutations,
    verify_fault_classification_receipt,
    write_fault_classification_receipt,
)


def _load_text_or_literal(raw: str | None) -> str:
    if not raw:
        return ""
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return str(raw)


def _load_json_or_text(raw: str | None) -> dict[str, Any] | str:
    text = _load_text_or_literal(raw)
    stripped = text.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    return text


def _load_optional_json_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    text = _load_text_or_literal(raw).strip()
    if not text:
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("evidence must be a JSON object")
    return parsed


def cmd_fault_taxonomy(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fault_taxonomy_cmd", None)

    if subcmd == "taxonomy":
        payload = {
            "ok": True,
            "taxonomy": list(FAULT_TAXONOMY),
            "cyclic_permutations": [list(p) for p in generate_cyclic_permutations(FAULT_TAXONOMY)],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if subcmd == "verify-receipt":
        receipt_path = Path(str(getattr(args, "receipt")))
        if not receipt_path.is_file():
            print(
                json.dumps(
                    {
                        "ok": False,
                        "signature_valid": False,
                        "error": "RECEIPT_FILE_NOT_FOUND",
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
                        "error": f"INVALID_RECEIPT_JSON: {exc}",
                        "receipt_path": str(receipt_path),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        valid = isinstance(data, dict) and verify_fault_classification_receipt(data)
        print(
            json.dumps(
                {
                    "ok": valid,
                    "signature_valid": valid,
                    "classification": data.get("classification") if isinstance(data, dict) else None,
                    "receipt_path": str(receipt_path),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if valid else 1

    if subcmd == "classify":
        try:
            spec = _load_json_or_text(getattr(args, "spec", None))
            assertion = _load_text_or_literal(getattr(args, "assertion", ""))
            trace = _load_text_or_literal(getattr(args, "trace", ""))
            evidence = _load_optional_json_dict(getattr(args, "evidence", None))
            receipt = classify_contested_failure(
                original_spec=spec,
                failing_assertion=assertion,
                raw_runtime_trace=trace,
                raw_observed_evidence=evidence,
                mode=str(getattr(args, "mode", "auto")),
                strict_isolation=not bool(getattr(args, "no_strict_isolation", False)),
                offline_fallback=not bool(getattr(args, "no_offline_fallback", False)),
                force_s2=bool(getattr(args, "force_s2", False)),
            )
        except IsolationViolationError as exc:
            print(
                json.dumps(
                    {"ok": False, "error": "ISOLATION_VIOLATION", "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        except InvalidFaultLabelError as exc:
            print(
                json.dumps(
                    {"ok": False, "error": "INVALID_FAULT_LABEL", "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        except Exception as exc:  # noqa: BLE001
            print(
                json.dumps(
                    {"ok": False, "error": type(exc).__name__, "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        out_path = getattr(args, "out", None)
        if out_path:
            write_fault_classification_receipt(receipt, out_path)
        print(receipt.to_json(indent=2))
        return 0

    print(
        json.dumps(
            {
                "ok": False,
                "error": "MISSING_SUBCOMMAND",
                "supported": ["classify", "verify-receipt", "taxonomy"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_ft = subparsers.add_parser(
        "fault-taxonomy",
        help="4-way contested-failure fault taxonomy classifier with blind-witness isolation.",
    )
    ft_sub = p_ft.add_subparsers(dest="fault_taxonomy_cmd")

    p_cls = ft_sub.add_parser(
        "classify",
        help="Classify a contested verification failure and emit FaultClassificationV1.",
    )
    p_cls.add_argument("--spec", required=True, help="Raw spec string, JSON object string, or file path.")
    p_cls.add_argument("--assertion", default="", help="Failing assertion text or file path.")
    p_cls.add_argument("--trace", default="", help="Raw runtime trace text or file path.")
    p_cls.add_argument("--evidence", default=None, help="Optional raw observed evidence JSON object or file path.")
    p_cls.add_argument("--mode", choices=("auto", "live", "offline"), default="auto", help="Classifier execution mode.")
    p_cls.add_argument(
        "--no-strict-isolation",
        action="store_true",
        help="Strip forbidden builder rationalization fields instead of raising IsolationViolationError.",
    )
    p_cls.add_argument(
        "--no-offline-fallback",
        action="store_true",
        help="Fail closed instead of using deterministic offline fallback when live clients are unavailable.",
    )
    p_cls.add_argument("--force-s2", action="store_true", help="Always invoke S2 rationale grounding.")
    p_cls.add_argument("--out", default=None, help="Optional output path for FaultClassificationV1 JSON receipt.")
    p_cls.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cls.set_defaults(func=cmd_fault_taxonomy)

    p_vr = ft_sub.add_parser(
        "verify-receipt",
        help="Verify the canonical SHA-256 signature of a saved FaultClassificationV1 receipt.",
    )
    p_vr.add_argument("--receipt", required=True, help="Path to FaultClassificationV1 JSON file.")
    p_vr.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_vr.set_defaults(func=cmd_fault_taxonomy)

    p_tax = ft_sub.add_parser(
        "taxonomy",
        help="Print the 4-way fault taxonomy and cyclic permutation schedule.",
    )
    p_tax.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_tax.set_defaults(func=cmd_fault_taxonomy)

    p_ft.set_defaults(func=cmd_fault_taxonomy)
    return p_ft


COMMAND_SPEC = CommandSpec(
    name="fault-taxonomy",
    help="4-way contested-failure fault taxonomy classifier with blind-witness isolation.",
    register_parser=register_parser,
    handler=cmd_fault_taxonomy,
    group="ops",
)
