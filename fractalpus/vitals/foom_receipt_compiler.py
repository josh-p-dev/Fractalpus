"""Honest ``FOOM_RECEIPT.md`` and ``foom_scorecard.html`` Receipt Compiler.

Pure Python 3.10+ stdlib. Compiles real measured ``.ops/`` telemetry (via
``fractalpus.vitals.scoreboard_publisher``) plus optional sealed holdout/swap/
gauntlet JSON receipts into:
  - ``FOOM_RECEIPT.md`` (default: ``.ops/FOOM_RECEIPT.md``)
  - ``foom_scorecard.html`` (default: ``.ops/foom_scorecard.html``, zero-CDN inline SVG)

Fail-closed invariants:
  - Unsealed or HEAD-mismatched receipts are rejected when ``strict_sealed=True``.
  - Verdict flips deterministically between ``CONFIRMED``, ``FALSIFIED``, and
    ``PENDING`` strictly from measured thresholds.
  - Missing dimensions are reported honestly as ``UNMEASURED``; never fabricates
    baselines or inflated savings multipliers.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.scoreboard_publisher import (
    UNMEASURED,
    _atomic_write_text,
    collect_scoreboard_metrics,
)

FOOM_RECEIPT_SCHEMA_VERSION = "1.0"
DEFAULT_FOOM_MD_FILENAME = "FOOM_RECEIPT.md"
DEFAULT_FOOM_HTML_FILENAME = "foom_scorecard.html"

DEFAULT_FOOM_THRESHOLDS: dict[str, float] = {
    "min_capability_events": 1.0,
    "min_perturbation_pass_rate": 0.90,
    "max_hook_latency_ms_p50": 50.0,
    "min_generational_e_value": 20.0,
    "min_jev_calls": 1.0,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_receipt_sealed(data: Mapping[str, Any]) -> bool:
    """Accept canonical ``holdout_seal_sha256`` (64-hex) or explicit ``sealed: true``."""
    if data.get("sealed") is True:
        return True
    seal = data.get("holdout_seal_sha256")
    return isinstance(seal, str) and bool(_SHA256_RE.match(seal.strip()))


def _load_sealed_receipts(
    receipt_paths: Sequence[Path | str] | None,
    *,
    expected_head_sha: str | None = None,
    strict_sealed: bool = True,
) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = []
    if not receipt_paths:
        return loaded

    exp_sha = (
        expected_head_sha.strip()
        if isinstance(expected_head_sha, str) and expected_head_sha.strip()
        else None
    )
    observed_head_shas: set[str] = set()
    for raw_path in receipt_paths:
        p = Path(raw_path).expanduser()
        if not p.is_file():
            raise ValueError(f"receipt file not found: {p}")
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid JSON receipt at {p}: {exc}") from exc
        if not isinstance(obj, Mapping):
            raise ValueError(f"receipt must be a JSON object: {p}")  # noqa: TRY004
        data = dict(obj)
        sealed = _is_receipt_sealed(data)
        rec_sha = str(data.get("head_sha") or "").strip() or None
        if rec_sha:
            observed_head_shas.add(rec_sha)
        if strict_sealed:
            if not sealed:
                raise ValueError(f"unsealed receipt rejected fail-closed: {p}")
            if exp_sha and rec_sha != exp_sha:
                raise ValueError(
                    f"HEAD mismatch in receipt {p}: expected {exp_sha}, got {rec_sha or 'MISSING'}"
                )
        data["_source_path"] = str(p)
        loaded.append(data)
    if strict_sealed and not exp_sha and len(observed_head_shas) > 1:
        raise ValueError(
            f"HEAD mismatch across supplied receipts: {sorted(observed_head_shas)}"
        )
    return loaded


def _eval_threshold(
    name: str,
    measured: float | None,
    threshold: float,
    *,
    comparator: str,
) -> dict[str, Any]:
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
    ):
        raise ValueError(f"invalid non-finite threshold for {name}: {threshold!r}")
    thresh = float(threshold)
    if comparator not in {">=", "<="}:
        raise ValueError(f"unsupported comparator: {comparator}")
    if measured is None:
        return {
            "name": name,
            "measured": None,
            "threshold": thresh,
            "comparator": comparator,
            "status": UNMEASURED,
        }
    if (
        isinstance(measured, bool)
        or not isinstance(measured, (int, float))
        or not math.isfinite(float(measured))
    ):
        return {
            "name": name,
            "measured": None,
            "threshold": thresh,
            "comparator": comparator,
            "status": "FAIL",
            "error": f"non-finite or non-numeric measured value: {measured!r}",
        }
    val = float(measured)
    passed = (val >= thresh) if comparator == ">=" else (val <= thresh)
    return {
        "name": name,
        "measured": val,
        "threshold": thresh,
        "comparator": comparator,
        "status": "PASS" if passed else "FAIL",
    }


def extract_smartscript_adoption_cockpit(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Extract 3-Gear SmartScript adoption cockpit metrics with honest defaults."""
    raw = metrics.get("smartscript_adoption_cockpit")
    if not isinstance(raw, Mapping):
        return {
            "status": UNMEASURED,
            "adoption_pct": None,
            "ss_hits": 0,
            "tier_mix": {"S0": 0, "S1": 0, "S2": 0},
            "pareto_token_uplift": None,
            "pareto_usd_uplift": None,
            "missed_smartscript_count": 0,
            "newly_crystallized_count": 0,
            "newly_crystallized_names": [],
        }

    raw_mix = raw.get("tier_mix")
    tier_mix = {"S0": 0, "S1": 0, "S2": 0}
    if isinstance(raw_mix, Mapping):
        for gear in ("S0", "S1", "S2"):
            val = raw_mix.get(gear)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                tier_mix[gear] = int(val)

    raw_names = raw.get("newly_crystallized_names")
    names = (
        sorted({str(n).strip() for n in raw_names if isinstance(n, str) and n.strip()})
        if isinstance(raw_names, Sequence) and not isinstance(raw_names, (str, bytes))
        else []
    )

    adoption_pct = raw.get("adoption_pct")
    if isinstance(adoption_pct, bool) or not isinstance(adoption_pct, (int, float)):
        adoption_pct = None

    token_uplift = raw.get("pareto_token_uplift")
    if isinstance(token_uplift, bool) or not isinstance(token_uplift, (int, float)):
        token_uplift = None

    usd_uplift = raw.get("pareto_usd_uplift")
    if isinstance(usd_uplift, bool) or not isinstance(usd_uplift, (int, float)):
        usd_uplift = None

    missed = raw.get("missed_smartscript_count")
    missed_count = int(missed) if isinstance(missed, (int, float)) and not isinstance(missed, bool) else 0

    raw_hits = raw.get("ss_hits")
    ss_hits = (
        int(raw_hits)
        if isinstance(raw_hits, (int, float)) and not isinstance(raw_hits, bool)
        else (tier_mix["S0"] + tier_mix["S1"] + tier_mix["S2"])
    )

    return {
        "status": str(raw.get("status") or UNMEASURED),
        "adoption_pct": float(adoption_pct) if adoption_pct is not None else None,
        "ss_hits": ss_hits,
        "tier_mix": tier_mix,
        "pareto_token_uplift": float(token_uplift) if token_uplift is not None else None,
        "pareto_usd_uplift": float(usd_uplift) if usd_uplift is not None else None,
        "missed_smartscript_count": missed_count,
        "newly_crystallized_count": len(names),
        "newly_crystallized_names": names,
    }


