"""Local/file-backed registry for Fractalpus Depot SmartScript packs.

Pure Python 3.10+ stdlib only (no external dependencies).
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.trust_score_and_revocation_bus import (
    DEFAULT_TRUST_KRL_REL_PATH,
    MIN_HEALTHY_TRUST_SCORE,
    PackTrustAssessment,
    assess_pack_trust,
)
from fractalpus.smartscripts.port_graph import PortSpec

__all__ = [
    "DEFAULT_DEPOT_GITHUB_REPO",
    "DEFAULT_DEPOT_PACKAGE_NAME",
    "DepotManifest",
    "DepotPackEntry",
    "DepotRegistry",
    "DepotRegistryError",
    "PackNotFoundError",
    "PackQuarantinedError",
    "PackRef",
    "detect_depot_version_drift",
]

DEFAULT_DEPOT_PACKAGE_NAME = "smartscript-depot"
DEFAULT_DEPOT_GITHUB_REPO = "josh-p-dev/Smartscript-Depot"

_IDENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REF_RE = re.compile(r"^depot/([^/@]+)/([^/@]+)@(.+)$")
_DEPOT_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _parse_depot_semver(raw: Any) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse SemVer 2.0.0 with optional leading ``v``/``V`` into a numeric tuple."""
    if not isinstance(raw, str):
        return None
    match = _DEPOT_SEMVER_RE.match(raw.strip())
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw is not None else ()
    return (major, minor, patch, prerelease)


