"""Live E2E Crucible for the Multi-Repo Goose Cockpit (DV-2 #8646).

Spins up 3 synthetic repository states (healthy, blocked with jargon + XSS
payloads, and empty uninitialized), runs the live multi-repo cockpit collector
and JSON / plain-English / HTML renderers, verifies security, zero-CDN,
plain-English, X-Ray drill-down, and no-#8277 invariants, and writes an atomic
JSON receipt.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.mission_control.multi_repo_cockpit import (
    collect_multi_repo_cockpit,
    render_multi_repo_cockpit_html,
    render_multi_repo_cockpit_json,
    render_multi_repo_cockpit_plain,
)

SCHEMA_VERSION = "GooseCockpitLiveE2ECrucibleV1"
ORGAN_ID = "fractalpus.crucibles.goose_cockpit_live_e2e_crucible"

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_EXTERNAL_CDN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""<script[^>]+src=["']?https?://""", re.IGNORECASE),
    re.compile(r"""<link[^>]+href=["']?https?://""", re.IGNORECASE),
    re.compile(r"""<img[^>]+src=["']?https?://""", re.IGNORECASE),
    re.compile(r"@import\b", re.IGNORECASE),
)
_JARGON_TOKENS: tuple[str, ...] = (
    "pcp_card",
    "shift_budgets",
    "L1-EXEC",
    "conflict_cone",
    "memory_cone_digest",
    "delegation_mode",
    "l2_enforce_mode",
    "pcp_rotation_compactions",
)


@dataclass(frozen=True)
class GooseCockpitCrucibleReceipt:
    """Atomic receipt emitted by the live Goose Cockpit E2E crucible."""

    schema_version: str
    organ_id: str
    timestamp_utc: str
    ok: bool
    repos_rendered: int
    healthy_repos: int
    degraded_repos: int
    empty_repo_ops_initialized: bool
    empty_repo_status: str
    xss_neutralized: bool
    external_cdn_tags: int
    jargon_leaks: int
    xray_drilldown_ok: bool
    eta_8277_absent: bool
    receipt_path: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _count_jargon_leaks(texts: Sequence[str]) -> int:
    count = 0
    for text in texts:
        for token in _JARGON_TOKENS:
            if token in text:
                count += 1
        count += len(_UUID_RE.findall(text))
    return count


def _count_external_cdn_tags(html_doc: str) -> int:
    return sum(len(pat.findall(html_doc)) for pat in _EXTERNAL_CDN_PATTERNS)


def _populate_fixture_repos(root: Path) -> tuple[Path, Path, Path, str, str]:
    healthy = root / "repo-healthy"
    blocked = root / "repo-blocked"
    empty = root / "repo-empty"

    healthy_sha = "1111aaaa2222bbbb"
    blocked_sha = "9999cccc8888dddd"
    healthy_receipt = ".ops/" + "receipts/healthy.json"
    blocked_receipt = ".ops/" + "receipts/blocked.json"

    _write_json(
        healthy / ".ops" / "autopilot_daemon.json",
        {
            "status": "healthy",
            "head_sha": healthy_sha,
            "receipt_path": healthy_receipt,
            "active_waves": 2,
            "open_prs": 1,
            "queued_prs": 0,
            "last_errors": [],
        },
    )

    synthetic_uuid = "11111111-2222-3333-4444-555555555555"
    xss_script = '<script>alert("xss")</script>'
    xss_img = '"><img src=x onerror=alert(1)>'
    _write_json(
        blocked / ".ops" / "autopilot_daemon.json",
        {
            "status": "degraded",
            "head_sha": blocked_sha,
            "receipt_path": blocked_receipt,
            "active_waves": 1,
            "open_prs": 2,
            "queued_prs": 1,
            "degraded_organs": {
                "guard": (
                    f"pcp_card.json hit shift_budgets in L1-EXEC GUARD with conflict_cone "
                    f"cid={synthetic_uuid} {xss_script} {xss_img}"
                ),
            },
            "last_errors": [],
        },
    )

    empty.mkdir(parents=True, exist_ok=True)
    return healthy, blocked, empty, healthy_sha, blocked_sha