def evaluate_foom_thresholds(
    metrics: Mapping[str, Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
    sealed_receipts: Sequence[Mapping[str, Any]] | None = None,
    expected_head_sha: str | None = None,
) -> dict[str, Any]:
    """Evaluate measured metrics against explicit thresholds and derive verdict."""
    cfg = dict(DEFAULT_FOOM_THRESHOLDS)
    if thresholds:
        for k, v in thresholds.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise ValueError(f"invalid threshold override for {k}: {v!r}")
            cfg[str(k)] = float(v)

    cap = metrics.get("capability_ledger") if isinstance(metrics.get("capability_ledger"), Mapping) else {}
    wav = metrics.get("wave_scorecard") if isinstance(metrics.get("wave_scorecard"), Mapping) else {}
    jev = metrics.get("jev_receipts") if isinstance(metrics.get("jev_receipts"), Mapping) else {}

    cap_events = (
        int(cap.get("eligible_live_events") or 0)
        if cap.get("status") == "MEASURED"
        else None
    )
    jev_calls = (
        int(jev.get("eligible_call_count") or 0)
        if jev.get("status") == "MEASURED"
        else None
    )

    checks = [
        _eval_threshold(
            "min_capability_events",
            cap_events,
            cfg["min_capability_events"],
            comparator=">=",
        ),
        _eval_threshold(
            "min_perturbation_pass_rate",
            wav.get("perturbation_pass_rate"),
            cfg["min_perturbation_pass_rate"],
            comparator=">=",
        ),
        _eval_threshold(
            "max_hook_latency_ms_p50",
            wav.get("hook_latency_ms_p50"),
            cfg["max_hook_latency_ms_p50"],
            comparator="<=",
        ),
        _eval_threshold(
            "min_generational_e_value",
            wav.get("generational_e_value"),
            cfg["min_generational_e_value"],
            comparator=">=",
        ),
        _eval_threshold(
            "min_jev_calls",
            jev_calls,
            cfg["min_jev_calls"],
            comparator=">=",
        ),
    ]

    receipts_list = [dict(r) for r in (sealed_receipts or [])]
    exp_sha = (
        expected_head_sha.strip()
        if isinstance(expected_head_sha, str) and expected_head_sha.strip()
        else None
    )
    receipt_integrity_ok = True
    integrity_errors: list[str] = []
    verified_receipt_count = 0
    rejected_receipt_count = 0
    receipt_verdicts: list[str] = []
    observed_head_shas: set[str] = set()
    for idx, rec in enumerate(receipts_list):
        rec_ok = True
        if not _is_receipt_sealed(rec):
            rec_ok = False
            integrity_errors.append(f"receipt[{idx}] unsealed")
        rec_sha = str(rec.get("head_sha") or "").strip() or None
        if rec_sha:
            observed_head_shas.add(rec_sha)
        if exp_sha and rec_sha != exp_sha:
            rec_ok = False
            integrity_errors.append(
                f"receipt[{idx}] head_sha mismatch ({rec_sha or 'MISSING'} != {exp_sha})"
            )
        if rec_ok:
            verified_receipt_count += 1
        else:
            rejected_receipt_count += 1
            receipt_integrity_ok = False
        rec_verdict = str(rec.get("verdict") or "").strip().upper()
        if rec_verdict in {"FALSIFIED", "PENDING", "CONFIRMED"}:
            receipt_verdicts.append(rec_verdict)

    if not exp_sha and len(observed_head_shas) > 1:
        receipt_integrity_ok = False
        integrity_errors.append(
            f"head_sha mismatch across receipts: {sorted(observed_head_shas)}"
        )

    statuses = [c["status"] for c in checks]
    if not receipt_integrity_ok or "FAIL" in statuses or "FALSIFIED" in receipt_verdicts:
        verdict = "FALSIFIED"
    elif UNMEASURED in statuses or "PENDING" in receipt_verdicts:
        verdict = "PENDING"
    else:
        verdict = "CONFIRMED"

    return {
        "schema_version": FOOM_RECEIPT_SCHEMA_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "expected_head_sha": exp_sha,
        "verdict": verdict,
        "receipt_integrity_ok": receipt_integrity_ok,
        "integrity_errors": integrity_errors,
        "sealed_receipt_count": verified_receipt_count,
        "verified_receipt_count": verified_receipt_count,
        "rejected_receipt_count": rejected_receipt_count,
        "checks": checks,
        "smartscript_adoption_cockpit": extract_smartscript_adoption_cockpit(metrics),
        "metrics": dict(metrics),
    }


def render_foom_receipt_markdown(payload: Mapping[str, Any]) -> str:
    """Render honest Markdown ``FOOM_RECEIPT.md`` from an evaluated payload."""
    verdict = str(payload.get("verdict") or "PENDING")
    checks = payload.get("checks") if isinstance(payload.get("checks"), Sequence) else []
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), Mapping) else {}
    integrity_errors = (
        payload.get("integrity_errors")
        if isinstance(payload.get("integrity_errors"), Sequence)
        else []
    )

    lines = [
        "# Fractalpus Honest FOOM Receipt (`FOOM_RECEIPT.md`)",
        "",
        f"- **Verdict:** **`{verdict}`**",
        f"- **Generated UTC:** `{payload.get('generated_at_utc') or UNMEASURED}`",
        f"- **Expected HEAD SHA:** `{payload.get('expected_head_sha') or UNMEASURED}`",
        f"- **Sealed Receipts Verified:** `{payload.get('verified_receipt_count', payload.get('sealed_receipt_count', 0))}`",
        f"- **Receipts Rejected:** `{payload.get('rejected_receipt_count', 0)}`",
        f"- **Measured Dimensions:** `{metrics.get('measured_dimensions_count', 0)}/{metrics.get('total_dimensions_count', 5)}`",
        "",
        "> Strictly derived from measured `.ops/` ledgers and verified sealed receipts. Zero fake baselines or savings multipliers.",
        "",
        "## Threshold Gate Results",
        "",
        "| Gate | Measured | Rule | Status |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for chk in checks:
        if not isinstance(chk, Mapping):
            continue
        measured = chk.get("measured")
        measured_str = UNMEASURED if measured is None else f"{measured:.4f}"
        rule_str = f"{chk.get('comparator', '')} {chk.get('threshold', '')}"
        lines.append(
            f"| `{chk.get('name', '')}` | `{measured_str}` | `{rule_str}` | **`{chk.get('status', UNMEASURED)}`** |"
        )

    if integrity_errors:
        lines.extend(["", "## Integrity Errors", ""])
        for err in integrity_errors:
            lines.append(f"- `{err}`")

    cockpit = payload.get("smartscript_adoption_cockpit")
    if isinstance(cockpit, Mapping):
        mix = cockpit.get("tier_mix") if isinstance(cockpit.get("tier_mix"), Mapping) else {}
        adoption_pct = cockpit.get("adoption_pct")
        adoption_str = UNMEASURED if adoption_pct is None else f"{float(adoption_pct):.2f}%"
        tok_uplift = cockpit.get("pareto_token_uplift")
        tok_str = UNMEASURED if tok_uplift is None else f"{float(tok_uplift):.3f}"
        usd_uplift = cockpit.get("pareto_usd_uplift")
        usd_str = UNMEASURED if usd_uplift is None else f"${float(usd_uplift):.6f}"
        names = cockpit.get("newly_crystallized_names")
        names_list = list(names) if isinstance(names, Sequence) and not isinstance(names, (str, bytes)) else []
        names_str = ", ".join(str(n) for n in names_list) if names_list else "none"
        lines.extend(
            [
                "",
                "## 3-Gear SmartScript Adoption Cockpit",
                "",
                f"- **Status:** `{cockpit.get('status', UNMEASURED)}`",
                f"- **Adoption %:** `{adoption_str}`",
                f"- **SS Hits:** `{cockpit.get('ss_hits', 0)}`",
                f"- **Tier Mix (S0/S1/S2):** `S0={mix.get('S0', 0)} / S1={mix.get('S1', 0)} / S2={mix.get('S2', 0)}`",
                f"- **Pareto Token Uplift:** `{tok_str}`",
                f"- **Pareto USD Uplift:** `{usd_str}`",
                f"- **Missed-SmartScript Count:** `{cockpit.get('missed_smartscript_count', 0)}`",
                f"- **Newly Crystallized SmartScripts:** `{cockpit.get('newly_crystallized_count', 0)}` ({names_str})",
            ]
        )

    lines.extend([""])
    return "\n".join(lines)


def _status_color(status: str) -> str:
    if status in {"PASS", "CONFIRMED"}:
        return "#16a34a"
    if status in {"FAIL", "FALSIFIED"}:
        return "#dc2626"
    return "#d97706"


def render_foom_scorecard_html(payload: Mapping[str, Any]) -> str:
    """Render self-contained Zero-CDN inline-SVG ``foom_scorecard.html``."""
    verdict = str(payload.get("verdict") or "PENDING")
    checks = payload.get("checks") if isinstance(payload.get("checks"), Sequence) else []
    gen_utc = str(payload.get("generated_at_utc") or UNMEASURED)
    head_sha = str(payload.get("expected_head_sha") or UNMEASURED)
    verdict_color = _status_color(verdict)

    bar_rows: list[str] = []
    svg_height = max(60, len(checks) * 34 + 24)
    for idx, chk in enumerate(checks):
        if not isinstance(chk, Mapping):
            continue
        y = 18 + idx * 34
        name = html.escape(str(chk.get("name") or ""))
        status = str(chk.get("status") or UNMEASURED)
        color = _status_color(status)
        bar_w = 180 if status == "PASS" else (90 if status == UNMEASURED else 45)
        bar_rows.append(
            f'<text x="8" y="{y + 15}" fill="#e2e8f0" font-size="12" font-family="monospace">{name}</text>'
            f'<rect x="260" y="{y + 3}" width="180" height="14" rx="3" fill="#1e293b" />'
            f'<rect x="260" y="{y + 3}" width="{bar_w}" height="14" rx="3" fill="{color}" />'
            f'<text x="452" y="{y + 15}" fill="{color}" font-size="12" font-family="monospace">{html.escape(status)}</text>'
        )

    table_rows: list[str] = []
    for chk in checks:
        if not isinstance(chk, Mapping):
            continue
        name = html.escape(str(chk.get("name") or ""))
        measured = chk.get("measured")
        measured_str = html.escape(UNMEASURED if measured is None else f"{measured:.4f}")
        rule_str = html.escape(f"{chk.get('comparator', '')} {chk.get('threshold', '')}")
        status = str(chk.get("status") or UNMEASURED)
        color = _status_color(status)
        table_rows.append(
            f"<tr><td><code>{name}</code></td><td><code>{measured_str}</code></td>"
            f"<td><code>{rule_str}</code></td>"
            f'<td style="color:{color};font-weight:700">{html.escape(status)}</td></tr>'
        )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Fractalpus Honest FOOM Scorecard</title>\n"
        "<style>"
        "body{background:#0f172a;color:#e2e8f0;font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;}"
        "table{width:100%;border-collapse:collapse;margin-top:1rem;}"
        "th,td{border:1px solid #334155;padding:0.5rem 0.75rem;text-align:left;}"
        "th{background:#1e293b;}"
        ".badge{display:inline-block;padding:0.25rem 0.75rem;border-radius:999px;font-weight:700;color:#fff;}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<h1>Fractalpus Honest FOOM Scorecard</h1>\n"
        f'<p>Verdict: <span class="badge" style="background:{verdict_color}">{html.escape(verdict)}</span></p>\n'
        f"<p>Generated UTC: <code>{html.escape(gen_utc)}</code> | "
        f"Expected HEAD: <code>{html.escape(head_sha)}</code></p>\n"
        f'<svg viewBox="0 0 560 {svg_height}" width="100%" role="img" aria-label="FOOM Gate Status Chart">'
        + "".join(bar_rows)
        + "</svg>\n"
        "<table>\n"
        "<thead><tr><th>Gate</th><th>Measured</th><th>Rule</th><th>Status</th></tr></thead>\n"
        "<tbody>\n"
        + "\n".join(table_rows)
        + "\n</tbody>\n</table>\n"
        "<p><small>Compiled strictly from measured .ops/ ledgers and verified sealed receipts. Zero external CDNs.</small></p>\n"
        "</body>\n</html>\n"
    )


