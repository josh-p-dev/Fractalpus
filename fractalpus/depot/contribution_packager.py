"""Local+Depot SmartScript Recombiner, Anti-Slop Quality Gate & Consent-Gated PR Packager.

Pure Python 3.10+ stdlib only (no external packages).

Provides:
- Deterministic ``smartscript.v2.1`` recombination of local SmartScripts and
  cached public ``depot://`` packs with zero invented concurrency/count caps.
- Fail-closed Anti-Slop quality gate checking behavioral tests, schema &
  constitution compliance, Bucket-A secrets/machine-local host paths, and
  configurable private-repo IP leakage denylists.
- Mandatory verbatim typed repo-name consent gate with zero bypass flags.
- Local-only signed PR bundle emitter (``manifest.json``, ``diff_preview.patch``,
  ``quality_report.json``, ``BUNDLE_SHA256SUMS.txt``, ``bundle_receipt.json``).
  Never pushes, opens PRs, or merges automatically.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .depot_verifier import canonical_manifest_bytes, compute_sha256
from .pack_sync_v21 import (
    SCHEMA_VERSION_V21,
    compute_pack_v21_sha256,
    normalize_repo_relative_posix_path,
    scan_sensitive_content,
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DEPOT_URI_RE = re.compile(r"^(?:depot://|depot/)([a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+)(?:@([^\s]+))?$")

_INVENTED_CAP_MARKERS: tuple[str, ...] = (
    "HARD_CAP_",
    "MAX_WORKERS",
    "MAX_TABS",
    "clamp_worker_concurrency",
)

_HOLLOWING_MARKERS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "QUAL-HOLLOW-BPY",
        re.compile(r"blender\s+--background\s+--python"),
        "Hollowing shortcut detected (blender --background --python)",
    ),
    (
        "QUAL-HOLLOW-FLUIDSYNTH",
        re.compile(r"\bfluidsynth\b"),
        "Hollowing shortcut detected (fluidsynth CLI)",
    ),
    (
        "QUAL-HOLLOW-REAPER",
        re.compile(r"reaper\s+-renderproject"),
        "Hollowing shortcut detected (reaper -renderproject)",
    ),
    (
        "QUAL-HOLLOW-WM-SETTEXT",
        re.compile(r"\bWM_SETTEXT\b"),
        "Hollowing shortcut detected (WM_SETTEXT bypass)",
    ),
    (
        "QUAL-HOLLOW-CDP-EVAL",
        re.compile(r"\bRuntime\.evaluate\b"),
        "Hollowing shortcut detected (CDP Runtime.evaluate bypass)",
    ),
)

try:
    from fractalpus.security.smartscript_share_consent import (
        require_verbatim_smartscript_share_consent as _upstream_require_consent,
    )
except ImportError:
    _upstream_require_consent = None  # type: ignore[assignment]


def require_verbatim_smartscript_share_consent(
    consent_receipt: Mapping[str, Any] | None,
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, Any]:
    """Verify exact verbatim human consent to share SmartScripts from source to target repo.

    Delegates to ``fractalpus.security.smartscript_share_consent`` when available,
    otherwise enforces the identical fail-closed contract locally.
    Zero bypass flags are accepted.
    """
    if _upstream_require_consent is not None:
        _upstream_require_consent(
            consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        return dict(consent_receipt) if isinstance(consent_receipt, Mapping) else {}

    if not isinstance(consent_receipt, Mapping) or isinstance(consent_receipt, bool):
        raise PermissionError(
            "SmartScript sharing requires a verbatim human consent receipt."
        )

    expected_source = str(source_repo_name or "").strip()
    expected_target = str(target_repo or "").strip()
    expected_sha = str(pack_sha256 or "").strip().lower()
    if not expected_source or not expected_target:
        raise PermissionError(
            "source_repo_name and target_repo must be non-empty."
        )
    if not _HEX64_RE.fullmatch(expected_sha):
        raise PermissionError(
            "pack_sha256 must be a 64-char lowercase SHA-256 hex digest."
        )

    if str(consent_receipt.get("source_repo_name") or "").strip() != expected_source:
        raise PermissionError("Consent receipt source_repo_name mismatch.")
    if str(consent_receipt.get("target_repo") or "").strip() != expected_target:
        raise PermissionError("Consent receipt target_repo mismatch.")
    if str(consent_receipt.get("pack_sha256") or "").strip().lower() != expected_sha:
        raise PermissionError("Consent receipt pack_sha256 mismatch.")

    expected_phrase = (
        f"I CONSENT TO SHARE SMARTSCRIPTS FROM {expected_source} TO {expected_target}"
    )
    raw_phrase = consent_receipt.get("typed_phrase")
    if raw_phrase is None:
        raw_phrase = consent_receipt.get("phrase")
    if not isinstance(raw_phrase, str):
        raise PermissionError("Consent receipt must contain a string typed_phrase.")
    typed_phrase = raw_phrase.strip()
    if not typed_phrase or not hmac.compare_digest(typed_phrase, expected_phrase):
        raise PermissionError(
            "Consent receipt typed_phrase does not match required verbatim phrase."
        )
    return dict(consent_receipt)


__all__ = [
    "SCHEMA_VERSION_V21",
    "BundleReceipt",
    "ContributionPackagerError",
    "QualityFinding",
    "QualityGateError",
    "QualityReport",
    "RecombinedManifest",
    "SmartScriptEntry",
    "build_recombined_manifest",
    "emit_local_pr_bundle",
    "require_verbatim_smartscript_share_consent",
    "run_anti_slop_quality_gate",
]


class ContributionPackagerError(Exception):
    """Base error for contribution packaging failures."""


class QualityGateError(ContributionPackagerError):
    """Raised when the Anti-Slop quality gate fails."""

    def __init__(self, message: str, report: QualityReport) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True)
class SmartScriptEntry:
    """Single local or ``depot://`` SmartScript included in a recombined manifest."""

    script_id: str
    source: str  # "local" or normalized "depot://<ns>/<name>[@ref]"
    files: dict[str, str]
    test_files: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "script_id": self.script_id,
            "source": self.source,
            "files": {k: self.files[k] for k in sorted(self.files)},
            "test_files": {k: self.test_files[k] for k in sorted(self.test_files)},
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RecombinedManifest:
    """Deterministic ``smartscript.v2.1`` manifest combining local and depot SmartScripts."""

    schema_version: str
    pack_id: str
    version: str
    source_repo_name: str
    target_repo: str
    entries: tuple[SmartScriptEntry, ...]
    files: dict[str, str]
    metadata: dict[str, Any]
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "version": self.version,
            "source_repo_name": self.source_repo_name,
            "target_repo": self.target_repo,
            "entries": [e.to_dict() for e in self.entries],
            "files": {k: self.files[k] for k in sorted(self.files)},
            "metadata": dict(self.metadata),
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class QualityFinding:
    """Single finding emitted by the Anti-Slop quality gate."""

    rule_id: str
    severity: str  # "BLOCK" or "WARN"
    context: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "context": self.context,
            "message": self.message,
        }


