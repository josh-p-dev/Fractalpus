"""Cross-repo ``GeniusCapsuleV1`` packager for SmartScripts, Jev packs, Arrival Tablets, plans, and specialist deltas.

Wraps the canonical :mod:`fractalpus.capsules.genius_capsule_v1` and
:mod:`fractalpus.tablets_federated.scrubber` primitives so every exported
archive is:
- Content-addressed (``capsule_id = sha256:...``) with a SHA-256 Merkle root
  and per-artifact SHA-256 hashes.
- Optionally HMAC-SHA256-signed (enforced when ``require_signature=True``).
- Airgap-scrubbed (zero secrets, zero local user paths, zero private prompt
  leaks) and verified fail-closed before unpacking into a target repository.

Pure Python 3.10+ stdlib + internal Fractalpus imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from fractalpus.capsules.genius_capsule_v1 import (
    MAX_ARRIVAL_TABLET_BYTES,
    CapsuleHygieneError,
    FederationConsentBlockedError,
    GeniusCapsuleError,
    GeniusCapsuleV1,
    canonical_json_bytes,
    inspect_capsule,
    load_genius_capsule,
    pack_genius_capsule,
    save_genius_capsule,
    verify_capsule,
)
from fractalpus.contracts.schema_contracts import freeze_contract
from fractalpus.pilots.specialize.specialist_forge import (
    SpecialistSpec,
    validate_disjoint_globs,
)
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION
from fractalpus.tablets_federated.scrubber import (
    scan_tablet_hygiene,
    scrub_tablet_payload,
)

HANDOFF_CAPSULE_FORMAT_VERSION = "handoff_capsule.v1"

_ACCEPTED_SMARTSCRIPT_STATUSES: frozenset[str] = frozenset(
    {"active", "graduated", "verified", "enabled", "validated"}
)
_REJECTED_SMARTSCRIPT_STATUSES: frozenset[str] = frozenset(
    {
        "draft",
        "unverified",
        "rejected",
        "failed",
        "shadow",
        "disabled",
        "degraded",
        "quarantined",
        "retired",
        "deprecated",
        "invalid",
    }
)
_ACTIVE_SPECIALIST_STATES: frozenset[str] = frozenset(
    {"active", "promoted", "enabled", "graduated"}
)
_INACTIVE_SPECIALIST_STATUSES: frozenset[str] = frozenset(
    {"shadow", "retired", "archived", "disabled", "inactive", "superseded", "quarantined", "deprecated"}
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")

# Assemble marker patterns dynamically to avoid embedding raw tag literals.
_USER_REQ_TAG = "USER_" + "REQUEST"
_PRIVATE_PROMPT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_user_request_block",
        re.compile(
            r"<" + _USER_REQ_TAG + r">[\s\S]*?</" + _USER_REQ_TAG + r">",
            re.IGNORECASE,
        ),
        "Private user request block detected.",
    ),
    (
        "private_user_request_tag",
        re.compile(r"</?" + _USER_REQ_TAG + r">", re.IGNORECASE),
        "Private user request wrapper tag detected.",
    ),
    (
        "private_transcript_path",
        re.compile(
            r"(?:^|[^A-Za-z0-9_])\.system_gen"
            + "erated[\\\\/]+logs(?:[\\\\/]|$)",
            re.IGNORECASE,
        ),
        "Private conversation log directory path detected.",
    ),
    (
        "private_transcript_file",
        re.compile(
            r"\btranscript(?:_full)?\.jsonl\b",
            re.IGNORECASE,
        ),
        "Private conversation transcript filename detected.",
    ),
    (
        "private_prompt_marker",
        re.compile(
            r"\b(?:PRIVATE_PROMPT|RAW_PROMPT|SYSTEM_PROMPT_DUMP)\s*:[^\r\n]*",
            re.IGNORECASE,
        ),
        "Private prompt marker detected.",
    ),
)

_ARTIFACT_CATEGORIES: tuple[str, ...] = (
    "smartscripts",
    "jev_packs",
    "arrival_tablets",
    "plans",
    "specialist_deltas",
)


class HandoffCapsuleError(GeniusCapsuleError):
    """Base exception for handoff capsule packaging, verification, and import."""


class HandoffAirgapError(HandoffCapsuleError):
    """Raised when a handoff payload fails secret, local-path, or prompt-leak checks."""


class HandoffIntegrityError(HandoffCapsuleError):
    """Raised when SHA-256 hashes, Merkle root, capsule_id, or signature fail verification."""


class HandoffUnpackError(HandoffCapsuleError):
    """Raised when unpacking a verified capsule into a target repository fails."""


@dataclass(frozen=True)
class HandoffPackResult:
    """Structured result returned by :func:`pack_handoff_capsule`."""

    capsule_id: str
    schema_version: str
    format_version: str
    output_path: str | None
    bytes_written: int
    merkle_root: str
    artifact_hashes: dict[str, str]
    counts: dict[str, int]
    signed: bool
    redactions_count: int
    arrival_tablet_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "capsule_id": self.capsule_id,
            "schema_version": self.schema_version,
            "format_version": self.format_version,
            "output_path": self.output_path,
            "bytes_written": self.bytes_written,
            "merkle_root": self.merkle_root,
            "artifact_hashes": dict(self.artifact_hashes),
            "counts": dict(self.counts),
            "signed": self.signed,
            "redactions_count": self.redactions_count,
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
        }


@dataclass(frozen=True)
class HandoffVerifyResult:
    """Structured fail-closed verification result."""

    valid: bool
    status: str
    reasons: tuple[str, ...]
    violations: tuple[dict[str, Any], ...]
    capsule_id: str
    merkle_root: str
    artifact_hashes_valid: bool
    signature_valid: bool
    hygiene_clean: bool
    arrival_tablet_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "status": self.status,
            "reasons": list(self.reasons),
            "violations": [dict(v) for v in self.violations],
            "capsule_id": self.capsule_id,
            "merkle_root": self.merkle_root,
            "artifact_hashes_valid": self.artifact_hashes_valid,
            "signature_valid": self.signature_valid,
            "hygiene_clean": self.hygiene_clean,
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
        }


@dataclass(frozen=True)
class HandoffUnpackResult:
    """Structured result returned by :func:`unpack_handoff_capsule`."""

    ok: bool
    capsule_id: str
    target_repo: str
    dry_run: bool
    counts: dict[str, int]
    written_files: tuple[str, ...]
    receipt_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "capsule_id": self.capsule_id,
            "target_repo": self.target_repo,
            "dry_run": self.dry_run,
            "counts": dict(self.counts),
            "written_files": list(self.written_files),
            "receipt_path": self.receipt_path,
        }


def _sha256_hex(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def _safe_slug(raw: str, fallback: str = "item") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", str(raw).strip()).strip(".-_")
    if not cleaned:
        return fallback
    return cleaned[:96]


def _read_json_safe(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _scan_private_prompts_walk(
    obj: Any,
    field_path: str,
    violations: list[dict[str, Any]],
) -> None:
    if isinstance(obj, str):
        for code, pattern, detail in _PRIVATE_PROMPT_PATTERNS:
            if pattern.search(obj):
                violations.append(
                    {
                        "source": "handoff_airgap",
                        "code": code,
                        "field_path": field_path,
                        "detail": detail,
                    }
                )
        return
    if isinstance(obj, Mapping):
        for key, val in obj.items():
            key_str = str(key)
            _scan_private_prompts_walk(val, f"{field_path}.{key_str}" if field_path else key_str, violations)
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_private_prompts_walk(item, f"{field_path}[{idx}]", violations)


def _scrub_private_prompts_walk(obj: Any) -> tuple[Any, int]:
    if isinstance(obj, str):
        redactions = 0
        updated = obj
        for _code, pattern, _detail in _PRIVATE_PROMPT_PATTERNS:
            updated, count = pattern.subn("[REDACTED_PRIVATE_PROMPT]", updated)
            redactions += count
        return updated, redactions
    if isinstance(obj, Mapping):
        total = 0
        out: dict[str, Any] = {}
        for key, val in obj.items():
            cleaned, count = _scrub_private_prompts_walk(val)
            out[str(key)] = cleaned
            total += count
        return out, total
    if isinstance(obj, list):
        total = 0
        out_list: list[Any] = []
        for item in obj:
            cleaned, count = _scrub_private_prompts_walk(item)
            out_list.append(cleaned)
            total += count
        return out_list, total
    if isinstance(obj, tuple):
        total = 0
        out_items: list[Any] = []
        for item in obj:
            cleaned, count = _scrub_private_prompts_walk(item)
            out_items.append(cleaned)
            total += count
        return out_items, total
    return copy.deepcopy(obj), 0


def scan_handoff_airgap(
    payload: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> tuple[bool, tuple[dict[str, Any], ...]]:
    """Scan *payload* for secrets, local user paths, and private prompt leaks."""
    report = scan_tablet_hygiene(payload, forbidden_patterns=forbidden_patterns)
    violations: list[dict[str, Any]] = [v.to_dict() for v in report.violations]
    _scan_private_prompts_walk(payload, "", violations)
    return len(violations) == 0, tuple(violations)


def _harvest_smartscripts(repo_root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for rel_dir in (Path(".ops") / "smartscripts", Path("smartscripts")):
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name == "capability_index.json":
                continue
            # Versioned SmartScript directory: <id>/active.json + v<N>.manifest.json
            if entry.is_dir():
                active = _read_json_safe(entry / "active.json")
                if not isinstance(active, Mapping):
                    continue
                health = _read_json_safe(entry / "health.json")
                if isinstance(health, Mapping):
                    h_status = str(health.get("status", "enabled")).strip().lower()
                    if h_status in _REJECTED_SMARTSCRIPT_STATUSES or health.get("rollback_disabled") is True:
                        continue
                active_version = active.get("active_version", active.get("version"))
                manifest: Mapping[str, Any] | None = None
                if active_version is not None:
                    ver_num = str(active_version).lstrip("v")
                    loaded = _read_json_safe(entry / f"v{ver_num}.manifest.json")
                    if isinstance(loaded, Mapping):
                        manifest = loaded
                if manifest is None:
                    continue
                m_status = str(manifest.get("status") or active.get("status") or "active").strip().lower()
                if m_status in _REJECTED_SMARTSCRIPT_STATUSES or m_status not in _ACCEPTED_SMARTSCRIPT_STATUSES:
                    continue
                sid = str(manifest.get("id") or manifest.get("slug") or entry.name).strip()
                if not sid or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                record = copy.deepcopy(dict(manifest))
                record.setdefault("id", sid)
                record.setdefault("active_version", str(active_version))
                record.setdefault("status", m_status)
                results.append(record)
                continue

            if not entry.is_file() or entry.suffix.lower() != ".json":
                continue
            data = _read_json_safe(entry)
            if data is None:
                continue
            items = data if isinstance(data, list) else [data]
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                raw_status = item.get("status")
                if raw_status is None:
                    continue
                status = str(raw_status).strip().lower()
                if status in _REJECTED_SMARTSCRIPT_STATUSES or status not in _ACCEPTED_SMARTSCRIPT_STATUSES:
                    continue
                sid = str(item.get("id") or item.get("slug") or item.get("name") or entry.stem).strip()
                if not sid or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                record = copy.deepcopy(dict(item))
                record.setdefault("id", sid)
                record.setdefault("status", status)
                results.append(record)
    return results


def _harvest_jev_packs(repo_root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for rel_dir in (Path(".ops") / "jev", Path(".ops") / "jev_packs", Path("jev_packs")):
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.json")):
            data = _read_json_safe(path)
            if not isinstance(data, Mapping):
                continue
            pid = str(data.get("pack_id") or data.get("id") or data.get("name") or path.stem).strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            record = copy.deepcopy(dict(data))
            record.setdefault("pack_id", pid)
            results.append(record)
    return results


def _harvest_arrival_tablets(repo_root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    candidates: list[Path] = []
    compiled = repo_root / ".ops" / "rsi" / "compiled_arrival_tablets.json"
    if compiled.is_file():
        candidates.append(compiled)
    tablets_dir = repo_root / ".ops" / "arrival_tablets"
    if tablets_dir.is_dir():
        candidates.extend(sorted(tablets_dir.glob("*.json")))
    for path in candidates:
        data = _read_json_safe(path)
        if data is None:
            continue
        if isinstance(data, Mapping) and isinstance(data.get("tablets"), list):
            items = data["tablets"]
        elif isinstance(data, list):
            items = data
        else:
            items = [data]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if item.get("active") is False:
                continue
            tid = str(item.get("tablet_id") or item.get("id") or item.get("name") or path.stem).strip()
            if not tid or tid in seen_ids:
                continue
            seen_ids.add(tid)
            record = copy.deepcopy(dict(item))
            record.setdefault("tablet_id", tid)
            results.append(record)
    return results


def _harvest_plans(repo_root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for rel_dir in (Path(".ops") / "plans", Path("docs") / "plans"):
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix == ".json":
                data = _read_json_safe(path)
                if not isinstance(data, Mapping):
                    continue
                pid = str(data.get("plan_id") or data.get("id") or path.stem).strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                results.append(
                    {
                        "plan_id": pid,
                        "format": "json",
                        "content": copy.deepcopy(dict(data)),
                    }
                )
            elif suffix == ".md":
                try:
                    text = path.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    continue
                pid = path.stem.strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                results.append(
                    {
                        "plan_id": pid,
                        "format": "markdown",
                        "content": text,
                    }
                )
    return results


def _is_active_specialist_record(rec: Mapping[str, Any]) -> bool:
    """Require an explicit active lifecycle ``state`` (canonical) or ``status``."""
    raw = rec.get("state") if rec.get("state") is not None else rec.get("status")
    if raw is None:
        return False
    norm = str(raw).strip().lower()
    if norm in _INACTIVE_SPECIALIST_STATUSES:
        return False
    return norm in _ACTIVE_SPECIALIST_STATES


def _harvest_specialist_deltas(repo_root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for jsonl_path in (
        repo_root / ".ops" / "specialization" / "squads.jsonl",
        repo_root / ".ops" / "specialization" / "overlays.jsonl",
    ):
        if not jsonl_path.is_file():
            continue
        try:
            lines = jsonl_path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, Mapping):
                continue
            if not _is_active_specialist_record(rec):
                continue
            sid = str(
                rec.get("specialist_id")
                or rec.get("overlay_id")
                or rec.get("squad_id")
                or rec.get("role")
                or rec.get("role_id")
                or f"{jsonl_path.stem}-{idx}"
            ).strip()
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            record = copy.deepcopy(dict(rec))
            record.setdefault("specialist_id", sid)
            results.append(record)

    for rel_dir in (Path(".ops") / "specialists", Path(".ops") / "overlays"):
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.json")):
            data = _read_json_safe(path)
            if not isinstance(data, Mapping):
                continue
            if not _is_active_specialist_record(data):
                continue
            sid = str(
                data.get("specialist_id")
                or data.get("overlay_id")
                or data.get("role")
                or data.get("role_id")
                or data.get("name")
                or path.stem
            ).strip()
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            record = copy.deepcopy(dict(data))
            record.setdefault("specialist_id", sid)
            results.append(record)

    return results


def harvest_repo_artifacts(source_repo: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Harvest validated handoff artifacts from *source_repo* without reading secrets."""
    root = Path(source_repo)
    if not root.is_dir():
        raise HandoffCapsuleError(f"source_repo does not exist or is not a directory: {root}")
    return {
        "smartscripts": _harvest_smartscripts(root),
        "jev_packs": _harvest_jev_packs(root),
        "arrival_tablets": _harvest_arrival_tablets(root),
        "plans": _harvest_plans(root),
        "specialist_deltas": _harvest_specialist_deltas(root),
    }


