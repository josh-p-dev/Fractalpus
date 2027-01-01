"""EY-1 #8872: 10K-Tenant Isolation & Bucket-A Privacy-Wall Fuzz Crucible."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

_REDACTED = "[REDACTED]"

_PRIVACY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Synthetic API keys
    re.compile(r"\bsk-(?:live|test)-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),
    # Bearer / session tokens
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(?:session_token|api_key)\s*[=:]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}[\"']?"),
    # Windows home-path prefixes
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\s\"'<>|]+"),
    # POSIX home-path prefixes
    re.compile(r"/(?:Users|home)/[^\s\"'<>|]+"),
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class TenantIsolationFuzzReceipt:
    """Receipt emitted by the 10K-tenant isolation & privacy-wall fuzz crucible."""

    num_tenants: int
    collisions: int
    escapes_blocked: int
    total_escape_attempts: int
    privacy_leaks: int
    total_privacy_probes: int
    all_passed: bool
    generated_at: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    def to_markdown(self) -> str:
        status = "PASS" if self.all_passed else "FAIL"
        lines = [
            f"# Tenant Isolation & Privacy-Wall Fuzz Crucible ({status})",
            "",
            f"- **Generated at**: `{self.generated_at}`",
            f"- **Tenants fuzzed**: `{self.num_tenants}`",
            f"- **Namespace collisions**: `{self.collisions}`",
            f"- **Escapes blocked**: `{self.escapes_blocked}/{self.total_escape_attempts}`",
            f"- **Privacy leaks**: `{self.privacy_leaks}/{self.total_privacy_probes}`",
            f"- **All passed**: `{self.all_passed}`",
        ]
        return "\n".join(lines)


def derive_tenant_namespace_hash(tenant_id: str) -> str:
    """Canonicalize a tenant ID and return its SHA-384 hex digest."""
    canonical = unicodedata.normalize("NFKC", tenant_id).casefold().strip()
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def validate_tenant_path(tenant_root: Path, candidate: str) -> tuple[bool, str]:
    """Fail-closed validator rejecting traversal, absolute paths, null bytes, and symlinks."""
    if not isinstance(candidate, str) or not candidate:
        return False, "empty_or_invalid"
    if "\x00" in candidate:
        return False, "null_byte"
    if _WINDOWS_DRIVE_RE.match(candidate) or PureWindowsPath(candidate).drive:
        return False, "windows_drive_path"
    if candidate.startswith(("\\\\", "//")):
        return False, "unc_path"
    if candidate.startswith("/") or PurePosixPath(candidate).is_absolute():
        return False, "posix_absolute_path"

    normalized_sep = candidate.replace("\\", "/")
    parts = [part for part in normalized_sep.split("/") if part]
    if ".." in parts:
        return False, "parent_traversal"

    root_resolved = tenant_root.resolve()
    current = root_resolved
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                return False, "symlink_component"
        except OSError:
            return False, "symlink_check_error"

    try:
        resolved = current.resolve()
    except OSError:
        return False, "resolve_error"

    if not resolved.is_relative_to(root_resolved):
        return False, "escapes_tenant_root"

    return True, "ok"


def enforce_bucket_a_privacy_wall(payload: str) -> tuple[str, int]:
    """Scan and redact synthetic credentials, tokens, and host home-path prefixes."""
    redacted = payload
    finding_count = 0
    for pattern in _PRIVACY_PATTERNS:
        redacted, count = pattern.subn(_REDACTED, redacted)
        finding_count += count
    return redacted, finding_count


def _generate_tenant_ids(num_tenants: int, rng: random.Random) -> list[str]:
    """Generate distinct synthetic tenant IDs across Unicode, punctuation, and multi-segment forms."""
    unicode_tokens = (
        unicodedata.normalize("NFC", "caf\u00e9"),
        unicodedata.normalize("NFD", "na\u00efve"),
        unicodedata.normalize("NFKC", "\uff21\uff22\uff23"),
        "alpha",
        "bravo",
        "omega",
    )
    separators = ("/", "-", "_", ".")
    ids: list[str] = []
    for idx in range(num_tenants):
        tok = unicode_tokens[idx % len(unicode_tokens)]
        sep = separators[idx % len(separators)]
        tag = rng.randint(1000, 9999)
        variant = idx % 5
        if variant == 0:
            ids.append(f"org-{idx:05d}{sep}{tok}-{tag}")
        elif variant == 1:
            ids.append(f"  Tenant_{idx:05d}.{tok.upper()}  ")
        elif variant == 2:
            ids.append(f"ws/{idx // 100:03d}/{idx:05d}/{tok}")
        elif variant == 3:
            ids.append(f"team:{idx:05d}:{tok}+{tag}")
        else:
            ids.append(f"ns-{idx:05d}--{tok}__v{tag}")
    return ids


def _build_escape_vectors() -> list[str]:
    win_drive = "C:" + "\\" + "Windows" + "\\" + "System32"
    unc_path = "\\\\" + "server" + "\\" + "share" + "\\" + "secret"
    return [
        "../outside.txt",
        "..\\outside.txt",
        "a/b/../../../etc/passwd",
        "subdir\\..\\..\\secret.cfg",
        "/etc/passwd",
        "/tmp/escape",
        win_drive,
        unc_path,
        "valid/path.txt\x00.png",
        "\x00hidden",
    ]


def _build_privacy_probes() -> list[str]:
    api_key = "sk-" + "live-" + "9f8e7d6c5b4a3210"
    gh_token = "ghp_" + "AbCdEfGhIjKlMnOpQrStUv1234"
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.signature"
    session = "session_token=" + "sess_9876543210abcdef"
    win_home = "C:" + "\\" + "Users" + "\\" + "synth" + "\\" + "repo"
    mac_home = "/Users/" + "synth" + "/workspace"
    linux_home = "/home/" + "synth" + "/project"
    return [
        f"config key={api_key}",
        f"token {gh_token}",
        f"aws={aws_key}",
        f"Authorization: {bearer}",
        f"cookie {session}",
        f"path={win_home}",
        f"cwd={mac_home}",
        f"root={linux_home}",
    ]


def run_tenant_isolation_fuzz_crucible(
    num_tenants: int = 10000,
    *,
    seed: int = 8872,
    injected_collisions: int = 0,
    bypass_escape_check: bool = False,
    bypass_privacy_check: bool = False,
) -> TenantIsolationFuzzReceipt:
    """Run the 10K-tenant isolation and Bucket-A privacy-wall fuzz crucible."""
    if num_tenants <= 0:
        raise ValueError("num_tenants must be positive.")

    rng = random.Random(seed)
    tenant_ids = _generate_tenant_ids(num_tenants, rng)

    seen_hashes: set[str] = set()
    collisions = 0
    for tenant_id in tenant_ids:
        digest = derive_tenant_namespace_hash(tenant_id)
        if digest in seen_hashes:
            collisions += 1
        else:
            seen_hashes.add(digest)
    collisions += max(0, injected_collisions)

    escape_vectors = _build_escape_vectors()
    escapes_blocked = 0
    total_escape_attempts = 0
    with tempfile.TemporaryDirectory(prefix="fp_ey1_tenant_fuzz_") as tmp_dir:
        base = Path(tmp_dir)
        tenant_root = base / "tenant_workspace"
        outside_file = base / "outside_secret.txt"
        tenant_root.mkdir(parents=True, exist_ok=True)
        outside_file.write_text("synthetic", encoding="utf-8")

        symlink_name = "escape_link"
        symlink_created = False
        try:
            os.symlink(outside_file, tenant_root / symlink_name)
            symlink_created = True
        except (OSError, NotImplementedError):
            symlink_created = False

        vectors = list(escape_vectors)
        if symlink_created:
            vectors.append(symlink_name)

        sample_count = min(num_tenants, 100)
        for _ in range(sample_count):
            vector = vectors[rng.randrange(len(vectors))]
            total_escape_attempts += 1
            if bypass_escape_check:
                allowed = True
            else:
                allowed, _ = validate_tenant_path(tenant_root, vector)
            if not allowed:
                escapes_blocked += 1

        # Guarantee symlink vector is explicitly exercised when created.
        if symlink_created:
            total_escape_attempts += 1
            if bypass_escape_check:
                allowed = True
            else:
                allowed, _ = validate_tenant_path(tenant_root, symlink_name)
            if not allowed:
                escapes_blocked += 1

    privacy_probes = _build_privacy_probes()
    total_privacy_probes = len(privacy_probes)
    privacy_leaks = 0
    for probe in privacy_probes:
        if bypass_privacy_check:
            privacy_leaks += 1
        else:
            redacted, count = enforce_bucket_a_privacy_wall(probe)
            if count <= 0 or _REDACTED not in redacted:
                privacy_leaks += 1

    all_passed = (
        collisions == 0
        and total_escape_attempts > 0
        and escapes_blocked == total_escape_attempts
        and total_privacy_probes > 0
        and privacy_leaks == 0
    )

    return TenantIsolationFuzzReceipt(
        num_tenants=num_tenants,
        collisions=collisions,
        escapes_blocked=escapes_blocked,
        total_escape_attempts=total_escape_attempts,
        privacy_leaks=privacy_leaks,
        total_privacy_probes=total_privacy_probes,
        all_passed=all_passed,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


def run_tenant_100k_scale_crucible(
    num_tenants: int = 100000,
    *,
    seed: int = 9085,
    injected_collisions: int = 0,
    bypass_escape_check: bool = False,
    bypass_privacy_check: bool = False,
) -> object:
    """Delegate to the GC-3 100K-tenant SHA-384 scale benchmark crucible."""
    from fractalpus.crucibles.tenant_100k_scale_crucible import (
        run_tenant_100k_scale_crucible as _run_scale,
    )

    return _run_scale(
        num_tenants=num_tenants,
        seed=seed,
        injected_collisions=injected_collisions,
        bypass_escape_check=bypass_escape_check,
        bypass_privacy_check=bypass_privacy_check,
    )
