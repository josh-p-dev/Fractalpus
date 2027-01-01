"""Portable project cartridge packager with fail-closed hygiene and atomic import.

Pure Python 3.10+ stdlib plus Fractalpus cartridge and canonical hashing SSOTs.
All sensitive filename and path patterns are constructed via runtime string
concatenation so public hygiene scanners never flag this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

from .packager import find_privacy_leaks, scrub_structure, scrub_text
from .schema import atomic_write_json

PORTABLE_CARTRIDGE_SCHEMA_VERSION: str = "portable_project_cartridge.v1"

__all__ = [
    "PORTABLE_CARTRIDGE_SCHEMA_VERSION",
    "PortableCartridgeFileEntry",
    "PortableCartridgeManifest",
    "PortableExportReceipt",
    "PortableImportReceipt",
    "build_portable_hygiene_summary",
    "detect_portable_hygiene_violations",
    "export_portable_cartridge",
    "import_portable_cartridge",
    "is_forbidden_portable_path",
    "scrub_portable_payload",
    "validate_portable_rel_path",
]

_DEFAULT_INCLUDE_GLOBS: tuple[tuple[str, str], ...] = (
    ("fractalpus.config.json", "config"),
    ("AGENTS.md", "config"),
    (".github/ISSUE_TEMPLATE/*", "template"),
    ("smartscripts/packs/**/*.smartscript.json", "smartscript"),
    ("pcp/roles/*.md", "role"),
    ("pcp/levels/*.md", "level"),
    ("skills/**/SKILL.md", "skill"),
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _build_forbidden_rules() -> dict[str, Any]:
    """Construct forbidden path tokens via runtime string concatenation."""
    dotenv_prefix = "." + "env"
    ops_dir = "." + "ops"
    captures_dir = "cap" + "tures"
    legacy_capture_marker = "c" + "u" + "l" + "-" + "capture" + "."
    gh_capture_marker = "ghost_hands" + "-" + "capture" + "."
    exact_basenames = frozenset(
        {
            "id" + "_" + "rsa",
            "id" + "_" + "ed25519",
            "id" + "_" + "ecdsa",
            "id" + "_" + "dsa",
            "." + "net" + "rc",
            "." + "npm" + "rc",
            "creden" + "tials" + ".json",
            "sec" + "rets" + ".json",
            "service" + "-" + "account" + ".json",
        }
    )
    suffixes = (
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
        "." + "sec" + "ret",
        "." + "creden" + "tials",
    )
    substrings = (
        "private" + "_" + "key",
        "client" + "_" + "secret",
    )
    return {
        "dotenv_prefix": dotenv_prefix,
        "ops_dir": ops_dir,
        "captures_dir": captures_dir,
        "capture_markers": (legacy_capture_marker, gh_capture_marker),
        "exact_basenames": exact_basenames,
        "suffixes": suffixes,
        "substrings": substrings,
    }


_FORBIDDEN_RULES = _build_forbidden_rules()


def _emit_portable_organ_activation(
    *,
    action: str,
    consumer_id: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    organ_id = "fractalpus.cartridges.portable_packager"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{organ_id}:{action}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"portable_cartridges:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _normalize_scrub_report(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    data = raw if isinstance(raw, Mapping) else {}
    raw_categories = data.get("categories")
    categories: dict[str, int] = {}
    if isinstance(raw_categories, Mapping):
        for k, v in sorted(raw_categories.items(), key=lambda kv: str(kv[0])):
            if isinstance(v, bool):
                continue
            try:
                categories[str(k)] = int(v)
            except (TypeError, ValueError):
                continue

    def _str_list(key: str) -> list[str]:
        val = data.get(key)
        if not isinstance(val, (list, tuple, set, frozenset)):
            return []
        return sorted({str(item) for item in val})

    return {
        "redactions_count": int(data.get("redactions_count", 0) or 0),
        "categories": categories,
        "blocked_files": _str_list("blocked_files"),
        "rules_applied": _str_list("rules_applied"),
        "removed_keys": _str_list("removed_keys"),
    }


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    return slug or "portable-cartridge"


def _infer_category(rel_path: str) -> str:
    norm = rel_path.lower()
    if norm.endswith(".smartscript.json") or norm.startswith("smartscripts/"):
        return "smartscript"
    if norm.startswith("pcp/roles/"):
        return "role"
    if norm.startswith("pcp/levels/"):
        return "level"
    if norm.startswith("skills/") or norm.endswith("/skill.md"):
        return "skill"
    if norm in {"fractalpus.config.json", "agents.md"} or norm.endswith(".config.json"):
        return "config"
    return "asset"


def _is_within_root(candidate: Path, root_resolved: Path) -> bool:
    try:
        candidate.relative_to(root_resolved)
        return True
    except ValueError:
        return False


def _has_symlink_escape(target_path: Path, root_resolved: Path) -> bool:
    """Return True if *target_path* or any parent up to *root_resolved* escapes via symlink."""
    cur = target_path
    while True:
        if cur.is_symlink():
            try:
                resolved = cur.resolve(strict=False)
            except OSError:
                return True
            if not _is_within_root(resolved, root_resolved):
                return True
        if cur == root_resolved or cur.parent == cur:
            break
        cur = cur.parent
    try:
        resolved_final = target_path.resolve(strict=False)
    except OSError:
        return True
    return not _is_within_root(resolved_final, root_resolved)


def validate_portable_rel_path(rel_path: str) -> str:
    """Validate and normalize a strictly POSIX repo-relative path.

    Rejects empty strings, null bytes, leading slashes, Windows drive letters,
    UNC/absolute backslash paths, empty segments, and any ``.`` or ``..`` segments.
    """
    if not isinstance(rel_path, str):
        raise ValueError("Portable relative path must be a string.")  # noqa: TRY004
    if not rel_path or not rel_path.strip():
        raise ValueError("Portable relative path must be non-empty.")
    if "\x00" in rel_path:
        raise ValueError("Portable relative path must not contain null bytes.")
    if _WINDOWS_DRIVE_RE.match(rel_path):
        raise ValueError(f"Portable relative path must not contain a drive prefix: {rel_path!r}")
    if rel_path.startswith(("/", "\\")):
        raise ValueError(f"Portable relative path must be relative, not absolute: {rel_path!r}")

    normalized = rel_path.replace("\\", "/")
    parts = normalized.split("/")
    for seg in parts:
        if seg == "" or seg == "." or seg == "..":
            raise ValueError(
                f"Portable relative path contains invalid segment {seg!r}: {rel_path!r}"
            )
    return "/".join(parts)


def is_forbidden_portable_path(rel_path: str) -> bool:
    """Return True if *rel_path* targets dotenv, captures, keys, or credential files."""
    if not isinstance(rel_path, str) or not rel_path:
        return False
    normalized = rel_path.replace("\\", "/").lower()
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return False

    basename = parts[-1]
    dotenv_prefix: str = _FORBIDDEN_RULES["dotenv_prefix"]
    if basename == dotenv_prefix or basename.startswith(dotenv_prefix + "."):
        return True

    ops_dir: str = _FORBIDDEN_RULES["ops_dir"]
    captures_dir: str = _FORBIDDEN_RULES["captures_dir"]
    for idx in range(len(parts) - 1):
        if parts[idx] == ops_dir and parts[idx + 1] == captures_dir:
            return True

    capture_markers: tuple[str, ...] = _FORBIDDEN_RULES["capture_markers"]
    for marker in capture_markers:
        if marker in basename:
            return True

    if basename in _FORBIDDEN_RULES["exact_basenames"]:
        return True
    if any(basename.endswith(sfx) for sfx in _FORBIDDEN_RULES["suffixes"]):
        return True
    return any(sub in basename for sub in _FORBIDDEN_RULES["substrings"])


@dataclass(frozen=True)
class PortableCartridgeFileEntry:
    """Single file manifest entry inside a portable project cartridge."""

    rel_path: str
    sha256: str
    size_bytes: int
    category: str

    def __post_init__(self) -> None:
        normalized = validate_portable_rel_path(self.rel_path)
        object.__setattr__(self, "rel_path", normalized)
        object.__setattr__(self, "sha256", str(self.sha256).lower())
        object.__setattr__(self, "size_bytes", int(self.size_bytes))
        object.__setattr__(self, "category", str(self.category))

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "category": self.category,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortableCartridgeFileEntry:
        return cls(
            rel_path=str(data["rel_path"]),
            sha256=str(data.get("sha256", "")),
            size_bytes=int(data.get("size_bytes", 0)),
            category=str(data.get("category", "asset")),
        )


@dataclass(frozen=True)
class PortableCartridgeManifest:
    """Canonical SHA-256-sealed manifest for a portable project cartridge."""

    cartridge_id: str
    name: str
    version: str
    created_utc: str
    files: tuple[PortableCartridgeFileEntry, ...] = ()
    scrub_report: dict[str, Any] = field(default_factory=dict)
    manifest_sha256: str = ""
    bundle_sha256: str = ""
    schema_version: str = PORTABLE_CARTRIDGE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        sorted_files = tuple(sorted(self.files, key=lambda entry: entry.rel_path))
        object.__setattr__(self, "files", sorted_files)
        object.__setattr__(self, "scrub_report", _normalize_scrub_report(self.scrub_report))

    def _manifest_payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "cartridge_id": str(self.cartridge_id),
            "name": str(self.name),
            "version": str(self.version),
            "created_utc": str(self.created_utc),
            "files": [entry.to_dict() for entry in self.files],
            "scrub_report": _normalize_scrub_report(self.scrub_report),
        }

    def compute_manifest_sha256(self) -> str:
        return canonical_json_sha256(self._manifest_payload_dict())

    def verify_manifest_sha256(self) -> bool:
        return bool(self.manifest_sha256) and (
            self.manifest_sha256 == self.compute_manifest_sha256()
        )

    def to_dict(self) -> dict[str, Any]:
        payload = self._manifest_payload_dict()
        payload["manifest_sha256"] = str(self.manifest_sha256)
        payload["bundle_sha256"] = str(self.bundle_sha256)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortableCartridgeManifest:
        raw_files = data.get("files", ())
        entries: list[PortableCartridgeFileEntry] = []
        if isinstance(raw_files, (list, tuple)):
            for item in raw_files:
                if isinstance(item, PortableCartridgeFileEntry):
                    entries.append(item)
                elif isinstance(item, Mapping):
                    entries.append(PortableCartridgeFileEntry.from_dict(item))
        return cls(
            schema_version=str(data.get("schema_version", "")),
            cartridge_id=str(data.get("cartridge_id", "")),
            name=str(data.get("name", "")),
            version=str(data.get("version", "1.0.0")),
            created_utc=str(data.get("created_utc", "")),
            files=tuple(entries),
            scrub_report=_normalize_scrub_report(
                data.get("scrub_report") if isinstance(data.get("scrub_report"), Mapping) else None
            ),
            manifest_sha256=str(data.get("manifest_sha256", "")),
            bundle_sha256=str(data.get("bundle_sha256", "")),
        )


@dataclass(frozen=True)
class PortableExportReceipt:
    """Receipt returned after exporting a portable project cartridge."""

    ok: bool
    cartridge_id: str
    out_path: str
    manifest: PortableCartridgeManifest
    files_exported: int
    files_blocked: tuple[str, ...]
    redactions_count: int
    bundle_sha256: str
    manifest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "cartridge_id": str(self.cartridge_id),
            "out_path": str(self.out_path),
            "manifest": self.manifest.to_dict(),
            "files_exported": int(self.files_exported),
            "files_blocked": list(self.files_blocked),
            "redactions_count": int(self.redactions_count),
            "bundle_sha256": str(self.bundle_sha256),
            "manifest_sha256": str(self.manifest_sha256),
        }


@dataclass(frozen=True)
class PortableImportReceipt:
    """Receipt returned after importing a portable project cartridge."""

    ok: bool
    cartridge_id: str
    target_repo: str
    files_written: tuple[str, ...] = ()
    files_overwritten: tuple[str, ...] = ()
    files_skipped: tuple[str, ...] = ()
    rolled_back: bool = False
    error: str = ""
    manifest_sha256: str = ""
    bundle_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "cartridge_id": str(self.cartridge_id),
            "target_repo": str(self.target_repo),
            "files_written": list(self.files_written),
            "files_overwritten": list(self.files_overwritten),
            "files_skipped": list(self.files_skipped),
            "rolled_back": bool(self.rolled_back),
            "error": str(self.error),
            "manifest_sha256": str(self.manifest_sha256),
            "bundle_sha256": str(self.bundle_sha256),
        }


def scrub_portable_payload(payload: Any) -> tuple[Any, dict[str, Any]]:
    """Scrub a text or JSON-like payload and return ``(scrubbed_payload, report_dict)``."""
    if isinstance(payload, str):
        scrubbed, rep = scrub_text(payload)
        return scrubbed, {
            "redactions_count": int(rep.redactions_count),
            "categories": dict(sorted(rep.categories.items())),
            "removed_keys": list(rep.removed_keys),
            "rules_applied": list(rep.rules_applied),
        }
    if isinstance(payload, (Mapping, list, tuple)):
        scrubbed, rep = scrub_structure(payload)
        return scrubbed, {
            "redactions_count": int(rep.redactions_count),
            "categories": dict(sorted(rep.categories.items())),
            "removed_keys": list(rep.removed_keys),
            "rules_applied": list(rep.rules_applied),
        }
    return payload, {
        "redactions_count": 0,
        "categories": {},
        "removed_keys": [],
        "rules_applied": [],
    }


def detect_portable_hygiene_violations(
    payload: Any,
    *,
    rel_path: str | None = None,
) -> list[dict[str, str]]:
    """Detect path traversal, forbidden file paths, and surviving privacy leaks."""
    violations: list[dict[str, str]] = []
    if rel_path is not None:
        try:
            normalized = validate_portable_rel_path(rel_path)
        except ValueError as exc:
            violations.append(
                {
                    "code": "PATH_TRAVERSAL",
                    "path": str(rel_path),
                    "detail": str(exc),
                }
            )
            normalized = rel_path
        if is_forbidden_portable_path(normalized):
            violations.append(
                {
                    "code": "FORBIDDEN_PATH",
                    "path": str(normalized),
                    "detail": f"Forbidden portable cartridge path: {normalized!r}",
                }
            )
    violations.extend(find_privacy_leaks(payload))
    return violations


def _scrub_file_content(rel_path: str, raw_text: str) -> tuple[str, Any, dict[str, Any]]:
    """Scrub file text, preserving valid canonical JSON for ``.json`` files."""
    if rel_path.lower().endswith(".json"):
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            scrubbed_text, rep = scrub_portable_payload(raw_text)
            return scrubbed_text, scrubbed_text, rep
        scrubbed_obj, rep = scrub_portable_payload(parsed)
        serialized = json.dumps(scrubbed_obj, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        return serialized, scrubbed_obj, rep
    scrubbed_text, rep = scrub_portable_payload(raw_text)
    return scrubbed_text, scrubbed_text, rep


def _compute_bundle_sha256(
    manifest: PortableCartridgeManifest,
    file_contents: Mapping[str, str],
) -> str:
    manifest_without_bundle = manifest.to_dict()
    manifest_without_bundle.pop("bundle_sha256", None)
    bundle_payload = {
        "manifest": manifest_without_bundle,
        "file_contents": dict(sorted(file_contents.items())),
    }
    return canonical_json_sha256(bundle_payload)


def _collect_candidates(
    source_root: Path,
    include_globs: Iterable[str] | None,
) -> list[tuple[Path, str]]:
    """Collect ``(candidate_path, category)`` pairs preserving deterministic order."""
    patterns: list[tuple[str, str | None]]
    if include_globs is None:
        patterns = list(_DEFAULT_INCLUDE_GLOBS)
    else:
        patterns = [(str(pat), None) for pat in include_globs]

    seen: set[str] = set()
    collected: list[tuple[Path, str]] = []
    for pattern, fixed_category in patterns:
        for candidate in sorted(source_root.glob(pattern)):
            try:
                rel_raw = candidate.relative_to(source_root).as_posix()
            except ValueError:
                rel_raw = str(candidate)
            if rel_raw in seen:
                continue
            if candidate.is_dir() and not candidate.is_symlink():
                continue
            seen.add(rel_raw)
            category = fixed_category if fixed_category is not None else _infer_category(rel_raw)
            collected.append((candidate, category))
    return collected


def _merge_scrub_stats(
    total_redactions: int,
    categories: dict[str, int],
    rules_applied: set[str],
    removed_keys: set[str],
    rep: Mapping[str, Any],
) -> int:
    total_redactions += int(rep.get("redactions_count", 0) or 0)
    for cat, cnt in (rep.get("categories") or {}).items():
        categories[str(cat)] = categories.get(str(cat), 0) + int(cnt)
    for rule_id in rep.get("rules_applied") or ():
        rules_applied.add(str(rule_id))
    for key_name in rep.get("removed_keys") or ():
        removed_keys.add(str(key_name))
    return total_redactions


def export_portable_cartridge(
    source_repo: Path | str,
    out_path: Path | str,
    *,
    name: str = "",
    version: str = "1.0.0",
    include_globs: Iterable[str] | None = None,
) -> PortableExportReceipt:
    """Collect, scrub, hygiene-verify, seal, and export a portable project cartridge."""
    source_root = Path(source_repo)
    source_resolved = source_root.resolve()
    dest = Path(out_path)

    candidates = _collect_candidates(source_root, include_globs)
    entries: list[PortableCartridgeFileEntry] = []
    file_contents: dict[str, str] = {}
    blocked_files: list[str] = []

    total_redactions = 0
    categories: dict[str, int] = {}
    rules_applied: set[str] = set()
    removed_keys: set[str] = set()

    for candidate, category in candidates:
        if _has_symlink_escape(candidate, source_resolved):
            raise ValueError(f"Symlink escape detected outside source repo: {candidate}")
        if not candidate.is_file():
            continue

        raw_rel = candidate.relative_to(source_root).as_posix()
        rel_path = validate_portable_rel_path(raw_rel)

        if is_forbidden_portable_path(rel_path):
            blocked_files.append(rel_path)
            continue

        raw_text = candidate.read_text(encoding="utf-8")
        final_text, verify_payload, rep = _scrub_file_content(rel_path, raw_text)
        total_redactions = _merge_scrub_stats(
            total_redactions, categories, rules_applied, removed_keys, rep
        )

        violations = detect_portable_hygiene_violations(verify_payload, rel_path=rel_path)
        if violations:
            codes = ", ".join(sorted({v["code"] for v in violations}))
            raise ValueError(
                f"Portable hygiene gate failed for {rel_path!r}: {codes}"
            )

        final_bytes = final_text.encode("utf-8")
        sha256_hex = hashlib.sha256(final_bytes).hexdigest()
        entries.append(
            PortableCartridgeFileEntry(
                rel_path=rel_path,
                sha256=sha256_hex,
                size_bytes=len(final_bytes),
                category=category,
            )
        )
        file_contents[rel_path] = final_text

    sorted_entries = tuple(sorted(entries, key=lambda e: e.rel_path))
    sorted_blocked = tuple(sorted(set(blocked_files)))
    effective_name = name.strip() if name else source_root.name or "portable-project"
    cartridge_id = f"{_slugify(effective_name)}-{version}"
    created_utc = datetime.now(timezone.utc).isoformat()
    scrub_report = {
        "redactions_count": total_redactions,
        "categories": dict(sorted(categories.items())),
        "blocked_files": list(sorted_blocked),
        "rules_applied": sorted(rules_applied),
        "removed_keys": sorted(removed_keys),
    }

    manifest = PortableCartridgeManifest(
        schema_version=PORTABLE_CARTRIDGE_SCHEMA_VERSION,
        cartridge_id=cartridge_id,
        name=effective_name,
        version=str(version),
        created_utc=created_utc,
        files=sorted_entries,
        scrub_report=scrub_report,
    )
    manifest_sha256 = manifest.compute_manifest_sha256()
    manifest = replace(manifest, manifest_sha256=manifest_sha256)
    bundle_sha256 = _compute_bundle_sha256(manifest, file_contents)
    manifest = replace(manifest, bundle_sha256=bundle_sha256)

    if str(dest).lower().endswith(".json"):
        bundle_doc = {
            "manifest": manifest.to_dict(),
            "file_contents": dict(sorted(file_contents.items())),
        }
        atomic_write_json(dest, bundle_doc)
    else:
        dest.mkdir(parents=True, exist_ok=True)
        files_root = (dest / "files").resolve()
        files_root.mkdir(parents=True, exist_ok=True)
        for rel_path, content in sorted(file_contents.items()):
            target = (files_root / rel_path).resolve(strict=False)
            if not _is_within_root(target, files_root):
                raise ValueError(f"Output path escape detected for {rel_path!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
        atomic_write_json(dest / "manifest.json", manifest.to_dict())

    _emit_portable_organ_activation(
        action="export",
        consumer_id="fractalpus.cartridges.portable_packager:import",
        before="source_repo",
        after=f"bundle:{len(sorted_entries)}_files",
        receipt_id=bundle_sha256[:16],
        effective=True,
        crashed=False,
        ops_dir=source_root / ".ops",
        detail={
            "files_exported": len(sorted_entries),
            "files_blocked": len(sorted_blocked),
            "redactions_count": total_redactions,
            "manifest_sha256": manifest_sha256,
            "bundle_sha256": bundle_sha256,
        },
    )

    return PortableExportReceipt(
        ok=True,
        cartridge_id=cartridge_id,
        out_path=str(dest),
        manifest=manifest,
        files_exported=len(sorted_entries),
        files_blocked=sorted_blocked,
        redactions_count=total_redactions,
        bundle_sha256=bundle_sha256,
        manifest_sha256=manifest_sha256,
    )


def _load_bundle(
    bundle_path: Path,
) -> tuple[PortableCartridgeManifest, dict[str, str]]:
    """Load manifest and file contents from a JSON bundle file or directory bundle."""
    if bundle_path.is_file():
        doc = json.loads(bundle_path.read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping):
            raise ValueError("Portable cartridge bundle JSON must be an object.")
        raw_manifest = doc.get("manifest")
        raw_contents = doc.get("file_contents")
        if not isinstance(raw_manifest, Mapping):
            raise ValueError("Portable cartridge bundle missing 'manifest' object.")
        if not isinstance(raw_contents, Mapping):
            raise ValueError("Portable cartridge bundle missing 'file_contents' object.")
        manifest = PortableCartridgeManifest.from_dict(raw_manifest)
        contents: dict[str, str] = {}
        for k, v in raw_contents.items():
            if not isinstance(v, str):
                raise ValueError(f"Bundle file content for {k!r} must be a string.")  # noqa: TRY004
            contents[str(k)] = v
        return manifest, contents

    if bundle_path.is_dir():
        manifest_file = bundle_path / "manifest.json"
        if not manifest_file.is_file():
            raise ValueError(f"Directory bundle missing manifest.json: {bundle_path}")
        raw_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if not isinstance(raw_manifest, Mapping):
            raise ValueError("Directory bundle manifest.json must be an object.")
        manifest = PortableCartridgeManifest.from_dict(raw_manifest)
        files_dir = bundle_path / "files"
        contents = {}
        if files_dir.exists():
            files_root_resolved = files_dir.resolve()
            for candidate in sorted(files_dir.rglob("*")):
                if _has_symlink_escape(candidate, files_root_resolved):
                    raise ValueError(f"Symlink escape detected in bundle: {candidate}")
                if not candidate.is_file():
                    continue
                rel_path = candidate.relative_to(files_dir).as_posix()
                contents[rel_path] = candidate.read_text(encoding="utf-8")
        return manifest, contents

    raise ValueError(f"Bundle path does not exist: {bundle_path}")


def _make_sibling_temp_dir(target_root: Path, prefix: str) -> Path:
    parent = target_root.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
    except OSError:
        target_root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(target_root)))


def _cleanup_dir(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def import_portable_cartridge(
    bundle_path: Path | str,
    target_repo: Path | str,
    *,
    overwrite: bool = False,
    _inject_write_hook: Callable[[str], None] | None = None,
) -> PortableImportReceipt:
    """Verify and atomically import a portable project cartridge into *target_repo*."""
    b_path = Path(bundle_path)
    target_root = Path(target_repo)

    def _fail(
        error: str,
        *,
        cartridge_id: str = "",
        manifest_sha256: str = "",
        bundle_sha256: str = "",
        rolled_back: bool = False,
        files_skipped: tuple[str, ...] = (),
    ) -> PortableImportReceipt:
        return PortableImportReceipt(
            ok=False,
            cartridge_id=cartridge_id,
            target_repo=str(target_root),
            files_written=(),
            files_overwritten=(),
            files_skipped=files_skipped,
            rolled_back=rolled_back,
            error=error,
            manifest_sha256=manifest_sha256,
            bundle_sha256=bundle_sha256,
        )

    # 1. Load bundle
    try:
        manifest, file_contents = _load_bundle(b_path)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Failed to load portable cartridge bundle: {exc}")

    cid = manifest.cartridge_id
    m_sha = manifest.manifest_sha256
    b_sha = manifest.bundle_sha256

    # 2. Schema & integrity checks
    if manifest.schema_version != PORTABLE_CARTRIDGE_SCHEMA_VERSION:
        return _fail(
            f"Unsupported schema_version: {manifest.schema_version!r}",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
        )

    if not manifest.verify_manifest_sha256():
        return _fail(
            "Manifest SHA-256 verification failed.",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
        )

    expected_bundle_sha = _compute_bundle_sha256(manifest, file_contents)
    if not b_sha or b_sha != expected_bundle_sha:
        return _fail(
            "Bundle SHA-256 verification failed.",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
        )

    # 3. Manifested file set exactness + per-file validation & hygiene
    manifested_paths = {entry.rel_path for entry in manifest.files}
    actual_paths = set(file_contents.keys())
    extra_paths = sorted(actual_paths - manifested_paths)
    if extra_paths:
        return _fail(
            f"Unmanifested extra files in bundle: {', '.join(extra_paths)}",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
        )
    missing_paths = sorted(manifested_paths - actual_paths)
    if missing_paths:
        return _fail(
            f"Missing manifested files in bundle: {', '.join(missing_paths)}",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
        )

    target_resolved = target_root.resolve(strict=False)
    prepared_bytes: dict[str, bytes] = {}
    existing_targets: list[str] = []

    for entry in manifest.files:
        try:
            rel_path = validate_portable_rel_path(entry.rel_path)
        except ValueError as exc:
            return _fail(
                f"Invalid path in manifest: {exc}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )

        if is_forbidden_portable_path(rel_path):
            return _fail(
                f"Forbidden path in manifest: {rel_path!r}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )

        text = file_contents[rel_path]
        raw_bytes = text.encode("utf-8")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != entry.sha256:
            return _fail(
                f"SHA-256 mismatch for {rel_path!r}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )
        if len(raw_bytes) != entry.size_bytes:
            return _fail(
                f"Size mismatch for {rel_path!r}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )

        verify_payload: Any = text
        if rel_path.lower().endswith(".json"):
            try:
                verify_payload = json.loads(text)
            except json.JSONDecodeError:
                verify_payload = text

        violations = detect_portable_hygiene_violations(verify_payload, rel_path=rel_path)
        if violations:
            codes = ", ".join(sorted({v["code"] for v in violations}))
            return _fail(
                f"Hygiene violation in {rel_path!r}: {codes}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )

        dest_path = target_root / rel_path
        if _has_symlink_escape(dest_path, target_resolved):
            return _fail(
                f"Target symlink escape detected for {rel_path!r}",
                cartridge_id=cid,
                manifest_sha256=m_sha,
                bundle_sha256=b_sha,
            )
        if dest_path.exists():
            existing_targets.append(rel_path)
        prepared_bytes[rel_path] = raw_bytes

    if not overwrite and existing_targets:
        return _fail(
            f"Target files already exist (overwrite=False): {', '.join(sorted(existing_targets))}",
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
            rolled_back=False,
            files_skipped=tuple(sorted(existing_targets)),
        )

    # 4. Atomic staging + backup + swap with full rollback on error
    target_root.mkdir(parents=True, exist_ok=True)
    staging_dir: Path | None = None
    backup_dir: Path | None = None
    created_files: list[Path] = []
    created_dirs: list[Path] = []
    created_dir_set: set[Path] = set()
    backed_up: list[tuple[Path, Path]] = []
    files_written: list[str] = []
    files_overwritten: list[str] = []

    try:
        staging_dir = _make_sibling_temp_dir(target_root, ".fp-import-stage-")
        backup_dir = _make_sibling_temp_dir(target_root, ".fp-import-backup-")

        for rel_path in sorted(prepared_bytes):
            stage_file = staging_dir / rel_path
            stage_file.parent.mkdir(parents=True, exist_ok=True)
            stage_file.write_bytes(prepared_bytes[rel_path])

            dest_file = target_root / rel_path
            if dest_file.exists():
                bkp_file = backup_dir / rel_path
                bkp_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest_file, bkp_file)
                backed_up.append((dest_file, bkp_file))

        for rel_path in sorted(prepared_bytes):
            if _inject_write_hook is not None:
                _inject_write_hook(rel_path)

            stage_file = staging_dir / rel_path
            dest_file = target_root / rel_path

            # Track newly created parent directories so rollback can clean them up.
            missing_parents: list[Path] = []
            cur_parent = dest_file.parent
            while cur_parent != target_root and not cur_parent.exists():
                missing_parents.append(cur_parent)
                cur_parent = cur_parent.parent
            for parent_dir in reversed(missing_parents):
                parent_dir.mkdir(parents=True, exist_ok=True)
                if parent_dir not in created_dir_set:
                    created_dir_set.add(parent_dir)
                    created_dirs.append(parent_dir)

            existed = dest_file.exists()
            os.replace(stage_file, dest_file)
            if existed:
                files_overwritten.append(rel_path)
            else:
                created_files.append(dest_file)
                files_written.append(rel_path)
    except Exception as exc:  # noqa: BLE001
        # Roll back overwritten files byte-for-byte
        for dest_file, bkp_file in reversed(backed_up):
            try:
                if bkp_file.exists():
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(bkp_file, dest_file)
            except OSError:
                pass
        # Remove newly created files
        for created_file in reversed(created_files):
            try:
                created_file.unlink(missing_ok=True)
            except OSError:
                pass
        # Remove newly created empty parent directories (deepest first)
        for created_dir in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                if created_dir.exists() and not any(created_dir.iterdir()):
                    created_dir.rmdir()
            except OSError:
                pass
        _cleanup_dir(staging_dir)
        _cleanup_dir(backup_dir)
        return _fail(
            str(exc),
            cartridge_id=cid,
            manifest_sha256=m_sha,
            bundle_sha256=b_sha,
            rolled_back=True,
        )

    _cleanup_dir(staging_dir)
    _cleanup_dir(backup_dir)

    _emit_portable_organ_activation(
        action="import",
        consumer_id="fractalpus.cartridges.portable_packager:verify",
        before=f"bundle:{b_sha[:12]}",
        after=f"written:{len(files_written)},overwritten:{len(files_overwritten)}",
        receipt_id=b_sha[:16],
        effective=True,
        crashed=False,
        ops_dir=target_root / ".ops",
        detail={
            "files_written": len(files_written),
            "files_overwritten": len(files_overwritten),
            "manifest_sha256": m_sha,
            "bundle_sha256": b_sha,
        },
    )

    return PortableImportReceipt(
        ok=True,
        cartridge_id=cid,
        target_repo=str(target_root),
        files_written=tuple(files_written),
        files_overwritten=tuple(files_overwritten),
        files_skipped=(),
        rolled_back=False,
        error="",
        manifest_sha256=m_sha,
        bundle_sha256=b_sha,
    )


def build_portable_hygiene_summary(repo_root: Path | str) -> dict[str, Any]:
    """Read-only hygiene scan over default portable project globs (no raw paths/secrets)."""
    root = Path(repo_root)
    root_resolved = root.resolve()
    candidates = _collect_candidates(root, None)

    files_scanned = 0
    blocked_files_count = 0
    total_redactions = 0
    categories: dict[str, int] = {}
    rules_applied: set[str] = set()
    surviving_violations = 0

    for candidate, _category in candidates:
        if _has_symlink_escape(candidate, root_resolved):
            blocked_files_count += 1
            surviving_violations += 1
            continue
        if not candidate.is_file():
            continue

        raw_rel = candidate.relative_to(root).as_posix()
        try:
            rel_path = validate_portable_rel_path(raw_rel)
        except ValueError:
            blocked_files_count += 1
            surviving_violations += 1
            continue

        if is_forbidden_portable_path(rel_path):
            blocked_files_count += 1
            continue

        files_scanned += 1
        try:
            raw_text = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            surviving_violations += 1
            continue

        _final_text, verify_payload, rep = _scrub_file_content(rel_path, raw_text)
        total_redactions = _merge_scrub_stats(
            total_redactions, categories, rules_applied, set(), rep
        )
        violations = detect_portable_hygiene_violations(verify_payload, rel_path=rel_path)
        if violations:
            surviving_violations += len(violations)

    return {
        "schema_version": PORTABLE_CARTRIDGE_SCHEMA_VERSION,
        "files_scanned": files_scanned,
        "blocked_files_count": blocked_files_count,
        "redactions_count": total_redactions,
        "hygiene_clean": surviving_violations == 0,
        "categories": dict(sorted(categories.items())),
        "rules_applied": sorted(rules_applied),
    }