@dataclass(frozen=True)
class QualityReport:
    """Result of running the Anti-Slop quality gate on a recombined manifest."""

    ok: bool
    manifest_sha256: str
    findings: tuple[QualityFinding, ...]
    checked_scripts: int
    checked_files: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "manifest_sha256": self.manifest_sha256,
            "checked_scripts": self.checked_scripts,
            "checked_files": self.checked_files,
            "findings": [f.to_dict() for f in self.findings],
        }


@dataclass(frozen=True)
class BundleReceipt:
    """Receipt describing a locally emitted, signed PR bundle directory."""

    bundle_dir: str
    manifest_sha256: str
    bundle_sha256: str
    source_repo_name: str
    target_repo: str
    files: tuple[str, ...]
    created_at: str
    network_action_performed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_dir": self.bundle_dir,
            "manifest_sha256": self.manifest_sha256,
            "bundle_sha256": self.bundle_sha256,
            "source_repo_name": self.source_repo_name,
            "target_repo": self.target_repo,
            "files": list(self.files),
            "created_at": self.created_at,
            "network_action_performed": self.network_action_performed,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, _normalize_text(text).encode("utf-8"))


def _normalize_depot_uri(raw: str) -> str:
    match = _DEPOT_URI_RE.fullmatch(raw.strip())
    if not match:
        raise ContributionPackagerError(f"Invalid depot URI reference: {raw!r}")
    body = match.group(1)
    ref = match.group(2)
    return f"depot://{body}@{ref}" if ref else f"depot://{body}"


