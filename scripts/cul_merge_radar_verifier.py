#!/usr/bin/env python3
"""Reusable post-upgrade Merge Radar verifier (pure Python stdlib).

Compares rendered Merge Radar PR state against GitHub CLI truth data
(``gh pr list --json number,title,state,isDraft,statusCheckRollup,headRefName,url``)
and enforces ``foreground_interference == 0`` with honest verification labeling.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

GH_PR_FIELDS = "number,title,state,isDraft,statusCheckRollup,headRefName,url"

FAILURE_CONCLUSIONS = {
    "FAILURE",
    "FAILED",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "CANCELED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
}
PENDING_STATES = {
    "PENDING",
    "QUEUED",
    "IN_PROGRESS",
    "WAITING",
    "EXPECTED",
    "REQUESTED",
}
SUCCESS_STATES = {"SUCCESS", "NEUTRAL", "SKIPPED", "PASS", "PASSED", "GREEN"}


def normalize_state(entry: dict[str, Any]) -> str:
    """Normalize PR state, treating ``isDraft=True`` on open PRs as ``DRAFT``."""
    raw_state = str(entry.get("state") or "").strip().upper()
    is_draft = bool(entry.get("isDraft") or entry.get("is_draft") or raw_state == "DRAFT")
    if is_draft and raw_state in {"", "OPEN", "DRAFT"}:
        return "DRAFT"
    return raw_state or "UNKNOWN"


def normalize_ci_from_rollup(rollup: Any) -> str:
    """Normalize GitHub ``statusCheckRollup`` list/dict into SUCCESS|FAILURE|PENDING|NONE."""
    if not rollup:
        return "NONE"
    if isinstance(rollup, str):
        return _normalize_ci_label(rollup)
    if isinstance(rollup, dict):
        return _normalize_ci_label(
            str(rollup.get("conclusion") or rollup.get("state") or rollup.get("status") or "NONE")
        )
    if not isinstance(rollup, list):
        return "NONE"

    has_pending = False
    has_success = False
    for item in rollup:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "").strip().upper()
        state = str(item.get("state") or item.get("status") or "").strip().upper()
        label = conclusion or state
        if label in FAILURE_CONCLUSIONS:
            return "FAILURE"
        if label in PENDING_STATES or (state in PENDING_STATES and not conclusion):
            has_pending = True
        elif label in SUCCESS_STATES or state == "COMPLETED":
            has_success = True
    if has_pending:
        return "PENDING"
    if has_success:
        return "SUCCESS"
    return "NONE"


def _normalize_ci_label(value: str) -> str:
    label = value.strip().upper()
    if not label or label in {"NONE", "UNKNOWN", "NULL", "N/A"}:
        return "NONE"
    if label in FAILURE_CONCLUSIONS:
        return "FAILURE"
    if label in PENDING_STATES:
        return "PENDING"
    if label in SUCCESS_STATES:
        return "SUCCESS"
    return label


def normalize_ci(entry: dict[str, Any]) -> str:
    """Extract and normalize CI status from either truth or rendered PR entry."""
    if "statusCheckRollup" in entry and entry["statusCheckRollup"] is not None:
        return normalize_ci_from_rollup(entry["statusCheckRollup"])
    for key in ("ci", "ci_status", "ciStatus"):
        if key in entry and entry[key] is not None:
            return _normalize_ci_label(str(entry[key]))
    return "NONE"


def _index_prs(entries: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    indexed: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or "number" not in entry:
            continue
        number = int(entry["number"])
        indexed[number] = entry
    return indexed


def _extract_pr_list(data: Any, source_label: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("prs"), list):
        return data["prs"]
    raise ValueError(f"Expected JSON array (or object with 'prs' array) from {source_label}")


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return _extract_pr_list(data, str(path))


def fetch_rendered_url(
    url: str,
    timeout: float = 5.0,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Fetch rendered Merge Radar PR JSON from a Cockpit ``/api/merge-radar`` URL."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None, f"invalid rendered_url (expected http/https): {url}"

    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return None, f"rendered_url HTTP {exc.code}: {exc.reason}"
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
        return None, f"failed to fetch rendered_url {url}: {exc}"

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from rendered_url {url}: {exc}"

    if isinstance(payload, dict) and payload.get("source") == "offline_fallback":
        return None, f"rendered_url {url} returned offline_fallback"

    try:
        return _extract_pr_list(payload, url), None
    except ValueError as exc:
        return None, str(exc)


def fetch_gh_truth(repo: str | None = None) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Fetch live PR truth via ``gh pr list``."""
    cmd = ["gh", "pr", "list", "--json", GH_PR_FIELDS]
    if repo:
        cmd.extend(["--repo", repo])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return None, "gh CLI not found in PATH"
    except OSError as exc:
        return None, f"failed to execute gh CLI: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return None, f"gh pr list exited {proc.returncode}: {err}"

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from gh pr list: {exc}"
    if not isinstance(payload, list):
        return None, "gh pr list did not return a JSON array"
    return payload, None


