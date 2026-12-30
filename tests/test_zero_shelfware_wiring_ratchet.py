"""Permanent Zero-Shelfware organ wiring ratchet (#4479).

Fails closed if any non-exempt organ in ``fractalpus/`` or ``fractalpus-native/``
is unreachable from a live non-test entrypoint, lacks real downstream consumption,
uses dead ``sys.modules.get``-only wiring, or emits invalid ledger provenance.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_gate_module():
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_organ_wiring as mod

    return mod


def test_zero_shelfware_full_audit_ratchet() -> None:
    cow = _load_gate_module()
    report = cow.audit_organ_wiring(REPO_ROOT, full_audit=True, emit_ledger=False)

    assert report["parse_errors"] == [], (
        "Organ wiring audit encountered parse errors:\n"
        + "\n".join(
            f"  - {err.get('file')}: {err.get('error')}"
            for err in report["parse_errors"]
        )
    )
    findings = report["findings"]
    assert report["counts"]["findings"] == 0, (
        f"Expected 0 organ wiring findings, found {report['counts']['findings']}:\n"
        + "\n".join(
            f"  - ({f.get('rule')}, {f.get('file')}, {f.get('organ_id', '')})"
            for f in findings
        )
    )
    assert report["passed"] is True