def build_recombined_manifest(
    *,
    pack_id: str,
    version: str,
    source_repo_name: str,
    target_repo: str,
    local_scripts: Sequence[Mapping[str, Any]] = (),
    depot_packs: Sequence[Mapping[str, Any]] = (),
    metadata: Mapping[str, Any] | None = None,
) -> RecombinedManifest:
    """Deterministically recombine local SmartScripts and public ``depot://`` packs.

    Produces a ``smartscript.v2.1`` manifest with canonical SHA-256 provenance.
    Zero artificial caps are imposed on script or file counts.
    """
    clean_pack_id = str(pack_id or "").strip()
    clean_version = str(version or "").strip()
    clean_source = str(source_repo_name or "").strip()
    clean_target = str(target_repo or "").strip()
    if not clean_pack_id:
        raise ContributionPackagerError("pack_id must be non-empty")
    if not clean_version:
        raise ContributionPackagerError("version must be non-empty")
    if not clean_source or not clean_target:
        raise ContributionPackagerError("source_repo_name and target_repo must be non-empty")

    entries: list[SmartScriptEntry] = []
    merged_files: dict[str, str] = {}
    seen_ids: set[str] = set()

    def _add_entry(raw: Mapping[str, Any], *, is_depot: bool) -> None:
        script_id = str(raw.get("script_id") or raw.get("pack_id") or raw.get("id") or "").strip()
        if not script_id:
            raise ContributionPackagerError("Each entry requires a non-empty 'script_id' or 'pack_id'")
        if script_id in seen_ids:
            raise ContributionPackagerError(f"Duplicate script_id in recombination: {script_id!r}")
        seen_ids.add(script_id)

        if is_depot:
            raw_uri = str(raw.get("uri") or raw.get("ref") or f"depot://{script_id}").strip()
            source = _normalize_depot_uri(raw_uri)
        else:
            source = "local"

        raw_files = raw.get("files")
        if not isinstance(raw_files, Mapping) or not raw_files:
            raise ContributionPackagerError(f"Entry {script_id!r} requires a non-empty 'files' mapping")
        norm_files: dict[str, str] = {}
        for path_key, content in raw_files.items():
            if not isinstance(content, str):
                raise ContributionPackagerError(f"File content for {path_key!r} must be a string")
            norm_path = normalize_repo_relative_posix_path(str(path_key))
            norm_content = _normalize_text(content)
            if norm_path in merged_files:
                raise ContributionPackagerError(f"Duplicate normalized file path: {norm_path!r}")
            norm_files[norm_path] = norm_content
            merged_files[norm_path] = norm_content

        norm_tests: dict[str, str] = {}
        raw_tests = raw.get("test_files")
        if isinstance(raw_tests, Mapping):
            for path_key, content in raw_tests.items():
                if not isinstance(content, str):
                    raise ContributionPackagerError(f"Test file content for {path_key!r} must be a string")
                norm_path = normalize_repo_relative_posix_path(str(path_key))
                norm_content = _normalize_text(content)
                norm_tests[norm_path] = norm_content
                merged_files.setdefault(norm_path, norm_content)

        raw_meta = raw.get("metadata")
        entry_meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        entries.append(
            SmartScriptEntry(
                script_id=script_id,
                source=source,
                files=norm_files,
                test_files=norm_tests,
                metadata=entry_meta,
            )
        )

    for item in local_scripts:
        _add_entry(item, is_depot=False)
    for item in depot_packs:
        _add_entry(item, is_depot=True)

    if not entries:
        raise ContributionPackagerError("At least one local SmartScript or depot pack is required")

    # Deterministic ordering by script_id.
    entries.sort(key=lambda e: e.script_id)

    merged_meta: dict[str, Any] = dict(metadata) if metadata else {}
    merged_meta["source_repo_name"] = clean_source
    merged_meta["target_repo"] = clean_target
    merged_meta["entry_sources"] = {e.script_id: e.source for e in entries}

    sha256 = compute_pack_v21_sha256(
        schema_version=SCHEMA_VERSION_V21,
        pack_id=clean_pack_id,
        version=clean_version,
        files=merged_files,
        metadata=merged_meta,
    )

    return RecombinedManifest(
        schema_version=SCHEMA_VERSION_V21,
        pack_id=clean_pack_id,
        version=clean_version,
        source_repo_name=clean_source,
        target_repo=clean_target,
        entries=tuple(entries),
        files={k: merged_files[k] for k in sorted(merged_files)},
        metadata=merged_meta,
        sha256=sha256,
    )