def compare_pr_sets(
    truth_entries: list[dict[str, Any]],
    rendered_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute exact PR number, state, and CI parity diffs."""
    truth = _index_prs(truth_entries)
    rendered = _index_prs(rendered_entries)

    missing_prs = sorted(set(truth) - set(rendered))
    extra_prs = sorted(set(rendered) - set(truth))

    state_mismatches: list[dict[str, Any]] = []
    ci_mismatches: list[dict[str, Any]] = []

    for number in sorted(set(truth) & set(rendered)):
        t_state = normalize_state(truth[number])
        r_state = normalize_state(rendered[number])
        if t_state != r_state:
            state_mismatches.append(
                {"number": number, "truth_state": t_state, "rendered_state": r_state}
            )

        t_ci = normalize_ci(truth[number])
        r_ci = normalize_ci(rendered[number])
        if t_ci != r_ci:
            ci_mismatches.append(
                {"number": number, "truth_ci": t_ci, "rendered_ci": r_ci}
            )

    parity_ok = not (missing_prs or extra_prs or state_mismatches or ci_mismatches)
    return {
        "parity_ok": parity_ok,
        "truth_count": len(truth),
        "rendered_count": len(rendered),
        "missing_prs": missing_prs,
        "extra_prs": extra_prs,
        "state_mismatches": state_mismatches,
        "ci_mismatches": ci_mismatches,
    }


def verify_merge_radar(
    *,
    mode: str = "unit",
    truth_json: str | None = None,
    rendered_json: str | None = None,
    rendered_url: str | None = None,
    foreground_interference: int | None = None,
    repo: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Run Merge Radar verification and return ``(receipt, exit_code)``."""
    reasons: list[str] = []
    rendered_entries: list[dict[str, Any]] | None = None

    # Live mode requires a rendered channel (--rendered-json or --rendered-url)
    # and foreground_interference measurement.
    if mode == "live":
        has_file = bool(rendered_json and Path(rendered_json).is_file())
        has_url = bool(rendered_url and rendered_url.strip())
        if not has_file and not has_url:
            reasons.append("missing rendered Merge Radar JSON channel in live mode")
        if foreground_interference is None:
            reasons.append("missing foreground_interference measurement in live mode")
        if reasons:
            receipt = {
                "mode": mode,
                "status": "blocked",
                "verification_level": "unverified",
                "foreground_interference": foreground_interference,
                "parity": None,
                "reasons": reasons,
            }
            return receipt, 2

        if truth_json:
            reasons.append("truth_json fixture is not allowed for live_verified receipt")
            receipt = {
                "mode": mode,
                "status": "blocked",
                "verification_level": "unverified",
                "foreground_interference": foreground_interference,
                "parity": None,
                "reasons": reasons,
            }
            return receipt, 2

        if not has_file and has_url:
            rendered_entries, url_error = fetch_rendered_url(rendered_url.strip())  # type: ignore[union-attr]
            if url_error or rendered_entries is None:
                receipt = {
                    "mode": mode,
                    "status": "blocked",
                    "verification_level": "unverified",
                    "foreground_interference": foreground_interference,
                    "parity": None,
                    "reasons": [url_error or "rendered_url returned no data"],
                }
                return receipt, 2

        truth_entries, gh_error = fetch_gh_truth(repo=repo)
        if gh_error or truth_entries is None:
            receipt = {
                "mode": mode,
                "status": "blocked",
                "verification_level": "unverified",
                "foreground_interference": foreground_interference,
                "parity": None,
                "reasons": [gh_error or "gh pr list returned no data"],
            }
            return receipt, 2
    else:
        if not truth_json or not Path(truth_json).is_file():
            return (
                {
                    "mode": mode,
                    "status": "blocked",
                    "verification_level": "unverified",
                    "foreground_interference": foreground_interference,
                    "parity": None,
                    "reasons": ["missing --truth-json file in unit mode"],
                },
                2,
            )
        if not rendered_json or not Path(rendered_json).is_file():
            return (
                {
                    "mode": mode,
                    "status": "blocked",
                    "verification_level": "unverified",
                    "foreground_interference": foreground_interference,
                    "parity": None,
                    "reasons": ["missing --rendered-json file in unit mode"],
                },
                2,
            )
        truth_entries = _load_json_list(Path(truth_json))

    if rendered_entries is None:
        rendered_entries = _load_json_list(Path(rendered_json))  # type: ignore[arg-type]
    parity = compare_pr_sets(truth_entries, rendered_entries)

    interference_ok = (
        foreground_interference == 0
        if mode == "live"
        else (foreground_interference is None or foreground_interference == 0)
    )
    if not interference_ok:
        reasons.append(f"foreground_interference must be 0, got {foreground_interference}")
    if not parity["parity_ok"]:
        reasons.append("Merge Radar PR parity mismatch")

    passed = parity["parity_ok"] and interference_ok
    if passed:
        verification_level = "live_verified" if mode == "live" else "unit_verified"
        status = "passed"
        exit_code = 0
    else:
        verification_level = "unverified"
        status = "failed"
        exit_code = 1

    receipt = {
        "mode": mode,
        "status": status,
        "verification_level": verification_level,
        "foreground_interference": foreground_interference,
        "parity": parity,
        "reasons": reasons,
    }
    return receipt, exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Merge Radar PR parity against gh truth.")
    parser.add_argument("--mode", choices=("unit", "live"), default="unit")
    parser.add_argument("--truth-json", default=None, help="Fixture JSON path (unit mode).")
    parser.add_argument("--rendered-json", default=None, help="Rendered Merge Radar JSON path.")
    parser.add_argument(
        "--rendered-url",
        default=None,
        help="Live Cockpit /api/merge-radar URL (used in live mode when --rendered-json is omitted).",
    )
    parser.add_argument(
        "--foreground-interference",
        type=int,
        default=None,
        help="Observed foreground interference count (must be 0 in live mode).",
    )
    parser.add_argument("--repo", default=None, help="Optional owner/repo for gh pr list --repo.")
    parser.add_argument("--out-json", default=None, help="Optional output path for JSON receipt.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    receipt, exit_code = verify_merge_radar(
        mode=args.mode,
        truth_json=args.truth_json,
        rendered_json=args.rendered_json,
        rendered_url=args.rendered_url,
        foreground_interference=args.foreground_interference,
        repo=args.repo,
    )
    payload = json.dumps(receipt, indent=2, sort_keys=True)
    if args.out_json:
        out_path = Path(args.out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