def _compare_depot_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare parsed depot SemVer tuples numerically; return -1, 0, or 1."""
    core_a, core_b = (a[0], a[1], a[2]), (b[0], b[1], b[2])
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1
    pre_a, pre_b = a[3], b[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        a_num = id_a.isascii() and id_a.isdigit()
        b_num = id_b.isascii() and id_b.isdigit()
        if a_num and b_num:
            return -1 if int(id_a) < int(id_b) else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def detect_depot_version_drift(
    *,
    package_name: str = DEFAULT_DEPOT_PACKAGE_NAME,
    installed_version: str | None = None,
    latest_version: str | None = None,
    github_repo: str = DEFAULT_DEPOT_GITHUB_REPO,
    api_base_url: str = "https://api.github.com",
    timeout: float = 5.0,
    offline: bool = False,
    upgrade_command: str | None = None,
) -> dict[str, Any]:
    """Detect read-only version drift for an installed ``smartscript-depot`` package.

    Pure stdlib, zero silent mutations, graceful offline/network degradation.
    """
    checked_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    base_result: dict[str, Any] = {
        "ok": True,
        "package": package_name,
        "status": "up_to_date",
        "installed_version": None,
        "latest_version": None,
        "drifted": False,
        "upgrade_hint": "",
        "checked_at_utc": checked_at_utc,
        "github_repo": github_repo,
        "error": "",
    }

    if installed_version is None:
        try:
            raw_installed: str | None = importlib.metadata.version(package_name)
        except importlib.metadata.PackageNotFoundError:
            base_result["status"] = "missing"
            base_result["upgrade_hint"] = (
                upgrade_command
                or f"python -m pip install --upgrade git+https://github.com/{github_repo}.git"
            )
            if latest_version is not None:
                base_result["latest_version"] = str(latest_version).strip().lstrip("vV") or None
            return base_result
    else:
        raw_installed = str(installed_version)

    norm_installed = raw_installed.strip().lstrip("vV")
    base_result["installed_version"] = norm_installed or None

    raw_latest: str
    if latest_version is None:
        if offline:
            base_result["status"] = "offline"
            base_result["error"] = "offline"
            return base_result
        url = f"{api_base_url.rstrip('/')}/repos/{github_repo}/releases/latest"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "fractalpus-depot-drift",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            base_result["status"] = "offline"
            base_result["error"] = str(exc)
            return base_result
        tag_name = str(payload.get("tag_name") or "").strip() if isinstance(payload, Mapping) else ""
        if not tag_name:
            base_result["status"] = "offline"
            base_result["error"] = "missing_tag_name"
            return base_result
        raw_latest = tag_name
    else:
        raw_latest = str(latest_version)

    norm_latest = raw_latest.strip().lstrip("vV")
    base_result["latest_version"] = norm_latest or None

    parsed_installed = _parse_depot_semver(raw_installed)
    parsed_latest = _parse_depot_semver(raw_latest)
    if parsed_installed is None or parsed_latest is None:
        base_result["ok"] = False
        base_result["status"] = "invalid_version"
        base_result["drifted"] = False
        base_result["upgrade_hint"] = ""
        if parsed_installed is None and parsed_latest is None:
            base_result["error"] = "invalid_installed_and_latest_version"
        elif parsed_installed is None:
            base_result["error"] = "invalid_installed_version"
        else:
            base_result["error"] = "invalid_latest_version"
        return base_result

    if _compare_depot_semver(parsed_installed, parsed_latest) < 0:
        base_result["status"] = "outdated"
        base_result["drifted"] = True
        base_result["upgrade_hint"] = (
            upgrade_command
            or f"python -m pip install --upgrade git+https://github.com/{github_repo}.git@v{norm_latest}"
        )
        return base_result

    base_result["status"] = "up_to_date"
    base_result["drifted"] = False
    base_result["upgrade_hint"] = ""
    return base_result


class DepotRegistryError(Exception):
    """Base error raised for Depot registry validation or loading failures."""


class PackNotFoundError(DepotRegistryError):
    """Raised when a requested Depot pack reference cannot be resolved."""


class PackQuarantinedError(DepotRegistryError):
    """Raised fail-closed when a requested Depot pack is quarantined by KRL policy."""


def _normalize_sha256(raw: str) -> str:
    cleaned = str(raw).strip()
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:]
    cleaned = cleaned.strip().lower()
    if cleaned and not _SHA256_RE.match(cleaned):
        raise DepotRegistryError(f"Invalid sha256 digest: {raw!r}")
    return cleaned


def _parse_ports(raw: Any) -> tuple[PortSpec, ...]:
    if not raw:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    parsed: list[PortSpec] = []
    for item in items:
        if isinstance(item, PortSpec):
            parsed.append(item)
        elif isinstance(item, Mapping):
            parsed.append(PortSpec.from_dict(item))
        elif isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if ":" in text:
                port_name, schema_type = text.split(":", 1)
                parsed.append(
                    PortSpec(
                        port=port_name.strip() or schema_type.strip().lower(),
                        schema_type=schema_type.strip() or "Any",
                    )
                )
            else:
                parsed.append(PortSpec(port=text.lower(), schema_type=text))
    return tuple(parsed)


@dataclass(frozen=True)
class PackRef:
    """Parsed reference to a Fractalpus Depot pack."""

    namespace: str
    name: str
    version: str | None = None
    sha256: str | None = None

    @property
    def pack_id(self) -> str:
        return f"depot/{self.namespace}/{self.name}"

    @property
    def canonical(self) -> str:
        if self.sha256:
            return f"depot/{self.namespace}/{self.name}@sha256:{self.sha256}"
        return f"depot/{self.namespace}/{self.name}@{self.version}"

    @classmethod
    def parse(cls, ref_str: str) -> PackRef:
        if not isinstance(ref_str, str):
            raise DepotRegistryError(f"Pack reference must be a string, got {type(ref_str).__name__}")
        cleaned = ref_str.strip()
        match = _REF_RE.match(cleaned)
        if not match:
            raise DepotRegistryError(
                f"Invalid pack reference {ref_str!r}; expected depot/<namespace>/<name>@<version|sha256:<hex>>"
            )
        raw_ns, raw_name, qualifier = match.groups()
        if not _IDENT_RE.match(raw_ns):
            raise DepotRegistryError(f"Invalid pack namespace {raw_ns!r}")
        if not _IDENT_RE.match(raw_name):
            raise DepotRegistryError(f"Invalid pack name {raw_name!r}")

        namespace = raw_ns.lower()
        name = raw_name.lower()
        qual = qualifier.strip()
        if not qual:
            raise DepotRegistryError(f"Missing version or sha256 qualifier in {ref_str!r}")

        if qual.lower().startswith("sha256:"):
            digest = qual[7:].strip()
            if not _SHA256_RE.match(digest):
                raise DepotRegistryError(f"Invalid sha256 digest in pack reference {ref_str!r}")
            return cls(namespace=namespace, name=name, version=None, sha256=digest.lower())

        if "/" in qual or any(ch.isspace() for ch in qual):
            raise DepotRegistryError(f"Invalid version qualifier {qual!r} in {ref_str!r}")
        return cls(namespace=namespace, name=name, version=qual, sha256=None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "namespace": self.namespace,
            "name": self.name,
            "version": self.version,
            "sha256": self.sha256,
            "canonical": self.canonical,
        }


@dataclass(frozen=True)
class DepotPackEntry:
    """Single pack entry stored in a :class:`DepotManifest`."""

    pack_id: str
    namespace: str
    name: str
    version: str
    sha256: str
    description: str = ""
    inputs: tuple[PortSpec, ...] = ()
    outputs: tuple[PortSpec, ...] = ()
    payload_path: str | None = None
    payload_content: str | bytes | Mapping[str, Any] | None = None
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    signature: str | None = None
    signature_alg: str | None = None
    signer: str | None = None

    @property
    def ref(self) -> str:
        return f"{self.pack_id}@sha256:{self.sha256}"

    def to_dict(self) -> dict[str, Any]:
        payload_content_out: Any = self.payload_content
        if isinstance(payload_content_out, bytes):
            payload_content_out = payload_content_out.decode("utf-8", errors="replace")
        elif isinstance(payload_content_out, Mapping):
            payload_content_out = dict(payload_content_out)
        data: dict[str, Any] = {
            "pack_id": self.pack_id,
            "namespace": self.namespace,
            "name": self.name,
            "version": self.version,
            "sha256": self.sha256,
            "ref": self.ref,
            "description": self.description,
            "inputs": [p.to_dict() for p in self.inputs],
            "outputs": [p.to_dict() for p in self.outputs],
            "payload_path": self.payload_path,
            "payload_content": payload_content_out,
            "tags": list(self.tags),
            "metadata": dict(self.metadata),
        }
        if self.signature is not None:
            data["signature"] = self.signature
        if self.signature_alg is not None:
            data["signature_alg"] = self.signature_alg
        if self.signer is not None:
            data["signer"] = self.signer
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DepotPackEntry:
        raw_ns = str(data.get("namespace") or "").strip()
        raw_name = str(data.get("name") or "").strip()
        raw_pack_id = str(data.get("pack_id") or data.get("id") or "").strip()

        if raw_pack_id.startswith("depot/") and (not raw_ns or not raw_name):
            parts = raw_pack_id.split("/")
            if len(parts) == 3:
                raw_ns = raw_ns or parts[1]
                raw_name = raw_name or parts[2]

        if not raw_ns or not raw_name:
            raise DepotRegistryError(
                f"Depot pack entry requires namespace and name (got pack_id={raw_pack_id!r})"
            )
        if not _IDENT_RE.match(raw_ns) or not _IDENT_RE.match(raw_name):
            raise DepotRegistryError(
                f"Invalid namespace/name in depot pack entry: {raw_ns!r}/{raw_name!r}"
            )

        namespace = raw_ns.lower()
        name = raw_name.lower()
        pack_id = f"depot/{namespace}/{name}"
        version = str(data.get("version") or "0.0.0").strip()
        sha256 = _normalize_sha256(str(data.get("sha256") or ""))
        description = str(data.get("description") or "")

        raw_inputs = data.get("inputs") if data.get("inputs") is not None else data.get("consumes")
        raw_outputs = data.get("outputs") if data.get("outputs") is not None else data.get("produces")
        inputs = _parse_ports(raw_inputs)
        outputs = _parse_ports(raw_outputs)

        raw_tags = data.get("tags") or ()
        if isinstance(raw_tags, (list, tuple)):
            tags = tuple(str(t).strip() for t in raw_tags if str(t).strip())
        elif isinstance(raw_tags, str) and raw_tags.strip():
            tags = tuple(t.strip() for t in raw_tags.split(",") if t.strip())
        else:
            tags = ()

        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        payload_path_raw = data.get("payload_path")
        payload_path = str(payload_path_raw) if payload_path_raw else None
        payload_content = data.get("payload_content")

        raw_sig = data.get("signature")
        signature = str(raw_sig).strip() if isinstance(raw_sig, str) and raw_sig.strip() else None
        raw_sig_alg = data.get("signature_alg")
        signature_alg = (
            str(raw_sig_alg).strip().lower()
            if isinstance(raw_sig_alg, str) and raw_sig_alg.strip()
            else None
        )
        raw_signer = data.get("signer")
        signer = str(raw_signer).strip() if isinstance(raw_signer, str) and raw_signer.strip() else None

        return cls(
            pack_id=pack_id,
            namespace=namespace,
            name=name,
            version=version,
            sha256=sha256,
            description=description,
            inputs=inputs,
            outputs=outputs,
            payload_path=payload_path,
            payload_content=payload_content,
            tags=tags,
            metadata=metadata,
            signature=signature,
            signature_alg=signature_alg,
            signer=signer,
        )


@dataclass(frozen=True)
class DepotManifest:
    """Manifest describing a collection of Depot packs."""

    schema_version: str = "depot.v1"
    name: str = "local"
    packs: tuple[DepotPackEntry, ...] = ()
    source: str = ""
    signature: str | None = None
    signature_alg: str | None = None
    signer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "name": self.name,
            "source": self.source,
            "packs": [p.to_dict() for p in self.packs],
        }
        if self.signature is not None:
            data["signature"] = self.signature
        if self.signature_alg is not None:
            data["signature_alg"] = self.signature_alg
        if self.signer is not None:
            data["signer"] = self.signer
        return data

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        source: str = "",
        base_dir: Path | None = None,
    ) -> DepotManifest:
        del base_dir  # reserved for callers passing base directory context
        schema_version = str(data.get("schema_version") or "depot.v1")
        name = str(data.get("name") or "local")
        manifest_source = source or str(data.get("source") or "")
        raw_packs = data.get("packs") or ()
        if not isinstance(raw_packs, (list, tuple)):
            raise DepotRegistryError("Depot manifest 'packs' must be a list")
        packs: list[DepotPackEntry] = []
        for item in raw_packs:
            if isinstance(item, DepotPackEntry):
                packs.append(item)
            elif isinstance(item, Mapping):
                packs.append(DepotPackEntry.from_dict(item))
            else:
                raise DepotRegistryError(f"Invalid pack entry type: {type(item).__name__}")
        raw_sig = data.get("signature")
        signature = str(raw_sig).strip() if isinstance(raw_sig, str) and raw_sig.strip() else None
        raw_sig_alg = data.get("signature_alg")
        signature_alg = (
            str(raw_sig_alg).strip().lower()
            if isinstance(raw_sig_alg, str) and raw_sig_alg.strip()
            else None
        )
        raw_signer = data.get("signer")
        signer = str(raw_signer).strip() if isinstance(raw_signer, str) and raw_signer.strip() else None
        return cls(
            schema_version=schema_version,
            name=name,
            packs=tuple(packs),
            source=manifest_source,
            signature=signature,
            signature_alg=signature_alg,
            signer=signer,
        )


class DepotRegistry:
    """In-memory and file/directory-backed registry for Depot packs."""

    def __init__(
        self,
        *,
        manifest: DepotManifest | None = None,
        base_dir: Path | None = None,
        krl: Any = None,
        krl_path: str | Path | None = None,
        quarantined_signers: Iterable[str] | None = None,
    ) -> None:
        self.manifest = manifest or DepotManifest()
        self.base_dir = Path(base_dir) if base_dir is not None else None
        self._entries: list[DepotPackEntry] = list(self.manifest.packs)
        self._krl: Any = krl
        self._krl_path: Path | None = Path(krl_path) if krl_path is not None else None
        self._quarantined_signers: frozenset[str] = frozenset(
            s.strip() for s in (quarantined_signers or ()) if isinstance(s, str) and s.strip()
        )

    def _effective_krl(self) -> Any:
        if self._krl is not None:
            return self._krl
        if self._krl_path is not None:
            return self._krl_path
        if self.base_dir is not None:
            for candidate in (self.base_dir / "krl.json", self.base_dir / DEFAULT_TRUST_KRL_REL_PATH):
                if candidate.is_file():
                    return candidate
        return None

    def attach_krl(
        self,
        krl: Any = None,
        *,
        krl_path: str | Path | None = None,
        quarantined_signers: Iterable[str] | None = None,
    ) -> None:
        """Attach or replace the active KRL snapshot/path used for fail-closed quarantine."""
        self._krl = krl
        if krl_path is not None:
            self._krl_path = Path(krl_path)
        if quarantined_signers is not None:
            self._quarantined_signers = frozenset(
                s.strip() for s in quarantined_signers if isinstance(s, str) and s.strip()
            )

    def assess_pack_trust(self, entry: DepotPackEntry) -> PackTrustAssessment:
        """Score a pack entry deterministically and evaluate fail-closed KRL quarantine."""
        return assess_pack_trust(
            entry,
            krl=self._effective_krl(),
            quarantined_signers=self._quarantined_signers,
        )

    def is_quarantined(self, entry: DepotPackEntry) -> bool:
        """Return ``True`` when the pack entry is quarantined by KRL policy."""
        return self.assess_pack_trust(entry).quarantined

    def list_trusted_packs(self, *, min_score: float = MIN_HEALTHY_TRUST_SCORE) -> list[DepotPackEntry]:
        """Return non-quarantined packs meeting at least ``min_score``."""
        trusted: list[DepotPackEntry] = []
        for entry in self._entries:
            assessment = self.assess_pack_trust(entry)
            if not assessment.quarantined and assessment.trust_score >= min_score:
                trusted.append(entry)
        return trusted

    def quarantined_entries(self) -> list[DepotPackEntry]:
        """Return all currently quarantined pack entries."""
        return [entry for entry in self._entries if self.is_quarantined(entry)]

    @classmethod
    def from_json_file(cls, path: str | Path) -> DepotRegistry:
        manifest_path = Path(path)
        if not manifest_path.is_file():
            raise DepotRegistryError(f"Depot manifest file not found: {manifest_path}")
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DepotRegistryError(f"Failed to read depot manifest {manifest_path}: {exc}") from exc
        if not isinstance(data, Mapping):
            raise DepotRegistryError(f"Depot manifest must be a JSON object: {manifest_path}")
        manifest = DepotManifest.from_dict(data, source=str(manifest_path), base_dir=manifest_path.parent)
        return cls(manifest=manifest, base_dir=manifest_path.parent)

    @classmethod
    def from_directory(cls, directory: str | Path) -> DepotRegistry:
        dir_path = Path(directory)
        if not dir_path.is_dir():
            raise DepotRegistryError(f"Depot directory not found: {dir_path}")

        for index_name in ("index.json", "manifest.json"):
            candidate = dir_path / index_name
            if candidate.is_file():
                return cls.from_json_file(candidate)

        entries: list[DepotPackEntry] = []
        for json_file in sorted(dir_path.glob("*.json")):
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DepotRegistryError(f"Failed to read pack manifest {json_file}: {exc}") from exc
            if not isinstance(data, Mapping):
                raise DepotRegistryError(f"Pack manifest must be a JSON object: {json_file}")
            if "packs" in data and isinstance(data["packs"], (list, tuple)):
                sub_manifest = DepotManifest.from_dict(data, source=str(json_file), base_dir=dir_path)
                entries.extend(sub_manifest.packs)
            else:
                entries.append(DepotPackEntry.from_dict(data))

        manifest = DepotManifest(name=dir_path.name, packs=tuple(entries), source=str(dir_path))
        return cls(manifest=manifest, base_dir=dir_path)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        base_dir: Path | None = None,
        source: str = "memory",
    ) -> DepotRegistry:
        manifest = DepotManifest.from_dict(data, source=source, base_dir=base_dir)
        return cls(manifest=manifest, base_dir=base_dir)

    def add_entry(self, entry: DepotPackEntry) -> None:
        entry_id = entry.pack_id.lower()
        entry_sha = entry.sha256.lower() if entry.sha256 else ""
        filtered: list[DepotPackEntry] = []
        replaced = False
        for existing in self._entries:
            same_version = (
                existing.pack_id.lower() == entry_id and existing.version == entry.version
            )
            same_sha = bool(
                entry_sha
                and existing.pack_id.lower() == entry_id
                and existing.sha256.lower() == entry_sha
            )
            if same_version or same_sha:
                if not replaced:
                    filtered.append(entry)
                    replaced = True
                continue
            filtered.append(existing)
        if not replaced:
            filtered.append(entry)
        self._entries = filtered
        self.manifest = DepotManifest(
            schema_version=self.manifest.schema_version,
            name=self.manifest.name,
            packs=tuple(self._entries),
            source=self.manifest.source,
            signature=self.manifest.signature,
            signature_alg=self.manifest.signature_alg,
            signer=self.manifest.signer,
        )

    def resolve(self, ref_str: str) -> DepotPackEntry:
        ref = PackRef.parse(ref_str)
        for entry in self._entries:
            if entry.pack_id.lower() != ref.pack_id:
                continue
            matched = (
                entry.sha256.lower() == ref.sha256
                if ref.sha256 is not None
                else entry.version == ref.version
            )
            if matched:
                assessment = self.assess_pack_trust(entry)
                if assessment.quarantined:
                    reasons = ", ".join(assessment.reasons)
                    raise PackQuarantinedError(
                        f"Depot pack {entry.pack_id} is quarantined ({reasons})"
                    )
                return entry
        raise PackNotFoundError(f"Depot pack not found: {ref.canonical}")

    def load_payload(self, entry: DepotPackEntry) -> bytes:
        assessment = self.assess_pack_trust(entry)
        if assessment.quarantined:
            reasons = ", ".join(assessment.reasons)
            raise PackQuarantinedError(
                f"Depot pack {entry.pack_id} is quarantined ({reasons})"
            )
        if entry.payload_path:
            path = Path(entry.payload_path)
            if self.base_dir is not None:
                if not path.is_absolute():
                    path = self.base_dir / path
                base_resolved = self.base_dir.resolve()
                target_resolved = path.resolve()
                if not target_resolved.is_relative_to(base_resolved):
                    raise DepotRegistryError(
                        f"Pack payload path escapes registry base_dir for {entry.pack_id}: {entry.payload_path}"
                    )
            elif ".." in path.parts:
                raise DepotRegistryError(
                    f"Pack payload path escapes registry base_dir for {entry.pack_id}: {entry.payload_path}"
                )
            if not path.is_file():
                raise DepotRegistryError(f"Pack payload file not found for {entry.pack_id}: {path}")
            try:
                return path.read_bytes()
            except OSError as exc:
                raise DepotRegistryError(
                    f"Failed to read pack payload for {entry.pack_id} ({path}): {exc}"
                ) from exc

        if entry.payload_content is not None:
            content = entry.payload_content
            if isinstance(content, bytes):
                return content
            if isinstance(content, str):
                return content.encode("utf-8")
            if isinstance(content, Mapping):
                return json.dumps(
                    content,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            raise DepotRegistryError(
                f"Unsupported payload_content type for {entry.pack_id}: {type(content).__name__}"
            )

        raise DepotRegistryError(f"No payload available for depot pack {entry.pack_id}")

    def search(self, query: str | None = None, namespace: str | None = None) -> list[DepotPackEntry]:
        norm_ns = namespace.strip().lower() if namespace else None
        norm_q = query.strip().lower() if query else None
        results: list[DepotPackEntry] = []
        for entry in self._entries:
            if norm_ns and entry.namespace.lower() != norm_ns:
                continue
            if norm_q:
                haystack = " ".join(
                    (
                        entry.pack_id,
                        entry.namespace,
                        entry.name,
                        entry.version,
                        entry.description,
                        " ".join(entry.tags),
                    )
                ).lower()
                if norm_q not in haystack:
                    continue
            results.append(entry)
        return results

    def list_packs(self) -> list[DepotPackEntry]:
        return list(self._entries)

    def resolve_uri(
        self,
        uri: str,
        *,
        lockfile_path: str | Path | None = None,
        sources: tuple[Any, ...] | list[Any] | None = None,
        repo_root: str | Path | None = None,
        require_pinned: bool = True,
        update_lockfile: bool = True,
    ) -> Any:
        """Resolve ``depot://library/<pack>@<ver>`` with optional SHA-256 ``depot.lock.json`` verification."""
        from fractalpus.depot.lockfile_resolver import (
            FederatedSource,
            default_federated_sources,
            parse_depot_uri,
            resolve_depot_uri,
        )

        namespace, name, version = parse_depot_uri(uri)
        registry_ref = f"depot/{namespace}/{name}@{version}"

        def _fetcher(src: FederatedSource, target_uri: str) -> tuple[bytes, str] | None:
            del target_uri
            if src.source_type == "registry":
                try:
                    entry = self.resolve(registry_ref)
                except PackNotFoundError:
                    return None
                return self.load_payload(entry), src.name
            if src.source_type == "local_ops":
                local_dir = Path(src.location)
                for candidate in (
                    local_dir / namespace / f"{name}@{version}.json",
                    local_dir / f"{name}@{version}.json",
                    local_dir / namespace / name / f"{version}.json",
                ):
                    if candidate.is_file():
                        return candidate.read_bytes(), src.name
            return None

        active_sources = list(sources) if sources is not None else [
            FederatedSource(name=self.manifest.name or "registry", source_type="registry", location=self.manifest.source),
            *default_federated_sources(repo_root),
        ]
        return resolve_depot_uri(
            uri,
            lockfile_path=lockfile_path,
            sources=active_sources,
            repo_root=repo_root,
            fetcher=_fetcher,
            require_pinned=require_pinned,
            update_lockfile=update_lockfile,
        )
