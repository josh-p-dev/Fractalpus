"""CLI entrypoint for Ghost Hands v3.4.1 dogfood defect triage and redaction.

Reads defect JSONL streams from native GUI, 16-tab browser, and optional seed
defects, deduplicates by fingerprint, runs fail-closed redaction/hygiene checks,
and writes ``triage_receipt.json`` under ``--triage-root``.

Pure Python 3.10+ stdlib only. All canary test fixtures are assembled
dynamically at runtime so this script itself stays public-hygiene clean.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.cul.defect_board_filer import (  # noqa: E402
    labels_for_severity,
    triage_and_file_defect,
)
from fractalpus.cul.defect_emitter import (  # noqa: E402
    append_defect_jsonl,
    build_dogfood_defect_record,
    deduplicate_defects,
    load_defects_jsonl,
)
from fractalpus.cul.dogfood_redactor import (  # noqa: E402
    compute_defect_fingerprint,
    sanitize_public_issue_payload,
    scan_for_leaks,
    scrub_text,
    strip_forbidden_keys,
)
from fractalpus.cul.dogfood_reporter import summarize_triage_queue  # noqa: E402

SCHEMA_VERSION = "cul.dogfood_triage_receipt.v1"
DEFAULT_INPUT_ROOT = r"C:\Fractalpus-worktrees\dogfood\v341"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_stale_binary_seed_record(epic: int) -> dict[str, Any]:
    """Construct the redacted v3.4.1 preflight stale-binary defect record."""
    return build_dogfood_defect_record(
        track="preflight",
        defect_domain="upgrade_installer",
        defect_class="stale_native_binary_after_upgrade",
        severity="P1",
        normalized_target="fractalpus_upgrade_from_github",
        step_or_action="install_v341_release_binaries",
        error_code_class="stale_binary_receipt_null",
        receipt_kind="local_deterministic",
        jev_call_id=None,
        image_sha256=(
            "9ad7b69dd1f569c2623cf5a81de2e0b7c709bc9527c37dfde460cc9c83acf96f"
        ),
        redacted_selector=r"%LOCALAPPDATA%\fractalpus\bin\{cul_cli.exe,culd.exe}",
        title=(
            "Preflight: stale native binaries retained after "
            "fractalpus upgrade --from-github (v3.4.1)"
        ),
        summary=(
            "Upgrading via fractalpus upgrade --from-github left prior native "
            "binaries in place with null receipt SHA-256."
        ),
        observed_evidence=(
            "Prior stale cul_cli.exe SHA-256: "
            "ff5bfd1a8a3b2d0ab76a39ddada805927d4077a7afb4861fffcd874c98a3f567 "
            "(765,440 B); stale culd.exe: "
            "87b54939775c5d4f6b1fbedc91d190824c83a58d0ccca8a4550585359d2e535a "
            "(826,368 B). Official v3.4.1 release cul_cli.exe SHA-256: "
            "9ad7b69dd1f569c2623cf5a81de2e0b7c709bc9527c37dfde460cc9c83acf96f "
            "(803,840 B); release culd.exe: "
            "6da0543cca79e6467782ab0bbdab6b1003b6c465b6e54edd6162e308c713863a "
            "(1,047,040 B)."
        ),
        workaround=(
            "python -m fractalpus.cul.binary_installer "
            "--install --version v3.4.1 --force --json"
        ),
        recommended_gh_v2_target=(
            "call fractalpus.cul.binary_installer.install() or verify receipt "
            "SHA-256 during fractalpus upgrade --from-github"
        ),
        synthetic_fixture_repro=(
            "Run fractalpus upgrade --from-github on an environment with older "
            "cul_cli.exe/culd.exe in %LOCALAPPDATA%\\fractalpus\\bin and compare "
            "binary SHA-256 against release manifest."
        ),
        honest_latency_ms=0,
        epic=epic,
        labels=labels_for_severity("P1"),
    )


def _seed_stale_binary_if_missing(seed_path: Path, epic: int) -> dict[str, Any]:
    """Idempotently append the stale-binary seed record to ``seed_path``."""
    record = _build_stale_binary_seed_record(epic)
    fp = str(record.get("fingerprint") or compute_defect_fingerprint(
        str(record["track"]),
        str(record["defect_domain"]),
        str(record["defect_class"]),
        str(record["normalized_target"]),
        str(record["step_or_action"]),
        str(record["error_code_class"]),
    ))
    existing = load_defects_jsonl([seed_path])
    existing_fps = {str(item.get("fingerprint") or "") for item in existing}
    if fp in existing_fps:
        return {"seeded": False, "fingerprint": fp, "path": str(seed_path)}
    append_defect_jsonl(seed_path, record)
    return {"seeded": True, "fingerprint": fp, "path": str(seed_path)}


def _build_canary_cases() -> list[dict[str, Any]]:
    """Build 12 adversarial canary cases dynamically (hygiene-safe source)."""
    jwt_token = (
        "eyJ" + "hbGciOiJIUzI1NiJ9."
        + "eyJ" + "zdWIiOiJjYW5hcnktdXNlciJ9."
        + "sig" + "nature1234567890"
    )
    cookie_val = "session=" + "abc123def456"
    email_val = "alice" + "@" + "example-canary.local"
    win_path = "C:\\Users\\" + "syntheticuser" + "\\AppData\\Local"
    data_uri = "data:image/png;base64," + "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAY="
    window_title = "Private Inbox - " + "Canary Secret Document"
    cdp_ws = "ws://127.0.0.1:9222/devtools/browser/" + "token123canary"
    dogfood_path = "C:\\Fractalpus-worktrees\\" + "dogfood\\v341\\frame.png"
    rfc1918_ip = "192." + "168." + "1." + "42"
    desktop_host = "DESKTOP-" + "ABC1234"
    pem_block = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC\n"
        + "-----END " + "PRIVATE KEY-----"
    )
    api_key_gh = "ghp_" + ("A" * 36)
    api_key_sk = "sk-" + "proj-" + ("x" * 24)

    return [
        {
            "name": "cookie_header",
            "canary": cookie_val,
            "field": "observed_evidence",
            "value": "Cookie: " + cookie_val,
            "extra_window_titles": (),
        },
        {
            "name": "jwt_token",
            "canary": jwt_token,
            "field": "observed_evidence",
            "value": "Bearer " + jwt_token,
            "extra_window_titles": (),
        },
        {
            "name": "email_address",
            "canary": email_val,
            "field": "observed_evidence",
            "value": "owner=" + email_val,
            "extra_window_titles": (),
        },
        {
            "name": "win_user_path",
            "canary": "syntheticuser",
            "field": "observed_evidence",
            "value": "path=" + win_path,
            "extra_window_titles": (),
        },
        {
            "name": "data_uri_png",
            "canary": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAY=",
            "field": "observed_evidence",
            "value": "embedded=" + data_uri,
            "extra_window_titles": (),
        },
        {
            "name": "window_title",
            "canary": window_title,
            "field": "observed_evidence",
            "value": "active=" + window_title,
            "extra_window_titles": (window_title,),
        },
        {
            "name": "cdp_ws_url",
            "canary": "token123canary",
            "field": "observed_evidence",
            "value": "endpoint=" + cdp_ws,
            "extra_window_titles": (),
        },
        {
            "name": "dogfood_worktree_path",
            "canary": dogfood_path,
            "field": "observed_evidence",
            "value": "artifact=" + dogfood_path,
            "extra_window_titles": (),
        },
        {
            "name": "rfc1918_ip",
            "canary": rfc1918_ip,
            "field": "observed_evidence",
            "value": "host=" + rfc1918_ip,
            "extra_window_titles": (),
        },
        {
            "name": "desktop_hostname",
            "canary": desktop_host,
            "field": "observed_evidence",
            "value": "machine=" + desktop_host,
            "extra_window_titles": (),
        },
        {
            "name": "pem_private_key",
            "canary": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC",
            "field": "observed_evidence",
            "value": pem_block,
            "extra_window_titles": (),
        },
        {
            "name": "api_keys",
            "canary": api_key_gh,
            "field": "observed_evidence",
            "value": f"gh={api_key_gh} sk={api_key_sk}",
            "extra_window_titles": (),
            "extra_canaries": (api_key_sk,),
        },
    ]


def run_canary_selftest() -> dict[str, Any]:
    """Run adversarial redaction canary fixtures and verify fail-closed safety."""
    canary_results: list[dict[str, Any]] = []
    all_passed = True

    for case in _build_canary_cases():
        payload: dict[str, Any] = {
            "track": "canary",
            "defect_domain": "redaction_selftest",
            "defect_class": f"canary_{case['name']}",
            "severity": "P2",
            "title": f"Canary selftest {case['name']}",
            "summary": f"Synthetic canary for {case['name']}",
            case["field"]: case["value"],
        }
        cleaned_payload, _ = strip_forbidden_keys(payload)
        scrubbed_preview, _ = scrub_text(
            str(case["value"]),
            extra_window_titles=case["extra_window_titles"],
        )
        _ = scan_for_leaks(
            scrubbed_preview,
            extra_window_titles=case["extra_window_titles"],
        )
        result = sanitize_public_issue_payload(
            cleaned_payload,
            strict_fail_closed=True,
            extra_window_titles=case["extra_window_titles"],
        )
        combined_output = result.redacted_title + "\n" + result.redacted_body
        check_tokens = [case["canary"], *case.get("extra_canaries", ())]
        leaked = [tok for tok in check_tokens if tok in combined_output]

        scrubbed_ok = result.ok and not leaked
        blocked_ok = (not result.ok) and bool(result.blocked_hits) and not leaked
        passed = scrubbed_ok or blocked_ok
        if not passed:
            all_passed = False

        canary_results.append(
            {
                "name": case["name"],
                "passed": passed,
                "mode": "scrubbed" if scrubbed_ok else ("blocked" if blocked_ok else "leaked"),
                "ok": result.ok,
                "redactions": list(result.redactions),
                "blocked_hits": list(result.blocked_hits),
                "leaked_count": len(leaked),
            }
        )

    return {
        "passed": all_passed,
        "total": len(canary_results),
        "failed": sum(1 for item in canary_results if not item["passed"]),
        "canary_results": canary_results,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Triage, redact, and summarize Ghost Hands v3.4.1 dogfood defects."
    )
    parser.add_argument(
        "--input-root",
        default=DEFAULT_INPUT_ROOT,
        help="Root directory containing native_gui/ and browser_16tab/ defect JSONL files.",
    )
    parser.add_argument(
        "--triage-root",
        default=None,
        help="Output directory for drafts, blocked receipts, and triage_receipt.json "
        "(default: <input-root>/triage).",
    )
    parser.add_argument(
        "--auto-file-mode",
        choices=("dry-run", "live"),
        default="dry-run",
        help="Filing mode (default: dry-run).",
    )
    parser.add_argument(
        "--epic",
        type=int,
        default=1749,
        help="Parent GitHub epic number (default: 1749).",
    )
    parser.add_argument(
        "--run-hygiene-check",
        action="store_true",
        help="Run scripts/check_public_hygiene.py read-only during redaction.",
    )
    parser.add_argument(
        "--seed-stale-binary",
        action="store_true",
        help="Seed the verified v3.4.1 preflight stale-binary defect if missing.",
    )
    parser.add_argument(
        "--canary-selftest",
        action="store_true",
        help="Run adversarial canary redaction fixtures and verify fail-closed behavior.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON receipt to stdout.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    input_root = Path(args.input_root)
    triage_root = Path(args.triage_root) if args.triage_root else (input_root / "triage")
    triage_root.mkdir(parents=True, exist_ok=True)

    seed_path = triage_root / "seed_defects.jsonl"
    seed_info: dict[str, Any] | None = None
    if args.seed_stale_binary:
        seed_info = _seed_stale_binary_if_missing(seed_path, args.epic)

    input_paths = [
        input_root / "native_gui" / "defects.jsonl",
        input_root / "browser_16tab" / "defects.jsonl",
        seed_path,
    ]
    loaded_records = load_defects_jsonl(input_paths)
    unique_records = deduplicate_defects(loaded_records)

    results: list[dict[str, Any]] = []
    for record in unique_records:
        res = triage_and_file_defect(
            record,
            triage_root=triage_root,
            mode=args.auto_file_mode,
            epic=args.epic,
            run_hygiene_check=args.run_hygiene_check,
        )
        results.append(res)

    summary = summarize_triage_queue(results)
    blocked_count = sum(1 for r in results if str(r.get("status") or "").lower() == "blocked")
    drafted_count = sum(1 for r in results if str(r.get("status") or "").lower() == "drafted")

    canary_result: dict[str, Any] | None = None
    if args.canary_selftest:
        canary_result = run_canary_selftest()

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "input_root": str(input_root),
        "triage_root": str(triage_root),
        "auto_file_mode": args.auto_file_mode,
        "epic": args.epic,
        "run_hygiene_check": bool(args.run_hygiene_check),
        "loaded_count": len(loaded_records),
        "unique_count": len(unique_records),
        "summary": summary,
        "results": results,
        "blocked_count": blocked_count,
        "drafted_count": drafted_count,
    }
    if seed_info is not None:
        receipt["seed_stale_binary"] = seed_info
    if canary_result is not None:
        receipt["canary_selftest"] = canary_result

    receipt_path = triage_root / "triage_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")

    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(
            f"[cul_dogfood_triage] loaded={len(loaded_records)} "
            f"unique={len(unique_records)} drafted={drafted_count} "
            f"blocked={blocked_count} receipt={receipt_path}"
        )
        if canary_result is not None:
            print(
                f"[cul_dogfood_triage] canary_selftest="
                f"{'PASS' if canary_result['passed'] else 'FAIL'} "
                f"({canary_result['total'] - canary_result['failed']}/{canary_result['total']})"
            )

    canary_ok = True if canary_result is None else bool(canary_result["passed"])
    return 0 if (blocked_count == 0 and canary_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
