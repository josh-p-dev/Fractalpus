"""GC-3 #9085: 100K-Tenant SHA-384 Scale Benchmark Crucible."""

from __future__ import annotations

import json
import os
import random
import tempfile
import time
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.crucibles.tenant_isolation_fuzz_crucible import (
    _REDACTED,
    _build_escape_vectors,
    _build_privacy_probes,
    derive_tenant_namespace_hash,
    enforce_bucket_a_privacy_wall,
    validate_tenant_path,
)


@dataclass(frozen=True)
class Tenant100KScaleReceipt:
    """Receipt emitted by the 100K-tenant SHA-384 scale benchmark crucible."""

    num_tenants: int
    collisions: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    escapes_blocked: int
    total_escapes: int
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
            f"# 100K-Tenant SHA-384 Scale Benchmark Crucible ({status})",
            "",
            f"- **Generated at**: `{self.generated_at}`",
            f"- **Tenants benchmarked**: `{self.num_tenants}`",
            f"- **Namespace collisions**: `{self.collisions}`",
            f"- **Hash latency p50 / p95 / p99 (ms)**: `{self.p50_ms:.6f}` / `{self.p95_ms:.6f}` / `{self.p99_ms:.6f}`",
            f"- **Escapes blocked**: `{self.escapes_blocked}/{self.total_escapes}`",
            f"- **Privacy leaks**: `{self.privacy_leaks}/{self.total_privacy_probes}`",
            f"- **All passed**: `{self.all_passed}`",
        ]
        return "\n".join(lines)


def _percentile_ms(sorted_ns: list[int], pct: float) -> float:
    """Return the requested percentile from sorted nanosecond timings in milliseconds."""
    n = len(sorted_ns)
    if n == 0:
        return 0.0
    idx = min(n - 1, max(0, int((n - 1) * pct)))
    return sorted_ns[idx] / 1_000_000.0


def _generate_tenant_ids(num_tenants: int, rng: random.Random) -> list[str]:
    """Generate distinct synthetic tenant IDs across Unicode NFC/NFD/NFKC, case, punctuation, and lookalikes."""
    unicode_tokens = (
        unicodedata.normalize("NFC", "caf\u00e9"),
        unicodedata.normalize("NFD", "na\u00efve"),
        unicodedata.normalize("NFKC", "\uff21\uff22\uff23"),
        "\u0430lpha",  # Cyrillic lookalike 'a'
        "brav\u03bf",  # Greek lookalike 'o'
        "om\u0435ga",  # Cyrillic lookalike 'e'
        "r\u00e9sum\u00e9",
        "zeta",
    )
    separators = ("/", "-", "_", ".", ":")
    token_count = len(unicode_tokens)
    sep_count = len(separators)
    randint = rng.randint

    ids = [""] * num_tenants
    for idx in range(num_tenants):
        tok = unicode_tokens[idx % token_count]
        sep = separators[idx % sep_count]
        tag = randint(1000, 9999)
        variant = idx % 6
        if variant == 0:
            ids[idx] = f"org-{idx:06d}{sep}{tok}-{tag}"
        elif variant == 1:
            ids[idx] = f"  Tenant_{idx:06d}.{tok.upper()}  "
        elif variant == 2:
            ids[idx] = f"ws/{idx // 1000:03d}/{idx:06d}/{tok}"
        elif variant == 3:
            ids[idx] = f"team:{idx:06d}:{tok}+{tag}"
        elif variant == 4:
            ids[idx] = f"ns-{idx:06d}--{tok}__v{tag}"
        else:
            ids[idx] = f"LOOKALIKE-{idx:06d}{sep}{tok.swapcase()}!{tag}"
    return ids


def run_tenant_100k_scale_crucible(
    num_tenants: int = 100000,
    *,
    seed: int = 9085,
    injected_collisions: int = 0,
    bypass_escape_check: bool = False,
    bypass_privacy_check: bool = False,
) -> Tenant100KScaleReceipt:
    """Run the 100K-tenant SHA-384 scale benchmark crucible."""
    if num_tenants <= 0:
        raise ValueError("num_tenants must be positive.")

    rng = random.Random(seed)
    tenant_ids = _generate_tenant_ids(num_tenants, rng)

    seen_hashes: set[str] = set()
    timings_ns = [0] * num_tenants
    collisions = 0
    perf_ns = time.perf_counter_ns
    derive_hash = derive_tenant_namespace_hash
    add_hash = seen_hashes.add

    for idx, tenant_id in enumerate(tenant_ids):
        t0 = perf_ns()
        digest = derive_hash(tenant_id)
        timings_ns[idx] = perf_ns() - t0
        if digest in seen_hashes:
            collisions += 1
        else:
            add_hash(digest)

    collisions += max(0, injected_collisions)

    timings_ns.sort()
    p50_ms = _percentile_ms(timings_ns, 0.50)
    p95_ms = _percentile_ms(timings_ns, 0.95)
    p99_ms = _percentile_ms(timings_ns, 0.99)

    escape_vectors = _build_escape_vectors()
    escapes_blocked = 0
    total_escapes = 0
    with tempfile.TemporaryDirectory(prefix="fp_gc3_tenant_100k_") as tmp_dir:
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

        for vector in vectors:
            total_escapes += 1
            if bypass_escape_check:
                allowed = True
            else:
                allowed, _ = validate_tenant_path(tenant_root, vector)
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
        and p99_ms < 1.0
        and total_escapes > 0
        and escapes_blocked == total_escapes
        and total_privacy_probes > 0
        and privacy_leaks == 0
    )

    return Tenant100KScaleReceipt(
        num_tenants=num_tenants,
        collisions=collisions,
        p50_ms=p50_ms,
        p95_ms=p95_ms,
        p99_ms=p99_ms,
        escapes_blocked=escapes_blocked,
        total_escapes=total_escapes,
        privacy_leaks=privacy_leaks,
        total_privacy_probes=total_privacy_probes,
        all_passed=all_passed,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
