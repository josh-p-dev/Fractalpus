"""Thin cartridge-layer adapter over canonical ``fractalpus.capsules.genius_capsule_v1``.

Converges onto ``GeniusCapsuleV1`` (``schema_version = "genius_capsule.v1"``)
with ZERO duplicate capsule schema or dataclass definitions.

Provides consent-gated, privacy-scrubbed repo-to-repo harvesting and import for:
- Active squads (``.ops/specialization/squads.jsonl``)
- Arrival Tablets (``.ops/rsi/compiled_arrival_tablets.json``, ``.ops/epistemic/*.json``,
  ``.ops/arrival_tablets/*.json``)
- Verified SmartScripts (``.ops/smartscripts/*.json``, ``smartscripts/*.json``)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION,
    MAX_ARRIVAL_TABLET_BYTES,
    CapsuleValidationError,
    FederationConsentBlockedError,
    GeniusCapsuleError,
    GeniusCapsuleV1,
    canonical_json_bytes,
    load_genius_capsule,
    pack_genius_capsule,
    save_genius_capsule,
    verify_capsule,
)
from fractalpus.topology_ledger import canonical_json_sha256

GENIUS_CAPSULE_FILE_SUFFIX: str = ".fractalpus-genius-capsule.json"

_ALLOWED_CONSENT_STATES: frozenset[str] = frozenset({"granted", "opt_in"})
_INACTIVE_SQUAD_STATUSES: frozenset[str] = frozenset(
    {"shadow", "retired", "archived", "disabled", "inactive"}
)
_REJECTED_SMARTSCRIPT_STATUSES: frozenset[str] = frozenset(
    {"draft", "unverified", "rejected", "failed", "shadow", "disabled"}
)
_ACCEPTED_SMARTSCRIPT_STATUSES: frozenset[str] = frozenset(
    {"active", "graduated", "verified", "enabled"}
)
_CURATED_SMARTSCRIPT_FILES: frozenset[str] = frozenset(
    {"active_templates.json", "graduated_templates.json"}
)
_VALID_STRATEGIES: tuple[str, ...] = (
    "union",
    "prefer_imported",
    "prefer_existing",
    "prefer_higher_score",
)

__all__ = [
    "GENIUS_CAPSULE_SCHEMA_VERSION",
    "GENIUS_CAPSULE_FILE_SUFFIX",
    "MAX_ARRIVAL_TABLET_BYTES",
    "GeniusCapsuleV1",
    "GeniusCapsuleReport",
    "export_genius_capsule",
    "import_genius_capsule",
]


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "genius-capsule"


def _tablet_key(rec: Mapping[str, Any]) -> str:
    for field_name in ("tablet_id", "id", "name"):
        val = rec.get(field_name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return canonical_json_sha256(dict(rec))


def _read_consent_state(
    repo_root: Path,
    *,
    consent_override: str | None = None,
) -> tuple[str, bool, str]:
    """Return ``(consent_state, allowed, blocked_reason)`` for *repo_root*.

    Checks ``<repo>/.ops/fractalpus.json`` first, then ``<repo>/fractalpus.config.json``.
    Fails closed when missing, unreadable, or outside ``{"granted", "opt_in"}``.
    """
    if consent_override is not None:
        norm = str(consent_override).strip().lower()
        if norm in _ALLOWED_CONSENT_STATES:
            return norm, True, ""
        return (
            norm or "missing",
            False,
            f"federation consent_override {norm or 'empty'!r} is not in allowed states {sorted(_ALLOWED_CONSENT_STATES)}",
        )

    for rel in (Path(".ops") / "fractalpus.json", Path("fractalpus.config.json")):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return (
                "unreadable",
                False,
                f"Failed to parse federation consent config at {rel.as_posix()}: {exc}",
            )
        if not isinstance(data, Mapping):
            continue
        fed = data.get("federation")
        if not isinstance(fed, Mapping) or "consent_state" not in fed:
            continue
        raw_state = fed.get("consent_state")
        if not isinstance(raw_state, str):
            return (
                "invalid",
                False,
                f"federation.consent_state in {rel.as_posix()} must be a string",
            )
        norm = raw_state.strip().lower()
        if norm in _ALLOWED_CONSENT_STATES:
            return norm, True, ""
        return (
            norm or "missing",
            False,
            f"federation.consent_state is {norm or 'missing'!r}; export/import requires 'granted' or 'opt_in'",
        )

    return (
        "missing",
        False,
        "federation.consent_state is missing from .ops/fractalpus.json and fractalpus.config.json (fail-closed)",
    )


def _normalize_canonical_consent(consent_state: str) -> str:
    """Map ``opt_in`` -> ``granted`` for ``genius_capsule_v1.check_federation_consent``."""
    return "granted" if consent_state in _ALLOWED_CONSENT_STATES else consent_state


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8-sig") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            if isinstance(parsed, Mapping):
                records.append(dict(parsed))
    return records


def _write_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(dict(rec), sort_keys=True, ensure_ascii=True)
        for rec in records
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8", newline="\n")
    tmp.replace(path)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(data), sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(serialized, encoding="utf-8", newline="\n")
    tmp.replace(path)


def _harvest_active_squads(
    repo_root: Path,
    *,
    include_shadow_squads: bool = False,
) -> list[dict[str, Any]]:
    squads_path = repo_root / ".ops" / "specialization" / "squads.jsonl"
    raw = _read_jsonl(squads_path)
    out: list[dict[str, Any]] = []
    for rec in raw:
        if not include_shadow_squads:
            if rec.get("shadow_only") is True:
                continue
            status = str(rec.get("status", "")).strip().lower()
            state = str(rec.get("state", "")).strip().lower()
            if status in _INACTIVE_SQUAD_STATUSES or state in _INACTIVE_SQUAD_STATUSES:
                continue
        out.append(rec)
    return out


def _extract_tablets_from_payload(data: Any) -> list[dict[str, Any]]:
    extracted: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, Mapping):
                extracted.append(dict(item))
    elif isinstance(data, Mapping):
        for key in ("tablets", "arrival_tablets", "items", "records"):
            inner = data.get(key)
            if isinstance(inner, list):
                for item in inner:
                    if isinstance(item, Mapping):
                        extracted.append(dict(item))
                return extracted
        if "tablet_id" in data or "id" in data:
            extracted.append(dict(data))
    return extracted


def _harvest_arrival_tablets(repo_root: Path) -> list[dict[str, Any]]:
    candidate_files: list[Path] = []
    seen_files: set[Path] = set()

    def _add_file(p: Path) -> None:
        if not p.is_file():
            return
        resolved = p.resolve()
        if resolved not in seen_files:
            seen_files.add(resolved)
            candidate_files.append(p)

    _add_file(repo_root / ".ops" / "rsi" / "compiled_arrival_tablets.json")
    for directory in (
        repo_root / ".ops" / "epistemic",
        repo_root / ".ops" / "arrival_tablets",
    ):
        if directory.is_dir():
            for fp in sorted(directory.glob("*.json")):
                _add_file(fp)

    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for fp in candidate_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        for rec in _extract_tablets_from_payload(data):
            key = _tablet_key(rec)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            deduped.append(rec)
    return deduped


def _is_verified_smartscript(rec: Mapping[str, Any], *, from_curated_file: bool) -> bool:
    if rec.get("verified") is False or rec.get("validated") is False:
        return False
    status = str(rec.get("status", "")).strip().lower()
    if status in _REJECTED_SMARTSCRIPT_STATUSES:
        return False
    if rec.get("verified") is True or rec.get("validated") is True:
        return True
    if status in _ACCEPTED_SMARTSCRIPT_STATUSES:
        return True
    if from_curated_file:
        return True
    return False


def _harvest_smartscripts(
    repo_root: Path,
    *,
    require_verified_smartscripts: bool = True,
) -> list[dict[str, Any]]:
    from .composer import _smartscript_key

    candidate_files: list[Path] = []
    seen_files: set[Path] = set()

    for directory in (
        repo_root / ".ops" / "smartscripts",
        repo_root / "smartscripts",
    ):
        if not directory.is_dir():
            continue
        for fp in sorted(directory.glob("*.json")):
            if not fp.is_file():
                continue
            resolved = fp.resolve()
            if resolved not in seen_files:
                seen_files.add(resolved)
                candidate_files.append(fp)

    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for fp in candidate_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        from_curated = fp.name.lower() in _CURATED_SMARTSCRIPT_FILES
        raw_items: list[dict[str, Any]] = []
        if isinstance(data, list):
            raw_items = [dict(i) for i in data if isinstance(i, Mapping)]
        elif isinstance(data, Mapping):
            extracted = False
            for list_key in ("templates", "items", "scripts", "smartscripts", "records"):
                inner = data.get(list_key)
                if isinstance(inner, list):
                    raw_items = [dict(i) for i in inner if isinstance(i, Mapping)]
                    extracted = True
                    break
            if not extracted:
                raw_items = [dict(data)]

        for rec in raw_items:
            if require_verified_smartscripts and not _is_verified_smartscript(
                rec, from_curated_file=from_curated
            ):
                continue
            key = _smartscript_key(rec)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            deduped.append(rec)
    return deduped


def _build_portal(slug: str, smartscripts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build a minimal valid ``smartscript.v2`` DAG portal."""
    return {
        "schema_version": "smartscript.v2",
        "plan_id": f"{slug}-portal",
        "metadata": {
            "source": "fractalpus.cartridges.genius_capsule",
            "smartscript_count": len(smartscripts),
        },
        "nodes": [
            {
                "id": "verify_triad",
                "kind": "det",
                "depends_on": [],
                "spec": {
                    "command": "python -m fractalpus.cartridges list",
                    "effect_class": "pure",
                    "idempotent": True,
                },
            }
        ],
        "topo_order": ["verify_triad"],
    }