def _build_compact_arrival_tablet(
    *,
    title: str,
    domain_pack: str,
    publisher_id: str,
    artifacts: Mapping[str, list[dict[str, Any]]],
    artifact_hashes: Mapping[str, str],
) -> dict[str, Any]:
    """Construct a slim C5 Arrival Tablet strictly within 4096 canonical JSON bytes."""
    counts = {key: len(artifacts.get(key, ())) for key in _ARTIFACT_CATEGORIES}
    plan_ids = [str(p.get("plan_id", "")) for p in artifacts.get("plans", ())[:12] if p.get("plan_id")]
    specialist_ids = [
        str(s.get("specialist_id") or s.get("role") or "")
        for s in artifacts.get("specialist_deltas", ())[:12]
        if s.get("specialist_id") or s.get("role")
    ]
    tablet: dict[str, Any] = {
        "schema_version": "1.0",
        "format_version": HANDOFF_CAPSULE_FORMAT_VERSION,
        "title": title[:120],
        "domain_pack": domain_pack[:64],
        "publisher_id": publisher_id[:64],
        "counts": counts,
        "artifact_hashes": dict(artifact_hashes),
        "plan_ids": plan_ids,
        "specialist_ids": specialist_ids,
        "invariants": [
            "SHA-256 artifact hashes and Merkle root verified fail-closed",
            "Airgap clean: zero secrets, zero local user paths, zero private prompt leaks",
        ],
    }
    # Enforce strict <= 4096-byte budget by trimming optional list previews if needed.
    if len(canonical_json_bytes(tablet)) > MAX_ARRIVAL_TABLET_BYTES:
        tablet["plan_ids"] = plan_ids[:4]
        tablet["specialist_ids"] = specialist_ids[:4]
    if len(canonical_json_bytes(tablet)) > MAX_ARRIVAL_TABLET_BYTES:
        tablet["plan_ids"] = []
        tablet["specialist_ids"] = []
    if len(canonical_json_bytes(tablet)) > MAX_ARRIVAL_TABLET_BYTES:
        tablet["invariants"] = ["Fail-closed SHA-256 + airgap verified"]
    return tablet


