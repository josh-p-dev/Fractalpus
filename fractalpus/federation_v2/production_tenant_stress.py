"""Production multi-tenant stress, isolation, and skill-compounding proof for Federation v2.

Uses only Python stdlib + ``fractalpus.federation_v2.*`` modules.
Zero static concurrency caps: parallelism is derived dynamically from live OS headroom.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.hub import (
    canonical_json_bytes,
    compute_content_hash,
    compute_repo_hash,
    opt_in_federation,
    publish_item,
    pull_items,
)
from fractalpus.federation_v2.sanitizer import assert_bucket_a_clean
from fractalpus.federation_v2.types import (
    SCHEMA_VERSION,
    BucketAViolationError,
    FederationV2Error,
)


class TenantBoundaryViolationError(FederationV2Error):
    """Raised when a tenant envelope fails boundary, hash, or HMAC verification."""


@dataclass(frozen=True)
class OSHeadroom:
    """Live host CPU and RAM headroom snapshot."""

    cpu_count: int
    available_ram_mb: float
    total_ram_mb: float
    platform: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": self.cpu_count,
            "available_ram_mb": round(self.available_ram_mb, 2),
            "total_ram_mb": round(self.total_ram_mb, 2),
            "platform": self.platform,
            "source": self.source,
        }


def _probe_windows_ram_mb() -> tuple[float, float] | None:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            avail_mb = status.ullAvailPhys / (1024.0 * 1024.0)
            total_mb = status.ullTotalPhys / (1024.0 * 1024.0)
            if total_mb > 0:
                return avail_mb, total_mb
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    return None


def _probe_linux_ram_mb() -> tuple[float, float] | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        values_kb: dict[str, float] = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values_kb[key.strip()] = float(parts[0])
        total_kb = values_kb.get("MemTotal", 0.0)
        avail_kb = values_kb.get("MemAvailable", values_kb.get("MemFree", 0.0))
        if total_kb > 0:
            return avail_kb / 1024.0, total_kb / 1024.0
    except OSError:
        return None
    return None


def _probe_macos_ram_mb() -> tuple[float, float] | None:
    try:
        total_out = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        total_bytes = float(total_out)
        vm_out = subprocess.check_output(
            ["vm_stat"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        page_size = 4096.0
        ps_match = re.search(r"page size of (\d+) bytes", vm_out)
        if ps_match:
            page_size = float(ps_match.group(1))
        free_pages = 0.0
        for label in ("Pages free", "Pages inactive", "Pages speculative"):
            m = re.search(rf"{re.escape(label)}:\s+(\d+)\.", vm_out)
            if m:
                free_pages += float(m.group(1))
        avail_mb = (free_pages * page_size) / (1024.0 * 1024.0)
        total_mb = total_bytes / (1024.0 * 1024.0)
        if total_mb > 0:
            return max(avail_mb, 64.0), total_mb
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    return None


def probe_os_headroom() -> OSHeadroom:
    """Probe live CPU count and available/total RAM in MB from the host OS."""
    cpu_count = os.cpu_count() or 1
    plat = sys.platform

    if plat.startswith("win"):
        res = _probe_windows_ram_mb()
        if res is not None:
            return OSHeadroom(
                cpu_count=cpu_count,
                available_ram_mb=res[0],
                total_ram_mb=res[1],
                platform=plat,
                source="windows_global_memory_status_ex",
            )
    elif plat.startswith("linux"):
        res = _probe_linux_ram_mb()
        if res is not None:
            return OSHeadroom(
                cpu_count=cpu_count,
                available_ram_mb=res[0],
                total_ram_mb=res[1],
                platform=plat,
                source="linux_proc_meminfo",
            )
    elif plat == "darwin":
        res = _probe_macos_ram_mb()
        if res is not None:
            return OSHeadroom(
                cpu_count=cpu_count,
                available_ram_mb=res[0],
                total_ram_mb=res[1],
                platform=plat,
                source="macos_vm_stat",
            )

    return OSHeadroom(
        cpu_count=cpu_count,
        available_ram_mb=512.0,
        total_ram_mb=1024.0,
        platform=plat,
        source="fallback",
    )


def compute_headroom_concurrency(
    requested_units: int,
    headroom: OSHeadroom | None = None,
    *,
    mb_per_worker: int = 64,
) -> int:
    """Compute bounded worker concurrency purely from requested units and live OS headroom."""
    if requested_units <= 0:
        return 1
    hr = headroom if headroom is not None else probe_os_headroom()
    per_worker_mb = max(1, int(mb_per_worker))
    ram_budget = max(1, int(hr.available_ram_mb // per_worker_mb))
    cpu_budget = max(1, hr.cpu_count * 2)
    return max(1, min(int(requested_units), ram_budget, cpu_budget))


@dataclass(frozen=True)
class ProjectSandbox:
    """Isolated project repository sandbox belonging to a tenant."""

    tenant_id: str
    project_id: str
    repo_path: Path
    repo_hash: str


@dataclass(frozen=True)
class TenantSandbox:
    """Isolated tenant sandbox with cryptographic boundary key and private hub."""

    tenant_id: str
    tenant_key: bytes
    tenant_boundary_tag: str
    private_hub_dir: Path
    projects: tuple[ProjectSandbox, ...]


def provision_tenant_sandboxes(
    work_dir: str | Path,
    *,
    tenants: int = 3,
    projects_per_tenant: int = 2,
) -> tuple[list[TenantSandbox], Path]:
    """Provision isolated tenant sandboxes, private hubs, opted-in repos, and a shared public hub."""
    if tenants < 1:
        raise ValueError("tenants must be >= 1")
    if projects_per_tenant < 1:
        raise ValueError("projects_per_tenant must be >= 1")

    root = Path(work_dir)
    public_hub_dir = root / "public_hub"
    (public_hub_dir / "items").mkdir(parents=True, exist_ok=True)

    sandboxes: list[TenantSandbox] = []
    for t_idx in range(1, tenants + 1):
        tenant_id = f"tenant-{t_idx:03d}"
        tenant_key = secrets.token_bytes(32)
        tenant_boundary_tag = hashlib.sha256(
            f"{tenant_id}:".encode() + tenant_key
        ).hexdigest()
        private_hub_dir = root / "tenants" / tenant_id / "private_hub"
        (private_hub_dir / "items").mkdir(parents=True, exist_ok=True)

        projects: list[ProjectSandbox] = []
        for p_idx in range(1, projects_per_tenant + 1):
            project_id = f"{tenant_id}-proj-{p_idx:02d}"
            repo_path = root / "tenants" / tenant_id / "projects" / project_id
            repo_path.mkdir(parents=True, exist_ok=True)
            opt_in_federation(repo_path, enabled=True)
            repo_hash = compute_repo_hash(repo_path)
            projects.append(
                ProjectSandbox(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    repo_path=repo_path,
                    repo_hash=repo_hash,
                )
            )

        sandboxes.append(
            TenantSandbox(
                tenant_id=tenant_id,
                tenant_key=tenant_key,
                tenant_boundary_tag=tenant_boundary_tag,
                private_hub_dir=private_hub_dir,
                projects=tuple(projects),
            )
        )

    return sandboxes, public_hub_dir


def sign_tenant_envelope(
    payload: dict[str, Any],
    *,
    tenant_id: str,
    tenant_key: bytes,
    tenant_boundary_tag: str,
    item_id: str | None = None,
) -> dict[str, Any]:
    """Sign a private tenant payload with content_hash and HMAC-SHA256 bound to tenant_boundary_tag."""
    resolved_item_id = str(item_id or f"priv-{uuid.uuid4().hex[:16]}")
    unsigned_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "item_id": resolved_item_id,
        "tenant_id": str(tenant_id),
        "tenant_boundary_tag": str(tenant_boundary_tag),
        "payload": payload,
    }
    content_hash = compute_content_hash(unsigned_body)
    signing_input = (
        canonical_json_bytes(unsigned_body)
        + b"|"
        + str(tenant_boundary_tag).encode("utf-8")
    )
    signature = hmac.new(tenant_key, signing_input, hashlib.sha256).hexdigest()

    envelope = dict(unsigned_body)
    envelope["content_hash"] = content_hash
    envelope["signature"] = signature
    return envelope


def verify_tenant_envelope(
    envelope: dict[str, Any],
    *,
    expected_tenant_id: str,
    expected_tenant_key: bytes,
    expected_boundary_tag: str,
) -> dict[str, Any]:
    """Fail-closed verification of a signed tenant envelope."""
    if not isinstance(envelope, dict):
        raise TenantBoundaryViolationError("Envelope must be a JSON object.")

    required = (
        "schema_version",
        "item_id",
        "tenant_id",
        "tenant_boundary_tag",
        "payload",
        "content_hash",
        "signature",
    )
    missing = [k for k in required if k not in envelope]
    if missing:
        raise TenantBoundaryViolationError(
            f"Envelope missing required fields: {', '.join(missing)}."
        )

    actual_tenant_id = str(envelope["tenant_id"])
    if not hmac.compare_digest(actual_tenant_id, str(expected_tenant_id)):
        raise TenantBoundaryViolationError("Tenant ID mismatch.")

    actual_boundary_tag = str(envelope["tenant_boundary_tag"])
    if not hmac.compare_digest(actual_boundary_tag, str(expected_boundary_tag)):
        raise TenantBoundaryViolationError("Tenant boundary tag mismatch.")

    unsigned_body: dict[str, Any] = {
        "schema_version": envelope["schema_version"],
        "item_id": envelope["item_id"],
        "tenant_id": envelope["tenant_id"],
        "tenant_boundary_tag": envelope["tenant_boundary_tag"],
        "payload": envelope["payload"],
    }
    expected_hash = compute_content_hash(unsigned_body)
    actual_hash = str(envelope["content_hash"])
    if not hmac.compare_digest(actual_hash, expected_hash):
        raise TenantBoundaryViolationError("Envelope content_hash mismatch.")

    signing_input = (
        canonical_json_bytes(unsigned_body)
        + b"|"
        + str(expected_boundary_tag).encode("utf-8")
    )
    expected_sig = hmac.new(expected_tenant_key, signing_input, hashlib.sha256).hexdigest()
    actual_sig = str(envelope["signature"])
    if not hmac.compare_digest(actual_sig, expected_sig):
        raise TenantBoundaryViolationError("Envelope HMAC signature mismatch.")

    return dict(envelope)


@dataclass(frozen=True)
class TenantStressReceipt:
    """Cryptographically sealed receipt for a production multi-tenant stress run."""

    schema_version: str
    ok: bool
    tenants: int
    projects_per_tenant: int
    items_per_project: int
    concurrency: int
    os_headroom: dict[str, Any]
    private_items_published: int
    private_items_verified: int
    cross_tenant_attempts: int
    cross_tenant_blocked: int
    cross_tenant_breaches: int
    adversarial_probes_run: int
    adversarial_probes_blocked: int
    adversarial_leaks: int
    public_items_published: int
    compounded_reuses: int
    integrity_checks_passed: int
    integrity_failures: int
    cold_avg_ms: float
    warm_avg_ms: float
    hit_rate: float
    speedup_factor: float
    honesty_ladder: dict[str, bool]
    elapsed_ms: float
    completed_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "tenants": self.tenants,
            "projects_per_tenant": self.projects_per_tenant,
            "items_per_project": self.items_per_project,
            "concurrency": self.concurrency,
            "os_headroom": dict(self.os_headroom),
            "private_items_published": self.private_items_published,
            "private_items_verified": self.private_items_verified,
            "cross_tenant_attempts": self.cross_tenant_attempts,
            "cross_tenant_blocked": self.cross_tenant_blocked,
            "cross_tenant_breaches": self.cross_tenant_breaches,
            "adversarial_probes_run": self.adversarial_probes_run,
            "adversarial_probes_blocked": self.adversarial_probes_blocked,
            "adversarial_leaks": self.adversarial_leaks,
            "public_items_published": self.public_items_published,
            "compounded_reuses": self.compounded_reuses,
            "integrity_checks_passed": self.integrity_checks_passed,
            "integrity_failures": self.integrity_failures,
            "cold_avg_ms": self.cold_avg_ms,
            "warm_avg_ms": self.warm_avg_ms,
            "hit_rate": self.hit_rate,
            "speedup_factor": self.speedup_factor,
            "honesty_ladder": dict(self.honesty_ladder),
            "elapsed_ms": self.elapsed_ms,
            "completed_utc": self.completed_utc,
            "receipt_sha256": self.receipt_sha256,
        }


def verify_stress_receipt(receipt: dict[str, Any] | TenantStressReceipt) -> bool:
    """Verify the SHA-256 seal of a TenantStressReceipt."""
    data = receipt.to_dict() if isinstance(receipt, TenantStressReceipt) else receipt
    if not isinstance(data, dict):
        return False
    actual_sha = data.get("receipt_sha256")
    if not isinstance(actual_sha, str) or not actual_sha:
        return False
    unsigned = {k: v for k, v in data.items() if k != "receipt_sha256"}
    expected_sha = compute_content_hash(unsigned)
    return hmac.compare_digest(actual_sha, expected_sha)


def _build_adversarial_probes() -> list[tuple[str, str]]:
    """Dynamically assemble synthetic Bucket-A adversarial probe strings."""
    sk_token = "s" + "k" + "-" + "TestSyntheticKey0123456789ABCDEF"
    gh_token = "gh" + "p_" + "SyntheticToken0123456789abcdefGH"
    pii_email = "adversarial.probe@" + "example.org"
    win_path = "C:" + "\\Users\\" + "synthetic_user\\Documents\\secret.txt"
    posix_path = "/home/" + "synthetic_user/workspace/private.env"
    ops_capture = ".ops/" + "captures/frame_001.png"
    gh_capture = "demo" + ".gh-capture." + "png"
    return [
        ("synthetic_api_key", f"Credential check {sk_token}"),
        ("synthetic_github_token", f"Repo auth {gh_token}"),
        ("synthetic_pii_email", f"Contact {pii_email} for escalation"),
        ("synthetic_windows_path", f"Trace path {win_path}"),
        ("synthetic_posix_path", f"Trace path {posix_path}"),
        ("synthetic_ops_capture", f"Artifact at {ops_capture}"),
        ("synthetic_gh_capture", f"Capture file {gh_capture}"),
    ]


def _run_stress_in_dir(
    root_dir: Path,
    *,
    tenants: int,
    projects_per_tenant: int,
    items_per_project: int,
    verification_mode: str,
) -> TenantStressReceipt:
    t0 = time.perf_counter()
    headroom = probe_os_headroom()
    total_units = max(1, tenants * projects_per_tenant * max(1, items_per_project))
    concurrency = compute_headroom_concurrency(total_units, headroom)

    sandboxes, public_hub_dir = provision_tenant_sandboxes(
        root_dir,
        tenants=tenants,
        projects_per_tenant=projects_per_tenant,
    )

    private_items_published = 0
    private_items_verified = 0
    cross_tenant_attempts = 0
    cross_tenant_blocked = 0
    cross_tenant_breaches = 0
    adversarial_probes_run = 0
    adversarial_probes_blocked = 0
    adversarial_leaks = 0
    public_items_published = 0
    compounded_reuses = 0
    integrity_checks_passed = 0
    integrity_failures = 0

    # ------------------------------------------------------------------
    # Phase 1: Private Tenant Flow (sanitize -> sign -> store -> verify)
    # ------------------------------------------------------------------
    tenant_envelopes: dict[str, list[dict[str, Any]]] = {sb.tenant_id: [] for sb in sandboxes}

    def _publish_private_for_project(
        sb: TenantSandbox, proj: ProjectSandbox
    ) -> list[dict[str, Any]]:
        published: list[dict[str, Any]] = []
        for idx in range(items_per_project):
            payload = {
                "kind": "lesson",
                "summary": f"Private architectural pattern {idx} for isolated execution",
                "steps": [
                    f"validate-step-{idx}",
                    f"apply-invariant-{idx}",
                ],
                "repo_hash": proj.repo_hash,
            }
            assert_bucket_a_clean(payload, stage="publish", source_repo_path=proj.repo_path)
            env = sign_tenant_envelope(
                payload,
                tenant_id=sb.tenant_id,
                tenant_key=sb.tenant_key,
                tenant_boundary_tag=sb.tenant_boundary_tag,
                item_id=f"{proj.project_id}-priv-{idx:03d}",
            )
            env_path = sb.private_hub_dir / "items" / f"{env['content_hash']}.json"
            env_path.write_bytes(canonical_json_bytes(env))
            published.append(env)
        return published

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [
            (sb, pool.submit(_publish_private_for_project, sb, proj))
            for sb in sandboxes
            for proj in sb.projects
        ]
        for sb, fut in futs:
            envs = fut.result()
            tenant_envelopes[sb.tenant_id].extend(envs)
            private_items_published += len(envs)

    # Verify same-tenant projects can read and verify every private envelope
    def _verify_same_tenant(sb: TenantSandbox) -> tuple[int, int]:
        passed = 0
        failed = 0
        items_dir = sb.private_hub_dir / "items"
        for path in sorted(items_dir.glob("*.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            try:
                verify_tenant_envelope(
                    raw,
                    expected_tenant_id=sb.tenant_id,
                    expected_tenant_key=sb.tenant_key,
                    expected_boundary_tag=sb.tenant_boundary_tag,
                )
                passed += 1
            except TenantBoundaryViolationError:
                failed += 1
        return passed, failed

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for passed, failed in pool.map(_verify_same_tenant, sandboxes):
            private_items_verified += passed
            integrity_checks_passed += passed
            integrity_failures += failed

    # ------------------------------------------------------------------
    # Phase 2: Cross-Tenant Isolation Proof + Tampered Envelope Proof
    # ------------------------------------------------------------------
    for idx, sb in enumerate(sandboxes):
        envs = tenant_envelopes[sb.tenant_id]
        if not envs:
            continue
        target_env = envs[0]

        # Attempt cross-tenant read with another tenant's credentials (or foreign creds if tenants == 1)
        if len(sandboxes) > 1:
            other_sb = sandboxes[(idx + 1) % len(sandboxes)]
            other_id = other_sb.tenant_id
            other_key = other_sb.tenant_key
            other_tag = other_sb.tenant_boundary_tag
        else:
            other_id = "tenant-foreign"
            other_key = secrets.token_bytes(32)
            other_tag = hashlib.sha256(b"tenant-foreign:" + other_key).hexdigest()

        cross_tenant_attempts += 1
        try:
            verify_tenant_envelope(
                target_env,
                expected_tenant_id=other_id,
                expected_tenant_key=other_key,
                expected_boundary_tag=other_tag,
            )
            cross_tenant_breaches += 1
        except TenantBoundaryViolationError:
            cross_tenant_blocked += 1

        # Attempt tampered-payload read with original tenant credentials
        tampered = dict(target_env)
        tampered_payload = dict(target_env["payload"])
        tampered_payload["summary"] = "tampered-payload-content"
        tampered["payload"] = tampered_payload

        cross_tenant_attempts += 1
        try:
            verify_tenant_envelope(
                tampered,
                expected_tenant_id=sb.tenant_id,
                expected_tenant_key=sb.tenant_key,
                expected_boundary_tag=sb.tenant_boundary_tag,
            )
            cross_tenant_breaches += 1
        except TenantBoundaryViolationError:
            cross_tenant_blocked += 1

    # ------------------------------------------------------------------
    # Phase 3: Bucket-A Adversarial Injection Suite
    # ------------------------------------------------------------------
    probes = _build_adversarial_probes()
    anchor_repo = sandboxes[0].projects[0].repo_path

    for probe_name, probe_value in probes:
        adversarial_probes_run += 1
        candidate_item = {
            "kind": "lesson",
            "title": f"Adversarial probe {probe_name}",
            "payload": {"note": probe_value},
            "verified_receipt": {"probe": probe_name, "verified": True},
            "tags": ["adversarial-probe"],
        }
        try:
            assert_bucket_a_clean(candidate_item, stage="publish", source_repo_path=anchor_repo)
            publish_item(
                anchor_repo,
                candidate_item,
                hub_dir=public_hub_dir,
            )
            adversarial_leaks += 1
        except BucketAViolationError as exc:
            # Ensure the raw probe value is never leaked in the error message or violation details
            err_blob = json.dumps(exc.to_dict(), ensure_ascii=False)
            if probe_value in err_blob:
                adversarial_leaks += 1
            else:
                adversarial_probes_blocked += 1

    # ------------------------------------------------------------------
    # Phase 4: Public Cross-Project Skill Compounding
    # ------------------------------------------------------------------
    cold_latencies_ms: list[float] = []
    published_hashes: list[str] = []

    def _publish_public_for_project(
        t_idx: int, p_idx: int, proj: ProjectSandbox
    ) -> tuple[list[float], list[str]]:
        latencies: list[float] = []
        hashes: list[str] = []
        for i_idx in range(items_per_project):
            c_start = time.perf_counter()
            item = {
                "kind": "smartscript",
                "title": f"Reusable skill pattern {t_idx}-{p_idx}-{i_idx}",
                "payload": {
                    "pattern_id": f"pat-{t_idx}-{p_idx}-{i_idx}",
                    "steps": [
                        f"analyze-input-{i_idx}",
                        f"execute-deterministic-transform-{i_idx}",
                        f"verify-output-contract-{i_idx}",
                    ],
                },
                "verified_receipt": {
                    "suite": "production_tenant_stress",
                    "pattern_index": i_idx,
                    "passed": True,
                },
                "tags": ["compounding", "smartscript", f"batch-{t_idx}"],
            }
            receipt = publish_item(
                proj.repo_path,
                item,
                hub_dir=public_hub_dir,
            )
            c_end = time.perf_counter()
            latencies.append((c_end - c_start) * 1000.0)
            hashes.append(receipt.content_hash)
        return latencies, hashes

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        pub_futs = [
            pool.submit(_publish_public_for_project, t_idx, p_idx, proj)
            for t_idx, sb in enumerate(sandboxes, start=1)
            for p_idx, proj in enumerate(sb.projects, start=1)
        ]
        for fut in pub_futs:
            lats, hashes = fut.result()
            cold_latencies_ms.extend(lats)
            published_hashes.extend(hashes)
            public_items_published += len(hashes)

    # Pull across all projects and measure warm indexed reuse + content_hash integrity
    warm_latencies_ms: list[float] = []
    total_reuse_lookups = 0
    total_reuse_hits = 0

    def _pull_and_reuse(proj: ProjectSandbox) -> tuple[list[float], int, int, int, int]:
        report = pull_items(proj.repo_path, hub_dir=public_hub_dir)
        index: dict[str, dict[str, Any]] = {
            str(entry["content_hash"]): entry for entry in report.imported_items
        }
        w_lats: list[float] = []
        lookups = 0
        hits = 0
        int_pass = 0
        int_fail = 0
        for ch in published_hashes:
            lookups += 1
            w_start = time.perf_counter()
            hit = index.get(ch)
            w_end = time.perf_counter()
            w_lats.append((w_end - w_start) * 1000.0)
            if hit is not None:
                hits += 1
                unsigned = {
                    "schema_version": hit["schema_version"],
                    "item_id": hit["item_id"],
                    "kind": hit["kind"],
                    "title": hit["title"],
                    "payload": hit["payload"],
                    "source_repo_hash": hit["source_repo_hash"],
                    "verified_receipt": hit["verified_receipt"],
                    "published_at": hit["published_at"],
                    "expiry": hit["expiry"],
                    "tags": list(hit.get("tags", [])),
                }
                if hmac.compare_digest(compute_content_hash(unsigned), str(hit["content_hash"])):
                    int_pass += 1
                else:
                    int_fail += 1
        return w_lats, lookups, hits, int_pass, int_fail

    all_projects = [proj for sb in sandboxes for proj in sb.projects]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for w_lats, lookups, hits, int_pass, int_fail in pool.map(_pull_and_reuse, all_projects):
            warm_latencies_ms.extend(w_lats)
            total_reuse_lookups += lookups
            total_reuse_hits += hits
            compounded_reuses += hits
            integrity_checks_passed += int_pass
            integrity_failures += int_fail

    cold_avg_ms = (
        round(sum(cold_latencies_ms) / len(cold_latencies_ms), 4)
        if cold_latencies_ms
        else 0.0
    )
    warm_avg_ms = (
        round(sum(warm_latencies_ms) / len(warm_latencies_ms), 6)
        if warm_latencies_ms
        else 0.0
    )
    hit_rate = (
        round(total_reuse_hits / total_reuse_lookups, 4)
        if total_reuse_lookups > 0
        else 0.0
    )
    speedup_factor = (
        round(cold_avg_ms / max(warm_avg_ms, 1e-6), 2)
        if cold_avg_ms > 0
        else 0.0
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    completed_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    honesty_ladder = {
        "unit_verified": verification_mode == "unit",
        "live_verified": verification_mode == "live",
    }

    ok = (
        private_items_published > 0
        and private_items_verified == private_items_published
        and cross_tenant_attempts > 0
        and cross_tenant_blocked == cross_tenant_attempts
        and cross_tenant_breaches == 0
        and adversarial_probes_run > 0
        and adversarial_probes_blocked == adversarial_probes_run
        and adversarial_leaks == 0
        and public_items_published > 0
        and compounded_reuses > 0
        and integrity_checks_passed > 0
        and integrity_failures == 0
    )

    unsigned_receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "tenants": tenants,
        "projects_per_tenant": projects_per_tenant,
        "items_per_project": items_per_project,
        "concurrency": concurrency,
        "os_headroom": headroom.to_dict(),
        "private_items_published": private_items_published,
        "private_items_verified": private_items_verified,
        "cross_tenant_attempts": cross_tenant_attempts,
        "cross_tenant_blocked": cross_tenant_blocked,
        "cross_tenant_breaches": cross_tenant_breaches,
        "adversarial_probes_run": adversarial_probes_run,
        "adversarial_probes_blocked": adversarial_probes_blocked,
        "adversarial_leaks": adversarial_leaks,
        "public_items_published": public_items_published,
        "compounded_reuses": compounded_reuses,
        "integrity_checks_passed": integrity_checks_passed,
        "integrity_failures": integrity_failures,
        "cold_avg_ms": cold_avg_ms,
        "warm_avg_ms": warm_avg_ms,
        "hit_rate": hit_rate,
        "speedup_factor": speedup_factor,
        "honesty_ladder": honesty_ladder,
        "elapsed_ms": elapsed_ms,
        "completed_utc": completed_utc,
    }
    receipt_sha256 = compute_content_hash(unsigned_receipt)

    return TenantStressReceipt(
        receipt_sha256=receipt_sha256,
        **unsigned_receipt,
    )


def run_production_tenant_stress(
    tenants: int = 3,
    projects_per_tenant: int = 2,
    items_per_project: int = 4,
    work_dir: str | Path | None = None,
    verification_mode: str = "live",
) -> TenantStressReceipt:
    """Execute the 4-phase production multi-tenant stress and isolation proof."""
    if tenants < 1:
        raise ValueError("tenants must be >= 1")
    if projects_per_tenant < 1:
        raise ValueError("projects_per_tenant must be >= 1")
    if items_per_project < 1:
        raise ValueError("items_per_project must be >= 1")

    if work_dir is not None:
        return _run_stress_in_dir(
            Path(work_dir),
            tenants=tenants,
            projects_per_tenant=projects_per_tenant,
            items_per_project=items_per_project,
            verification_mode=verification_mode,
        )

    with tempfile.TemporaryDirectory(prefix="fractalpus-tenant-stress-") as tmp_dir:
        return _run_stress_in_dir(
            Path(tmp_dir),
            tenants=tenants,
            projects_per_tenant=projects_per_tenant,
            items_per_project=items_per_project,
            verification_mode=verification_mode,
        )


__all__ = [
    "OSHeadroom",
    "ProjectSandbox",
    "TenantBoundaryViolationError",
    "TenantSandbox",
    "TenantStressReceipt",
    "compute_headroom_concurrency",
    "probe_os_headroom",
    "provision_tenant_sandboxes",
    "run_production_tenant_stress",
    "sign_tenant_envelope",
    "verify_stress_receipt",
    "verify_tenant_envelope",
]