def _has_real_behavioral_test(path: str, content: str) -> bool:
    """Return True if *content* contains at least one non-trivial test assertion/check."""
    stripped = content.strip()
    if not stripped:
        return False
    if path.endswith(".py"):
        try:
            tree = ast.parse(stripped)
        except SyntaxError:
            return False
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                body = node.body
                if len(body) == 1 and isinstance(body[0], ast.Pass):
                    continue
                if (
                    len(body) == 1
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and (body[0].value.value is ... or isinstance(body[0].value.value, str))
                ):
                    continue
                has_assert = any(isinstance(sub, ast.Assert) for sub in ast.walk(node))
                has_pytest_raises = any(
                    isinstance(sub, ast.Attribute) and sub.attr == "raises"
                    for sub in ast.walk(node)
                )
                if has_assert or has_pytest_raises:
                    return True
        return False
    # Non-Python test file: require non-comment, non-whitespace content.
    code_lines = [
        line.strip()
        for line in stripped.splitlines()
        if line.strip() and not line.strip().startswith(("#", "//"))
    ]
    return len(code_lines) >= 2


def run_anti_slop_quality_gate(
    manifest: RecombinedManifest,
    *,
    private_denylist: Sequence[str] = (),
) -> QualityReport:
    """Run Anti-Slop quality gate checks on *manifest*.

    Checks:
    1. ``smartscript.v2.1`` schema completeness.
    2. Real behavioral tests exist for each included SmartScript.
    3. No ``INVENTED_CAP`` markers or hollowing shortcuts.
    4. Bucket-A secret & machine-local host path scrubbing.
    5. Zero private-repo IP leakage against *private_denylist*.
    """
    findings: list[QualityFinding] = []
    if manifest.schema_version != SCHEMA_VERSION_V21:
        findings.append(
            QualityFinding(
                rule_id="QUAL-SCHEMA-VERSION",
                severity="BLOCK",
                context="manifest.schema_version",
                message=f"Expected schema_version {SCHEMA_VERSION_V21!r}, got {manifest.schema_version!r}",
            )
        )
    if not manifest.pack_id or not manifest.version or not _HEX64_RE.fullmatch(manifest.sha256):
        findings.append(
            QualityFinding(
                rule_id="QUAL-SCHEMA-INCOMPLETE",
                severity="BLOCK",
                context="manifest",
                message="Manifest requires pack_id, version, and valid 64-char sha256 digest",
            )
        )

    denylist_clean = [item.strip() for item in private_denylist if str(item).strip()]

    for entry in manifest.entries:
        if not entry.test_files:
            findings.append(
                QualityFinding(
                    rule_id="QUAL-MISSING-TESTS",
                    severity="BLOCK",
                    context=f"entry:{entry.script_id}",
                    message=f"SmartScript {entry.script_id!r} has no behavioral test files",
                )
            )
        elif not any(_has_real_behavioral_test(p, c) for p, c in entry.test_files.items()):
            findings.append(
                QualityFinding(
                    rule_id="QUAL-STUB-TESTS",
                    severity="BLOCK",
                    context=f"entry:{entry.script_id}",
                    message=f"SmartScript {entry.script_id!r} test files are empty, comment-only, or lack real assertions",
                )
            )

    for rel_path, content in sorted(manifest.files.items()):
        for sec in scan_sensitive_content(content, context=f"file:{rel_path}"):
            findings.append(
                QualityFinding(
                    rule_id=sec["rule_id"],
                    severity="BLOCK",
                    context=sec["context"],
                    message=sec["message"],
                )
            )
        for marker in _INVENTED_CAP_MARKERS:
            if marker in content:
                findings.append(
                    QualityFinding(
                        rule_id="QUAL-INVENTED-CAP",
                        severity="BLOCK",
                        context=f"file:{rel_path}",
                        message=f"Forbidden INVENTED_CAP marker detected: {marker}",
                    )
                )
        for rule_id, pattern, msg in _HOLLOWING_MARKERS:
            if pattern.search(content):
                findings.append(
                    QualityFinding(
                        rule_id=rule_id,
                        severity="BLOCK",
                        context=f"file:{rel_path}",
                        message=msg,
                    )
                )
        for denied in denylist_clean:
            if denied.lower() in content.lower() or denied.lower() in rel_path.lower():
                findings.append(
                    QualityFinding(
                        rule_id="QUAL-PRIVATE-IP-LEAK",
                        severity="BLOCK",
                        context=f"file:{rel_path}",
                        message=f"Private-repo identifier detected from denylist: {denied!r}",
                    )
                )

    ok = not any(f.severity == "BLOCK" for f in findings)
    return QualityReport(
        ok=ok,
        manifest_sha256=manifest.sha256,
        findings=tuple(findings),
        checked_scripts=len(manifest.entries),
        checked_files=len(manifest.files),
    )