def compile_foom_receipt(
    ops_dir: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
    out_md: Path | str | None = None,
    out_html: Path | str | None = None,
    receipt_paths: Sequence[Path | str] | None = None,
    expected_head_sha: str | None = None,
    thresholds: Mapping[str, Any] | None = None,
    strict_sealed: bool = True,
) -> dict[str, Any]:
    """Compile honest ``FOOM_RECEIPT.md`` and ``foom_scorecard.html``."""
    resolved_root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    resolved_ops = Path(ops_dir).expanduser() if ops_dir is not None else (resolved_root / ".ops")
    md_target = (
        Path(out_md).expanduser()
        if out_md is not None
        else (resolved_ops / DEFAULT_FOOM_MD_FILENAME)
    )
    html_target = (
        Path(out_html).expanduser()
        if out_html is not None
        else (resolved_ops / DEFAULT_FOOM_HTML_FILENAME)
    )

    sealed = _load_sealed_receipts(
        receipt_paths,
        expected_head_sha=expected_head_sha,
        strict_sealed=strict_sealed,
    )
    metrics = collect_scoreboard_metrics(resolved_ops, head_sha=expected_head_sha)
    raw_cockpit = metrics.get("smartscript_adoption_cockpit")
    if not isinstance(raw_cockpit, Mapping) or str(raw_cockpit.get("status") or UNMEASURED) == UNMEASURED:
        from fractalpus.vitals.live_hud_receipt_generator import (
            generate_smartscript_adoption_cockpit,
        )

        cockpit_repo = resolved_ops.parent if resolved_ops.name == ".ops" else resolved_root
        metrics = dict(metrics)
        metrics["smartscript_adoption_cockpit"] = generate_smartscript_adoption_cockpit(cockpit_repo)
    payload = evaluate_foom_thresholds(
        metrics,
        thresholds=thresholds,
        sealed_receipts=sealed,
        expected_head_sha=expected_head_sha,
    )
    md_text = render_foom_receipt_markdown(payload)
    html_text = render_foom_scorecard_html(payload)
    _atomic_write_text(md_target, md_text)
    _atomic_write_text(html_target, html_text)
    return {
        "status": "ok",
        "verdict": payload["verdict"],
        "out_md": str(md_target),
        "out_html": str(html_target),
        "payload": payload,
    }