def run_goose_cockpit_live_e2e_crucible(
    *,
    receipt_path: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> GooseCockpitCrucibleReceipt:
    """Run the live end-to-end crucible against 3 synthetic repositories."""
    if base_dir is not None:
        work_root = Path(base_dir)
        work_root.mkdir(parents=True, exist_ok=True)
        return _execute_in_root(work_root, receipt_path=receipt_path)

    with tempfile.TemporaryDirectory(prefix="goose_cockpit_e2e_") as tmp_dir:
        return _execute_in_root(Path(tmp_dir), receipt_path=receipt_path)


def _execute_in_root(
    work_root: Path,
    *,
    receipt_path: Path | str | None = None,
) -> GooseCockpitCrucibleReceipt:
    healthy, blocked, empty, healthy_sha, blocked_sha = _populate_fixture_repos(work_root)

    snapshot = collect_multi_repo_cockpit([healthy, blocked, empty])
    json_out = render_multi_repo_cockpit_json(snapshot)
    plain_out = render_multi_repo_cockpit_plain(snapshot)
    html_out = render_multi_repo_cockpit_html(snapshot)

    repos = snapshot.get("repos") or []
    totals = snapshot.get("totals") or {}
    empty_entry = next((r for r in repos if r.get("repo_name") == "repo-empty"), {})
    empty_ops_initialized = bool(empty_entry.get("ops_initialized", True))
    empty_status = str(empty_entry.get("status") or "unknown")

    xss_script = '<script>alert("xss")</script>'
    xss_img = "<img src=x onerror=alert(1)>"
    xss_neutralized = (
        xss_script not in html_out
        and xss_img not in html_out
        and "<script>alert" not in html_out.lower()
        and "<img src=x" not in html_out.lower()
        and "&lt;script&gt;" in html_out
    )

    external_cdn_tags = _count_external_cdn_tags(html_out)

    goose_cards = snapshot.get("goose_cards") or []
    card_texts = [
        f"{c.get('title', '')} {c.get('summary', '')}"
        for c in goose_cards
        if isinstance(c, dict)
    ]
    # Scan HTML summaries & plain-English default output & Goose card text for jargon leaks.
    summary_matches = re.findall(
        r'<p class="goose-summary"[^>]*>(.*?)</p>',
        html_out,
        flags=re.DOTALL | re.IGNORECASE,
    )
    jargon_leaks = _count_jargon_leaks([plain_out, *card_texts, *summary_matches])

    xray_drilldown_ok = (
        'class="xray-drawer"' in html_out
        and "<details" in html_out
        and healthy_sha in html_out
        and blocked_sha in html_out
        and healthy_sha in json_out
        and blocked_sha in json_out
        and "receipts/healthy.json" in html_out
        and "receipts/blocked.json" in html_out
        and "receipts/healthy.json" in json_out
        and "receipts/blocked.json" in json_out
    )

    eta_8277_absent = (
        "#8277" not in html_out and "#8277" not in json_out and "#8277" not in plain_out
    )

    repos_rendered = len(repos)
    ok = (
        repos_rendered == 3
        and xss_neutralized
        and external_cdn_tags == 0
        and jargon_leaks == 0
        and xray_drilldown_ok
        and eta_8277_absent
        and not empty_ops_initialized
    )

    resolved_receipt = str(receipt_path) if receipt_path is not None else ""
    receipt = GooseCockpitCrucibleReceipt(
        schema_version=SCHEMA_VERSION,
        organ_id=ORGAN_ID,
        timestamp_utc=_utc_now_iso(),
        ok=ok,
        repos_rendered=repos_rendered,
        healthy_repos=int(totals.get("healthy_repos") or 0),
        degraded_repos=int(totals.get("degraded_repos") or 0),
        empty_repo_ops_initialized=empty_ops_initialized,
        empty_repo_status=empty_status,
        xss_neutralized=xss_neutralized,
        external_cdn_tags=external_cdn_tags,
        jargon_leaks=jargon_leaks,
        xray_drilldown_ok=xray_drilldown_ok,
        eta_8277_absent=eta_8277_absent,
        receipt_path=resolved_receipt,
    )

    if receipt_path is not None:
        atomic_write_json(Path(receipt_path), receipt.to_dict())

    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the live Goose Cockpit E2E crucible."""
    parser = argparse.ArgumentParser(
        description="Run the live Multi-Repo Goose Cockpit E2E crucible."
    )
    parser.add_argument(
        "--receipt",
        dest="receipt_path",
        default=None,
        help="Optional path to write the atomic JSON crucible receipt.",
    )
    parser.add_argument(
        "--base-dir",
        dest="base_dir",
        default=None,
        help="Optional directory in which to create synthetic fixture repos.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    receipt = run_goose_cockpit_live_e2e_crucible(
        receipt_path=args.receipt_path,
        base_dir=args.base_dir,
    )
    print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    return 0 if receipt.ok else 1


if __name__ == "__main__":
    sys.exit(main())