def _build_diff_preview(manifest: RecombinedManifest) -> str:
    chunks: list[str] = []
    for rel_path in sorted(manifest.files):
        new_lines = manifest.files[rel_path].splitlines(keepends=True)
        diff = difflib.unified_diff(
            [],
            new_lines,
            fromfile="/dev/null",
            tofile=f"b/{rel_path}",
        )
        chunks.append("".join(diff))
    return "\n".join(chunks)


def emit_local_pr_bundle(
    manifest: RecombinedManifest,
    output_dir: Path | str,
    *,
    consent_receipt: Mapping[str, Any] | None,
    private_denylist: Sequence[str] = (),
) -> BundleReceipt:
    """Validate quality & verbatim consent, then emit a signed local PR bundle.

    Writes:
    - ``manifest.json``
    - ``diff_preview.patch``
    - ``quality_report.json``
    - ``BUNDLE_SHA256SUMS.txt``
    - ``bundle_receipt.json``

    Never pushes, opens PRs, or merges automatically.
    """
    report = run_anti_slop_quality_gate(manifest, private_denylist=private_denylist)
    if not report.ok:
        raise QualityGateError(
            f"Anti-Slop quality gate blocked bundle emission ({len(report.findings)} finding(s)).",
            report,
        )

    require_verbatim_smartscript_share_consent(
        consent_receipt,
        source_repo_name=manifest.source_repo_name,
        target_repo=manifest.target_repo,
        pack_sha256=manifest.sha256,
    )

    bundle_dir = Path(output_dir).expanduser().resolve()
    bundle_dir.mkdir(parents=True, exist_ok=True)

    manifest_text = json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
    diff_text = _build_diff_preview(manifest)
    quality_text = json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"

    core_files: dict[str, str] = {
        "manifest.json": manifest_text,
        "diff_preview.patch": diff_text,
        "quality_report.json": quality_text,
    }
    for name, text in core_files.items():
        _atomic_write_text(bundle_dir / name, text)

    checksum_lines: list[str] = []
    for name in sorted(core_files):
        digest = compute_sha256(_normalize_text(core_files[name]))
        checksum_lines.append(f"{digest}  {name}")
    checksums_text = "\n".join(checksum_lines) + "\n"
    _atomic_write_text(bundle_dir / "BUNDLE_SHA256SUMS.txt", checksums_text)

    bundle_digest = hashlib.sha256(
        canonical_manifest_bytes(
            {
                "manifest_sha256": manifest.sha256,
                "files": {name: compute_sha256(_normalize_text(core_files[name])) for name in sorted(core_files)},
            }
        )
    ).hexdigest()

    all_files = tuple(sorted([*core_files.keys(), "BUNDLE_SHA256SUMS.txt", "bundle_receipt.json"]))
    receipt = BundleReceipt(
        bundle_dir=str(bundle_dir),
        manifest_sha256=manifest.sha256,
        bundle_sha256=bundle_digest,
        source_repo_name=manifest.source_repo_name,
        target_repo=manifest.target_repo,
        files=all_files,
        created_at=_now_iso(),
        network_action_performed=False,
    )
    _atomic_write_text(
        bundle_dir / "bundle_receipt.json",
        json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n",
    )
    return receipt