def _build_handoff_portal(
    *,
    title: str,
    counts: Mapping[str, int],
) -> dict[str, Any]:
    plan_id = f"handoff-{_safe_slug(title, 'capsule').lower()[:48]}"
    nodes: list[dict[str, Any]] = [
        {
            "id": "verify_airgap",
            "kind": "det",
            "depends_on": [],
            "spec": {
                "command": ["fractalpus", "handoff-capsule", "verify", "--capsule", "<capsule_path>"],
                "purpose": "Verify SHA-256 hashes, Merkle root, and airgap cleanliness",
            },
        },
        {
            "id": "import_artifacts",
            "kind": "det",
            "depends_on": ["verify_airgap"],
            "spec": {
                "command": [
                    "fractalpus",
                    "handoff-capsule",
                    "unpack",
                    "--capsule",
                    "<capsule_path>",
                    "--target",
                    "<target_repo>",
                ],
                "counts": dict(counts),
            },
        },
    ]
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": plan_id,
        "nodes": nodes,
    }


def _compute_artifact_hashes(artifacts: Mapping[str, list[dict[str, Any]]]) -> dict[str, str]:
    return {
        category: _sha256_hex(list(artifacts.get(category, ())))
        for category in _ARTIFACT_CATEGORIES
    }


def pack_handoff_capsule(
    source_repo: str | Path,
    output_path: str | Path | None = None,
    *,
    title: str = "Cross-Repo Handoff Capsule",
    domain_pack: str = "general",
    publisher_id: str = "local",
    scope: str = "intra_repo",
    created_utc: str | None = None,
    scrub: bool = True,
    fail_on_unsanitized: bool = False,
    forbidden_patterns: Sequence[str] = (),
    signing_key: bytes | str | None = None,
    key_id: str = "default",
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
    consent_state: str | None = None,
    artifacts_override: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> HandoffPackResult:
    """Harvest, airgap-scrub, wrap in ``GeniusCapsuleV1``, sign, and optionally save."""
    source_root = Path(source_repo)
    if artifacts_override is not None:
        raw_artifacts: dict[str, list[dict[str, Any]]] = {
            cat: [copy.deepcopy(dict(item)) for item in artifacts_override.get(cat, ())]
            for cat in _ARTIFACT_CATEGORIES
        }
    else:
        raw_artifacts = harvest_repo_artifacts(source_root)

    # First-pass airgap check across metadata + all harvested artifacts.
    scan_target = {
        "title": title,
        "domain_pack": domain_pack,
        "publisher_id": publisher_id,
        "artifacts": raw_artifacts,
    }
    clean, violations = scan_handoff_airgap(scan_target, forbidden_patterns=forbidden_patterns)
    redactions_count = 0
    if not clean:
        if fail_on_unsanitized or not scrub:
            codes = sorted({str(v.get("code", "unknown")) for v in violations})
            raise HandoffAirgapError(
                f"Handoff capsule failed airgap check ({len(violations)} violations: {codes})"
            )
        scrubbed_target, _ = scrub_tablet_payload(
            scan_target,
            forbidden_patterns=forbidden_patterns,
            fail_closed=False,
        )
        scrubbed_target, prompt_redactions = _scrub_private_prompts_walk(scrubbed_target)
        redactions_count = len(violations) + prompt_redactions
        title = str(scrubbed_target.get("title", title))
        domain_pack = str(scrubbed_target.get("domain_pack", domain_pack))
        publisher_id = str(scrubbed_target.get("publisher_id", publisher_id))
        raw_artifacts = scrubbed_target["artifacts"]

    post_clean, post_violations = scan_handoff_airgap(
        {
            "title": title,
            "domain_pack": domain_pack,
            "publisher_id": publisher_id,
            "artifacts": raw_artifacts,
        },
        forbidden_patterns=forbidden_patterns,
    )
    if not post_clean:
        codes = sorted({str(v.get("code", "unknown")) for v in post_violations})
        raise HandoffAirgapError(
            f"Handoff capsule remained unsanitized after scrubbing ({len(post_violations)} violations: {codes})"
        )

    counts = {cat: len(raw_artifacts.get(cat, ())) for cat in _ARTIFACT_CATEGORIES}
    artifact_hashes = _compute_artifact_hashes(raw_artifacts)
    arrival_tablet = _build_compact_arrival_tablet(
        title=title,
        domain_pack=domain_pack,
        publisher_id=publisher_id,
        artifacts=raw_artifacts,
        artifact_hashes=artifact_hashes,
    )
    portal = _build_handoff_portal(title=title, counts=counts)
    roles: list[dict[str, Any]] = [
        {
            "role": str(item.get("specialist_id") or item.get("role") or f"specialist-{idx}"),
            "why": item.get("why", ""),
            "how": item.get("how", ""),
        }
        for idx, item in enumerate(raw_artifacts["specialist_deltas"])
    ] or [{"role": "handoff_importer", "why": "cross-repo reuse", "how": "verified GeniusCapsuleV1 unpack"}]
    specialist_specs: list[SpecialistSpec] = []
    for idx, item in enumerate(raw_artifacts["specialist_deltas"]):
        raw_globs = item.get("write_globs")
        if isinstance(raw_globs, (list, tuple)) and raw_globs:
            write_globs = tuple(str(g).strip() for g in raw_globs if str(g).strip())
            if write_globs:
                spec_id = str(item.get("specialist_id") or item.get("role") or f"specialist-{idx}")
                specialist_specs.append(
                    SpecialistSpec(
                        specialist_id=spec_id,
                        role=str(item.get("role") or spec_id),
                        domain=str(item.get("domain") or domain_pack),
                        objective=str(item.get("why") or "handoff specialist delta"),
                        write_globs=write_globs,
                    )
                )
    disjoint_overlaps = validate_disjoint_globs(specialist_specs, raise_on_violation=False)
    contract_sha256 = freeze_contract(
        "handoff-capsule-v1",
        "fractalpus.pilots.handoff_capsule.packager",
        "json",
        {
            "format_version": HANDOFF_CAPSULE_FORMAT_VERSION,
            "categories": list(_ARTIFACT_CATEGORIES),
            "artifact_hashes": dict(artifact_hashes),
        },
    )
    squad_cartridge: dict[str, Any] = {
        "squad_id": f"handoff-{_safe_slug(title, 'capsule').lower()[:48]}",
        "format_version": HANDOFF_CAPSULE_FORMAT_VERSION,
        "roles": roles,
        "parameters": {
            "counts": counts,
            "artifact_hashes": artifact_hashes,
            "artifacts": raw_artifacts,
            "disjoint_overlap_count": len(disjoint_overlaps),
            "disjoint_overlaps": [ov.to_dict() for ov in disjoint_overlaps],
        },
    }
    verifier_spec: dict[str, Any] = {
        "verifier_id": "handoff-capsule-airgap-sha256",
        "command": ["fractalpus", "handoff-capsule", "verify", "--capsule", "<capsule_path>"],
        "expected_exit_code": 0,
        "artifact_hashes": dict(artifact_hashes),
        "contract_sha256": contract_sha256,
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
            scope=scope,
            created_utc=created_utc,
            scrub=False,
            fail_on_unsanitized=True,
            forbidden_patterns=forbidden_patterns,
            signing_key=signing_key,
            key_id=key_id,
            repo_root=source_root,
            global_consent_path=global_consent_path,
            peer_repo=peer_repo,
            consent_state=consent_state,
        )
    except CapsuleHygieneError as exc:
        raise HandoffAirgapError(str(exc)) from exc
    except FederationConsentBlockedError:
        raise

    bytes_written = 0
    out_str: str | None = None
    if output_path is not None:
        out_path = Path(output_path)
        bytes_written = save_genius_capsule(capsule, out_path)
        out_str = str(out_path)

    return HandoffPackResult(
        capsule_id=capsule.capsule_id,
        schema_version=capsule.schema_version,
        format_version=HANDOFF_CAPSULE_FORMAT_VERSION,
        output_path=out_str,
        bytes_written=bytes_written,
        merkle_root=capsule.merkle_root,
        artifact_hashes=dict(artifact_hashes),
        counts=counts,
        signed=capsule.signature is not None,
        redactions_count=redactions_count,
        arrival_tablet_bytes=capsule.arrival_tablet_bytes,
    )


def _verify_capsule_object(
    capsule: GeniusCapsuleV1,
    *,
    signing_key: bytes | str | None = None,
    require_signature: bool = False,
    forbidden_patterns: Sequence[str] = (),
) -> HandoffVerifyResult:
    base = verify_capsule(
        capsule,
        signing_key=signing_key,
        require_signature=require_signature,
        forbidden_patterns=forbidden_patterns,
    )
    reasons = list(base.reasons)
    violations = list(base.violations)

    # Extra handoff-specific airgap check (catches private prompt leak markers).
    extra_clean, extra_violations = scan_handoff_airgap(
        capsule._unsigned_manifest_dict(),
        forbidden_patterns=forbidden_patterns,
    )
    hygiene_clean = base.hygiene_clean and extra_clean
    if not extra_clean:
        for v in extra_violations:
            if v not in violations:
                violations.append(v)
        if base.hygiene_clean:
            reasons.append(f"Handoff airgap check failed with {len(extra_violations)} violation(s)")

    # Verify per-artifact SHA-256 hashes match embedded artifacts in squad_cartridge.parameters.
    artifact_hashes_valid = True
    params = capsule.squad_cartridge.get("parameters") if isinstance(capsule.squad_cartridge, Mapping) else None
    embedded = params.get("artifacts") if isinstance(params, Mapping) else None
    declared_spec_hashes = (
        capsule.verifier_spec.get("artifact_hashes") if isinstance(capsule.verifier_spec, Mapping) else None
    )
    declared_param_hashes = params.get("artifact_hashes") if isinstance(params, Mapping) else None
    if not isinstance(embedded, Mapping) or not isinstance(declared_spec_hashes, Mapping):
        artifact_hashes_valid = False
        reasons.append("Missing embedded handoff artifacts or verifier_spec.artifact_hashes")
    else:
        for cat in _ARTIFACT_CATEGORIES:
            cat_items = embedded.get(cat)
            if not isinstance(cat_items, list):
                artifact_hashes_valid = False
                reasons.append(f"Missing or non-list artifact category {cat!r}")
                continue
            actual = _sha256_hex(cat_items)
            expected_spec = declared_spec_hashes.get(cat)
            if not isinstance(expected_spec, str) or not _HEX64_RE.match(expected_spec) or expected_spec != actual:
                artifact_hashes_valid = False
                reasons.append(f"artifact_hashes[{cat!r}] mismatch")
            if isinstance(declared_param_hashes, Mapping) and declared_param_hashes.get(cat) != actual:
                artifact_hashes_valid = False
                reasons.append(f"parameters.artifact_hashes[{cat!r}] mismatch")

    valid = len(reasons) == 0
    return HandoffVerifyResult(
        valid=valid,
        status="valid" if valid else "invalid",
        reasons=tuple(reasons),
        violations=tuple(violations),
        capsule_id=base.capsule_id,
        merkle_root=base.merkle_root,
        artifact_hashes_valid=artifact_hashes_valid,
        signature_valid=base.signature_valid,
        hygiene_clean=hygiene_clean,
        arrival_tablet_bytes=base.arrival_tablet_bytes,
    )


def verify_handoff_capsule(
    capsule_path: str | Path,
    *,
    signing_key: bytes | str | None = None,
    require_signature: bool = False,
    forbidden_patterns: Sequence[str] = (),
) -> HandoffVerifyResult:
    """Load and verify a handoff ``GeniusCapsuleV1`` archive fail-closed."""
    try:
        capsule = load_genius_capsule(capsule_path)
    except GeniusCapsuleError as exc:
        return HandoffVerifyResult(
            valid=False,
            status="error",
            reasons=(str(exc),),
            violations=(),
            capsule_id="",
            merkle_root="",
            artifact_hashes_valid=False,
            signature_valid=False,
            hygiene_clean=False,
            arrival_tablet_bytes=0,
        )
    return _verify_capsule_object(
        capsule,
        signing_key=signing_key,
        require_signature=require_signature,
        forbidden_patterns=forbidden_patterns,
    )


def _atomic_write_text(path: Path, text: str) -> None:
    import os
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_json_file(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )


def unpack_handoff_capsule(
    capsule_path: str | Path,
    target_repo: str | Path,
    *,
    signing_key: bytes | str | None = None,
    require_signature: bool = False,
    forbidden_patterns: Sequence[str] = (),
    dry_run: bool = False,
) -> HandoffUnpackResult:
    """Verify fail-closed, then cleanly import a handoff capsule into *target_repo*.

    Precomputes all destinations to reject slug/case collisions before writing,
    writes atomically, and rolls back newly created files on partial failure.
    """
    import os

    try:
        capsule = load_genius_capsule(capsule_path)
    except GeniusCapsuleError as exc:
        raise HandoffUnpackError(str(exc)) from exc

    verification = _verify_capsule_object(
        capsule,
        signing_key=signing_key,
        require_signature=require_signature,
        forbidden_patterns=forbidden_patterns,
    )
    if not verification.valid:
        joined = "; ".join(verification.reasons) or "verification failed"
        raise HandoffIntegrityError(f"Refusing to unpack invalid handoff capsule: {joined}")

    target_root = Path(target_repo)
    embedded = capsule.squad_cartridge["parameters"]["artifacts"]
    counts: dict[str, int] = {cat: 0 for cat in _ARTIFACT_CATEGORIES}

    dir_map = {
        "smartscripts": target_root / ".ops" / "smartscripts" / "imported",
        "jev_packs": target_root / ".ops" / "jev_packs" / "imported",
        "arrival_tablets": target_root / ".ops" / "arrival_tablets" / "imported",
        "plans": target_root / ".ops" / "plans" / "imported",
        "specialist_deltas": target_root / ".ops" / "specialists" / "imported",
    }
    id_keys = {
        "smartscripts": ("id", "slug", "name"),
        "jev_packs": ("pack_id", "id", "name"),
        "arrival_tablets": ("tablet_id", "id", "name"),
        "plans": ("plan_id", "id"),
        "specialist_deltas": ("specialist_id", "overlay_id", "squad_id", "role", "role_id", "name"),
    }

    # Precompute every planned write and fail closed on any collision before writing.
    planned_writes: list[tuple[Path, str]] = []
    seen_dests: dict[str, str] = {}
    for cat in _ARTIFACT_CATEGORIES:
        items = embedded.get(cat, [])
        base_dir = dir_map[cat]
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            raw_id = ""
            for key in id_keys[cat]:
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    raw_id = val.strip()
                    break
            effective_id = raw_id or f"{cat}-{idx}"
            slug = _safe_slug(effective_id, f"{cat}-{idx}")
            if cat == "plans" and item.get("format") == "markdown":
                dest = base_dir / f"{slug}.md"
                text = str(item.get("content", ""))
            else:
                dest = base_dir / f"{slug}.json"
                payload = item.get("content") if (cat == "plans" and "content" in item) else dict(item)
                text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            norm_key = os.path.normcase(str(dest))
            if norm_key in seen_dests:
                raise HandoffUnpackError(
                    f"Destination collision in {cat}: {effective_id!r} collides with {seen_dests[norm_key]!r} at {dest.name}"
                )
            seen_dests[norm_key] = effective_id
            planned_writes.append((dest, text))
            counts[cat] += 1

    written: list[str] = [str(dest) for dest, _ in planned_writes]
    short_id = _safe_slug(capsule.capsule_id.replace("sha256:", "")[:16], "capsule")
    receipt_path = target_root / ".ops" / "handoff_capsules" / "imports" / f"{short_id}.receipt.json"
    summary = inspect_capsule(capsule).to_dict()
    receipt_payload = {
        "ok": True,
        "format_version": HANDOFF_CAPSULE_FORMAT_VERSION,
        "capsule_id": capsule.capsule_id,
        "merkle_root": capsule.merkle_root,
        "counts": counts,
        "capsule_summary": summary,
    }

    if not dry_run:
        created: list[Path] = []
        try:
            for dest, text in planned_writes:
                existed = dest.exists()
                _atomic_write_text(dest, text)
                if not existed:
                    created.append(dest)
            _write_json_file(receipt_path, receipt_payload)
        except BaseException:
            for path in reversed(created):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    return HandoffUnpackResult(
        ok=True,
        capsule_id=capsule.capsule_id,
        target_repo=str(target_root),
        dry_run=dry_run,
        counts=counts,
        written_files=tuple(written),
        receipt_path=None if dry_run else str(receipt_path),
    )