def _build_compact_arrival_tablet(
    tablets: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build an Arrival Tablet payload strictly ``<= MAX_ARRIVAL_TABLET_BYTES``."""
    full_candidate: dict[str, Any] = {
        "schema_version": "arrival_tablet.v1",
        "count": len(tablets),
        "tablets": [dict(t) for t in tablets],
    }
    try:
        if len(canonical_json_bytes(full_candidate)) <= MAX_ARRIVAL_TABLET_BYTES:
            return full_candidate
    except CapsuleValidationError:
        pass
    return {
        "schema_version": "arrival_tablet.v1",
        "count": len(tablets),
        "truncated_in_envelope": True,
        "tablet_ids": [_tablet_key(t)[:64] for t in tablets[:24]],
    }


@dataclass(frozen=True)
class GeniusCapsuleReport:
    """Outcome receipt for Genius Capsule repo-to-repo export or import."""

    ok: bool
    action: str
    consent_state: str = ""
    blocked_reason: str = ""
    capsule_id: str = ""
    merkle_root: str = ""
    capsule_path: str = ""
    target_repo_root: str = ""
    squads_count: int = 0
    arrival_tablets_count: int = 0
    smartscripts_count: int = 0
    squads_added: int = 0
    squads_updated: int = 0
    squads_skipped: int = 0
    tablets_added: int = 0
    tablets_updated: int = 0
    tablets_skipped: int = 0
    smartscripts_added: int = 0
    smartscripts_updated: int = 0
    smartscripts_skipped: int = 0
    privacy_redactions_count: int = 0
    merkle_valid: bool | None = None
    signature_valid: bool | None = None
    violations: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "action": str(self.action),
            "consent_state": str(self.consent_state),
            "blocked_reason": str(self.blocked_reason),
            "capsule_id": str(self.capsule_id),
            "merkle_root": str(self.merkle_root),
            "capsule_path": str(self.capsule_path),
            "target_repo_root": str(self.target_repo_root),
            "squads_count": int(self.squads_count),
            "arrival_tablets_count": int(self.arrival_tablets_count),
            "smartscripts_count": int(self.smartscripts_count),
            "squads_added": int(self.squads_added),
            "squads_updated": int(self.squads_updated),
            "squads_skipped": int(self.squads_skipped),
            "tablets_added": int(self.tablets_added),
            "tablets_updated": int(self.tablets_updated),
            "tablets_skipped": int(self.tablets_skipped),
            "smartscripts_added": int(self.smartscripts_added),
            "smartscripts_updated": int(self.smartscripts_updated),
            "smartscripts_skipped": int(self.smartscripts_skipped),
            "privacy_redactions_count": int(self.privacy_redactions_count),
            "merkle_valid": None if self.merkle_valid is None else bool(self.merkle_valid),
            "signature_valid": None if self.signature_valid is None else bool(self.signature_valid),
            "violations": [dict(v) for v in self.violations],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GeniusCapsuleReport:
        raw_violations = data.get("violations", ())
        violations: list[dict[str, str]] = []
        if isinstance(raw_violations, (list, tuple)):
            for item in raw_violations:
                if isinstance(item, Mapping):
                    violations.append(
                        {
                            "code": str(item.get("code", "")),
                            "path": str(item.get("path", "$")),
                            "detail": str(item.get("detail", "")),
                        }
                    )
        mv = data.get("merkle_valid")
        sv = data.get("signature_valid")
        return cls(
            ok=bool(data.get("ok", False)),
            action=str(data.get("action", "")),
            consent_state=str(data.get("consent_state", "")),
            blocked_reason=str(data.get("blocked_reason", "")),
            capsule_id=str(data.get("capsule_id", "")),
            merkle_root=str(data.get("merkle_root", "")),
            capsule_path=str(data.get("capsule_path", "")),
            target_repo_root=str(data.get("target_repo_root", "")),
            squads_count=int(data.get("squads_count", 0)),
            arrival_tablets_count=int(data.get("arrival_tablets_count", 0)),
            smartscripts_count=int(data.get("smartscripts_count", 0)),
            squads_added=int(data.get("squads_added", 0)),
            squads_updated=int(data.get("squads_updated", 0)),
            squads_skipped=int(data.get("squads_skipped", 0)),
            tablets_added=int(data.get("tablets_added", 0)),
            tablets_updated=int(data.get("tablets_updated", 0)),
            tablets_skipped=int(data.get("tablets_skipped", 0)),
            smartscripts_added=int(data.get("smartscripts_added", 0)),
            smartscripts_updated=int(data.get("smartscripts_updated", 0)),
            smartscripts_skipped=int(data.get("smartscripts_skipped", 0)),
            privacy_redactions_count=int(data.get("privacy_redactions_count", 0)),
            merkle_valid=None if mv is None else bool(mv),
            signature_valid=None if sv is None else bool(sv),
            violations=tuple(violations),
        )


def export_genius_capsule(
    repo_root: Path | str,
    out_path: Path | str,
    *,
    name: str = "",
    domain_pack: str = "general",
    publisher_id: str = "local",
    include_shadow_squads: bool = False,
    require_verified_smartscripts: bool = True,
    consent_override: str | None = None,
    signing_key: bytes | str | None = None,
    key_id: str = "default",
) -> GeniusCapsuleReport:
    """Harvest, scrub, pack via canonical ``GeniusCapsuleV1``, verify zero leaks, and save."""
    from .packager import _merge_reports, find_privacy_leaks, scrub_structure, scrub_text

    root = Path(repo_root)
    consent_state, allowed, blocked_reason = _read_consent_state(
        root, consent_override=consent_override
    )
    if not allowed:
        return GeniusCapsuleReport(
            ok=False,
            action="export",
            consent_state=consent_state,
            blocked_reason=blocked_reason,
            capsule_path=str(out_path),
            violations=(
                {
                    "code": "FEDERATION_CONSENT_REQUIRED",
                    "path": "$.federation.consent_state",
                    "detail": blocked_reason,
                },
            ),
        )

    raw_squads = _harvest_active_squads(
        root, include_shadow_squads=include_shadow_squads
    )
    raw_tablets = _harvest_arrival_tablets(root)
    raw_smartscripts = _harvest_smartscripts(
        root, require_verified_smartscripts=require_verified_smartscripts
    )

    squads, rep_squads = scrub_structure(raw_squads)
    tablets, rep_tablets = scrub_structure(raw_tablets)
    smartscripts, rep_scripts = scrub_structure(raw_smartscripts)

    title_raw = name.strip() or "Genius Capsule"
    title, rep_name = scrub_text(title_raw)
    slug = _slugify(title)

    merged_report = _merge_reports((rep_squads, rep_tablets, rep_scripts, rep_name))

    arrival_tablet = _build_compact_arrival_tablet(tablets)
    portal = _build_portal(slug, smartscripts)
    squad_cartridge: dict[str, Any] = {
        "squad_id": f"{slug}-squads",
        "cartridges": list(squads),
        "parameters": {
            "verified_smartscripts": list(smartscripts),
            "arrival_tablets": list(tablets),
        },
    }
    verifier_spec: dict[str, Any] = {
        "verifier_id": "cartridge-genius-capsule-verifier",
        "command": ["python", "-m", "fractalpus.cartridges", "import-genius"],
        "expected_exit_code": 0,
    }

    try:
        capsule = pack_genius_capsule(
            arrival_tablet=arrival_tablet,
            portal=portal,
            squad_cartridge=squad_cartridge,
            verifier_spec=verifier_spec,
            title=title,
            domain_pack=domain_pack,
            publisher_id=publisher_id,
            scope="cross_project",
            scrub=True,
            signing_key=signing_key,
            key_id=key_id,
            consent_state=_normalize_canonical_consent(consent_state),
        )
    except (FederationConsentBlockedError, GeniusCapsuleError) as exc:
        return GeniusCapsuleReport(
            ok=False,
            action="export",
            consent_state=consent_state,
            blocked_reason=str(exc),
            capsule_path=str(out_path),
            violations=(
                {
                    "code": type(exc).__name__.upper(),
                    "path": "$",
                    "detail": str(exc),
                },
            ),
        )

    # Extra Bucket-A privacy leak scan (fail closed, write NO file if leaks survive)
    leaks = find_privacy_leaks(capsule.to_dict())
    if leaks:
        return GeniusCapsuleReport(
            ok=False,
            action="export",
            consent_state=consent_state,
            blocked_reason=f"Privacy leak scan found {len(leaks)} surviving leak(s)",
            capsule_id=capsule.capsule_id,
            merkle_root=capsule.merkle_root,
            capsule_path=str(out_path),
            squads_count=len(squads),
            arrival_tablets_count=len(tablets),
            smartscripts_count=len(smartscripts),
            privacy_redactions_count=merged_report.redactions_count
            + int(capsule.hygiene_attestation.get("redactions_count", 0)),
            merkle_valid=True,
            violations=tuple(leaks),
        )

    save_genius_capsule(capsule, out_path)
    total_redactions = merged_report.redactions_count + int(
        capsule.hygiene_attestation.get("redactions_count", 0)
    )
    return GeniusCapsuleReport(
        ok=True,
        action="export",
        consent_state=consent_state,
        capsule_id=capsule.capsule_id,
        merkle_root=capsule.merkle_root,
        capsule_path=str(Path(out_path)),
        squads_count=len(squads),
        arrival_tablets_count=len(tablets),
        smartscripts_count=len(smartscripts),
        privacy_redactions_count=total_redactions,
        merkle_valid=True,
        signature_valid=True if signing_key is not None else None,
        violations=(),
    )


def import_genius_capsule(
    capsule_path: Path | str,
    target_repo_root: Path | str,
    *,
    strategy: str = "union",
    consent_override: str | None = None,
    signing_key: bytes | str | None = None,
    require_signature: bool = False,
) -> GeniusCapsuleReport:
    """Verify consent, canonical ``GeniusCapsuleV1``, and Bucket-A privacy; then merge."""
    from .composer import _merge_records, _smartscript_key, _squad_key
    from .packager import find_privacy_leaks

    cpath = Path(capsule_path)
    target = Path(target_repo_root)

    norm_strategy = str(strategy or "").strip().lower()
    if norm_strategy not in _VALID_STRATEGIES:
        return GeniusCapsuleReport(
            ok=False,
            action="import",
            blocked_reason=f"Unsupported merge strategy {strategy!r}",
            capsule_path=str(cpath),
            target_repo_root=str(target),
            violations=(
                {
                    "code": "INVALID_STRATEGY",
                    "path": "$.strategy",
                    "detail": f"Expected one of {_VALID_STRATEGIES}",
                },
            ),
        )

    consent_state, allowed, blocked_reason = _read_consent_state(
        target, consent_override=consent_override
    )
    if not allowed:
        return GeniusCapsuleReport(
            ok=False,
            action="import",
            consent_state=consent_state,
            blocked_reason=blocked_reason,
            capsule_path=str(cpath),
            target_repo_root=str(target),
            violations=(
                {
                    "code": "FEDERATION_CONSENT_REQUIRED",
                    "path": "$.federation.consent_state",
                    "detail": blocked_reason,
                },
            ),
        )

    try:
        capsule = load_genius_capsule(cpath)
    except (CapsuleValidationError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        return GeniusCapsuleReport(
            ok=False,
            action="import",
            consent_state=consent_state,
            blocked_reason=f"Failed to load capsule: {exc}",
            capsule_path=str(cpath),
            target_repo_root=str(target),
            violations=(
                {
                    "code": "CAPSULE_LOAD_ERROR",
                    "path": "$",
                    "detail": str(exc),
                },
            ),
        )

    verdict = verify_capsule(
        capsule,
        signing_key=signing_key,
        require_signature=require_signature,
    )
    violations: list[dict[str, str]] = []
    if not verdict.valid:
        for reason in verdict.reasons:
            violations.append(
                {
                    "code": "CAPSULE_VERIFICATION_FAILED",
                    "path": "$",
                    "detail": str(reason),
                }
            )
        for v in verdict.violations:
            violations.append(
                {
                    "code": str(v.get("code", "HYGIENE_VIOLATION")),
                    "path": str(v.get("path", "$")),
                    "detail": str(v.get("detail", str(v))),
                }
            )

    leaks = find_privacy_leaks(capsule.to_dict())
    for leak in leaks:
        violations.append(
            {
                "code": str(leak.get("code") or "PRIVACY_LEAK"),
                "path": str(leak.get("path") or "$"),
                "detail": str(leak.get("detail") or "Privacy leak detected"),
            }
        )

    if violations:
        return GeniusCapsuleReport(
            ok=False,
            action="import",
            consent_state=consent_state,
            blocked_reason=f"Capsule verification failed with {len(violations)} violation(s)",
            capsule_id=capsule.capsule_id,
            merkle_root=capsule.merkle_root,
            capsule_path=str(cpath),
            target_repo_root=str(target),
            merkle_valid=verdict.valid and not any("merkle" in r.lower() for r in verdict.reasons),
            signature_valid=(
                verdict.signature_valid
                if (capsule.signature is not None or require_signature)
                else None
            ),
            violations=tuple(violations),
        )

    # Extract triad artifacts from canonical GeniusCapsuleV1 sections
    sq_section = capsule.squad_cartridge
    params = sq_section.get("parameters") if isinstance(sq_section.get("parameters"), Mapping) else {}
    incoming_squads = [
        dict(i)
        for i in sq_section.get("cartridges", ())
        if isinstance(i, Mapping)
    ]
    raw_tablets = params.get("arrival_tablets")
    if not isinstance(raw_tablets, list):
        raw_tablets = capsule.arrival_tablet.get("tablets", [])
    incoming_tablets = [dict(i) for i in raw_tablets if isinstance(i, Mapping)]
    raw_scripts = params.get("verified_smartscripts", [])
    incoming_scripts = [dict(i) for i in raw_scripts if isinstance(i, Mapping)]

    squads_path = target / ".ops" / "specialization" / "squads.jsonl"
    merged_squads, sq_added, sq_updated, sq_skipped = _merge_records(
        _read_jsonl(squads_path),
        incoming_squads,
        key_fn=_squad_key,
        strategy=norm_strategy,
    )

    tablets_path = target / ".ops" / "rsi" / "compiled_arrival_tablets.json"
    existing_tablets: list[dict[str, Any]] = []
    if tablets_path.is_file():
        try:
            tdata = json.loads(tablets_path.read_text(encoding="utf-8-sig"))
            existing_tablets = _extract_tablets_from_payload(tdata)
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing_tablets = []
    merged_tablets, tb_added, tb_updated, tb_skipped = _merge_records(
        existing_tablets,
        incoming_tablets,
        key_fn=_tablet_key,
        strategy=norm_strategy,
    )

    scripts_path = target / ".ops" / "smartscripts" / "imported_templates.json"
    existing_scripts: list[dict[str, Any]] = []
    if scripts_path.is_file():
        try:
            sdata = json.loads(scripts_path.read_text(encoding="utf-8-sig"))
            if isinstance(sdata, list):
                existing_scripts = [dict(i) for i in sdata if isinstance(i, Mapping)]
            elif isinstance(sdata, Mapping):
                for lk in ("templates", "items", "scripts", "smartscripts", "records"):
                    inner = sdata.get(lk)
                    if isinstance(inner, list):
                        existing_scripts = [dict(i) for i in inner if isinstance(i, Mapping)]
                        break
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing_scripts = []
    merged_scripts, ss_added, ss_updated, ss_skipped = _merge_records(
        existing_scripts,
        incoming_scripts,
        key_fn=_smartscript_key,
        strategy=norm_strategy,
    )

    _write_jsonl(squads_path, merged_squads)
    _atomic_write_json(
        tablets_path,
        {
            "schema_version": GENIUS_CAPSULE_SCHEMA_VERSION,
            "tablets": merged_tablets,
        },
    )
    _atomic_write_json(
        scripts_path,
        {
            "schema_version": GENIUS_CAPSULE_SCHEMA_VERSION,
            "templates": merged_scripts,
        },
    )

    return GeniusCapsuleReport(
        ok=True,
        action="import",
        consent_state=consent_state,
        capsule_id=capsule.capsule_id,
        merkle_root=capsule.merkle_root,
        capsule_path=str(cpath),
        target_repo_root=str(target),
        squads_count=len(incoming_squads),
        arrival_tablets_count=len(incoming_tablets),
        smartscripts_count=len(incoming_scripts),
        squads_added=sq_added,
        squads_updated=sq_updated,
        squads_skipped=sq_skipped,
        tablets_added=tb_added,
        tablets_updated=tb_updated,
        tablets_skipped=tb_skipped,
        smartscripts_added=ss_added,
        smartscripts_updated=ss_updated,
        smartscripts_skipped=ss_skipped,
        privacy_redactions_count=int(
            capsule.hygiene_attestation.get("redactions_count", 0)
        ),
        merkle_valid=True,
        signature_valid=(
            verdict.signature_valid
            if (capsule.signature is not None or require_signature)
            else None
        ),
        violations=(),
    )
