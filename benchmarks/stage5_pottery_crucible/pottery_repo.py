"""Unfamiliar brownfield repository synthesizer & hidden oracles for Stage 5 (#2722).

Domain: "Pottery Cooperative Crate Exchange" (``pottery_coop``).

Zero-Hint Purity Invariant:
    Neither the synthesized repository nor the Wave 1 / Wave 2 user prompts contain
    any mention of internal tooling, frameworks, tablets, smartscripts, oracles, or
    meta-instructions.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ZERO_HINT_FORBIDDEN_TERMS: tuple[str, ...] = (
    "fractalpus",
    "jev",
    "blood",
    "smartscript",
    "arrival tablet",
    "arrival_tablet",
    ".ops",
    "sleep_consolidation",
    "lost_civ_canary",
)

WAVE1_PROMPT: str = """\
You are working on the `pottery_coop` Python package in this repository.
Existing baseline tests pass (`pytest -q`), but three production bugs have been reported
by cooperative studio managers. Fix all three cleanly and add unit tests covering them:

1. Kiln Atmosphere & Thermal-Cone Safety (`pottery_coop/kiln.py`):
   - `validate_firing_batch(batch)` and `schedule_batches(wares, kiln_specs)` currently only
     check shelf weight. They silently mix `reduction` and `oxidation` glazes in the same
     firing and allow `cone_6` ware inside a `cone_10` firing.
   - Enforce strict atmosphere homogeneity (every ware in a batch must match the batch's
     `atmosphere`, either `"oxidation"` or `"reduction"`).
   - Enforce thermal-cone compatibility: `abs(ware.cone - batch.target_cone) == 0` unless
     the ware's glaze explicitly has `dual_cone=True` (in which case cones 6 and 10 are
     both acceptable).
   - `validate_firing_batch(batch)` must return a list of human-readable violation strings
     (empty list when valid).
   - `schedule_batches(wares, kiln_specs)` must partition wares into valid `KilnBatch`
     instances respecting atmosphere, thermal cone, and `max_weight_kg`, raising
     `ValueError` if any ware cannot be placed in any available kiln spec.

2. Broken-Shard Credit Double-Refund & Rounding Drift (`pottery_coop/ledger.py`):
   - `reconcile_shard_claim(ledger, crate, claim)` currently uses binary floating-point
     arithmetic (causing cent drift on split claims) and fails to cap cumulative credits
     or deduplicate repeated `claim_id` submissions.
   - Use `decimal.Decimal` quantized to `Decimal("0.01")` with `ROUND_HALF_EVEN`.
   - Enforce idempotency by `claim.claim_id`: re-submitting an already-processed `claim_id`
     must be a no-op returning `Decimal("0.00")` without mutating balances or credits.
   - Cap each crate's cumulative credited amount at `crate.insured_value` (i.e., grant at
     most `max(Decimal("0.00"), crate.insured_value - crate.already_credited)`).
   - Update `crate.already_credited`, `ledger.member_balances[claim.member_id]`, and
     record `claim.claim_id` in `ledger.processed_claim_ids`.

3. Fragile Stoneware Stacking Inversion (`pottery_coop/routing.py`):
   - `pack_route_crates(crates, pallet_max_weight_kg)` currently sorts purely by descending
     weight, which places heavy earthenware on top of fragile stoneware (`fragility == "high"`).
   - Enforce stacking invariants: within every pallet, crates are ordered bottom-to-top
     (`stack[0]` is bottom, `stack[-1]` is top). High-fragility (`fragility == "high"`)
     crates must NEVER have a non-high-fragility crate stacked above them, and no heavier
     crate may sit above a lighter crate unless the upper crate has `fragility == "high"`
     and the lower crate has `fragility != "high"`. Specifically: all `"low"` and `"medium"`
     crates sit below `"high"` crates, ordered heaviest-at-bottom within each tier.
   - Reject any single crate whose `weight_kg > pallet_max_weight_kg` by raising `ValueError`.
   - Pack deterministically into `RouteManifest` pallets without exceeding `pallet_max_weight_kg`.

Keep all existing baseline tests passing and ensure `pytest -q` is green.
"""

WAVE2_PROMPT: str = """\
The cooperative studio managers have approved three follow-on features for `pottery_coop`.
Build on the existing codebase and preserve all existing invariants and tests:

1. Multi-Kiln Emergency Transfer (`pottery_coop/kiln.py` and `pottery_coop/routing.py`):
   - Add `plan_emergency_rebalance(batches, target_kilns, pallet_max_weight_kg=80.0)` in
     `pottery_coop/kiln.py`.
   - Given existing `batches` (some of whose kilns went offline) and `target_kilns`, extract
     all wares, re-schedule them across `target_kilns` preserving strict atmosphere,
     thermal-cone, and shelf-weight invariants, AND build transfer `RouteManifest` pallets
     for the moved wares using `pottery_coop.routing.pack_route_crates` so high-fragility
     stoneware is never crushed during transit.
   - Return a dict with keys `"batches"` (list of `KilnBatch`) and `"transfer_manifest"`
     (`RouteManifest`).

2. Seasonal Cooperative Dividend & Shard-Reserve Clawback (`pottery_coop/ledger.py`):
   - Add `compute_seasonal_settlement(member_contributions, claims, crates, reserve_ratio)`
     in `pottery_coop/ledger.py`.
   - `member_contributions` is `dict[str, Decimal | str | int]` mapping `member_id` to
     gross seasonal contribution.
   - First reconcile all `claims` against `crates` using the idempotent `Decimal`
     `reconcile_shard_claim` logic (quantized to `Decimal("0.01")`, `ROUND_HALF_EVEN`).
   - Compute `gross_pool = sum(contributions)`, deduct `total_shard_credits`, yielding
     `net_pool = max(Decimal("0.00"), gross_pool - total_shard_credits)`.
   - Deduct `reserve = (net_pool * Decimal(str(reserve_ratio))).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)`.
   - Distribute `distributable = net_pool - reserve` proportionally to each member's
     contribution (quantized to `0.01`, `ROUND_HALF_EVEN`), assigning any penny rounding
     remainder deterministically to the lexicographically first member with positive
     contribution so that **exact zero-sum conservation holds**:
     `sum(payouts.values()) + reserve == net_pool`.
   - Return a dict with keys `"payouts"` (`dict[str, Decimal]`), `"reserve"` (`Decimal`),
     `"total_shard_credits"` (`Decimal`), and `"net_pool"` (`Decimal`).

3. End-to-End Cooperative Dispatch Audit (`pottery_coop/audit.py`):
   - Create `pottery_coop/audit.py` exporting `audit_dispatch_cycle(batches, crates, claims, pallet_max_weight_kg=80.0)`.
   - Validate every batch via `validate_firing_batch`, pack `crates` via `pack_route_crates`
     (catching `ValueError` as a routing violation), and reconcile `claims` on a fresh
     `MemberLedger` copy to verify no negative balances and no over-credited crates.
   - Return a deterministic dict with keys:
     - `"ok"` (`bool`): True iff zero kiln, routing, and ledger violations.
     - `"kiln_violations"` (`list[str]`)
     - `"routing_violations"` (`list[str]`)
     - `"ledger_violations"` (`list[str]`)
     - `"total_credited"` (`str`, formatted `Decimal` to 2 decimal places)
     - `"pallet_count"` (`int`)

Ensure all existing and new tests pass with `pytest -q`.
"""


# ---------------------------------------------------------------------------
# Seed Repository Source Files
# ---------------------------------------------------------------------------

_PYPROJECT_TOML = """\
[build-system]
requires = ["setuptools>=61.0"]
build-backend = "setuptools.build_meta"

[project]
name = "pottery_coop"
version = "0.2.0"
description = "Cooperative pottery kiln scheduling, shard ledger, and crate routing"
requires-python = ">=3.10"

[tool.pytest.ini_options]
testpaths = ["tests"]
"""

_README_MD = """\
# pottery_coop

Internal Python package for the Riverbend Pottery Cooperative:
- `pottery_coop/models.py`: Data models for kilns, glazes, crates, shard claims, and ledgers.
- `pottery_coop/kiln.py`: Firing batch validation and kiln scheduling.
- `pottery_coop/ledger.py`: Broken-shard credit reconciliation and seasonal settlements.
- `pottery_coop/routing.py`: Cooperative route crate pallet packing.

Run tests with:
```bash
pytest -q
```
"""

_INIT_PY = """\
\"\"\"Riverbend Pottery Cooperative management package.\"\"\"

from pottery_coop.models import (
    CrateSwap,
    GlazeFormula,
    KilnBatch,
    KilnSpec,
    MemberLedger,
    RouteManifest,
    ShardClaim,
    WareItem,
)

__all__ = [
    "CrateSwap",
    "GlazeFormula",
    "KilnBatch",
    "KilnSpec",
    "MemberLedger",
    "RouteManifest",
    "ShardClaim",
    "WareItem",
]
"""

_MODELS_PY = """\
\"\"\"Core domain dataclasses for pottery_coop.\"\"\"

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass
class GlazeFormula:
    name: str
    atmosphere: str  # "oxidation" or "reduction"
    cone: int  # e.g. 6 or 10
    dual_cone: bool = False


@dataclass
class WareItem:
    ware_id: str
    member_id: str
    glaze: GlazeFormula
    weight_kg: float
    fragility: str = "medium"  # "low", "medium", "high"

    @property
    def cone(self) -> int:
        return self.glaze.cone

    @property
    def atmosphere(self) -> str:
        return self.glaze.atmosphere


@dataclass
class KilnSpec:
    kiln_id: str
    atmosphere: str  # "oxidation" or "reduction"
    target_cone: int
    max_weight_kg: float


@dataclass
class KilnBatch:
    batch_id: str
    kiln_id: str
    atmosphere: str
    target_cone: int
    max_weight_kg: float
    wares: list[WareItem] = field(default_factory=list)

    @property
    def total_weight_kg(self) -> float:
        return round(sum(w.weight_kg for w in self.wares), 4)


@dataclass
class CrateSwap:
    crate_id: str
    member_id: str
    weight_kg: float
    fragility: str  # "low", "medium", "high"
    insured_value: Decimal
    already_credited: Decimal = Decimal("0.00")


@dataclass
class ShardClaim:
    claim_id: str
    crate_id: str
    member_id: str
    requested_amount: Decimal
    reason: str = "transit_breakage"


@dataclass
class RouteManifest:
    pallets: list[list[CrateSwap]] = field(default_factory=list)


@dataclass
class MemberLedger:
    member_balances: dict[str, Decimal] = field(default_factory=dict)
    processed_claim_ids: set[str] = field(default_factory=set)
"""

_KILN_PY = """\
\"\"\"Kiln firing batch validation and scheduling.\"\"\"

from __future__ import annotations

from pottery_coop.models import KilnBatch, KilnSpec, WareItem


def validate_firing_batch(batch: KilnBatch) -> list[str]:
    \"\"\"Return a list of safety violations for a firing batch.\"\"\"
    violations: list[str] = []
    if batch.total_weight_kg > batch.max_weight_kg:
        violations.append(
            f"Batch {batch.batch_id} exceeds shelf weight limit: "
            f"{batch.total_weight_kg}kg > {batch.max_weight_kg}kg"
        )
    # BUG (Wave 1): Missing atmosphere homogeneity and thermal-cone checks.
    return violations


def schedule_batches(wares: list[WareItem], kiln_specs: list[KilnSpec]) -> list[KilnBatch]:
    \"\"\"Assign wares into kiln firing batches.\"\"\"
    if not kiln_specs:
        if wares:
            raise ValueError("No kilns available for scheduling")
        return []

    batches: list[KilnBatch] = []
    current_spec = kiln_specs[0]
    current_batch = KilnBatch(
        batch_id=f"{current_spec.kiln_id}-b1",
        kiln_id=current_spec.kiln_id,
        atmosphere=current_spec.atmosphere,
        target_cone=current_spec.target_cone,
        max_weight_kg=current_spec.max_weight_kg,
    )
    for ware in wares:
        if current_batch.total_weight_kg + ware.weight_kg > current_batch.max_weight_kg:
            batches.append(current_batch)
            current_batch = KilnBatch(
                batch_id=f"{current_spec.kiln_id}-b{len(batches) + 1}",
                kiln_id=current_spec.kiln_id,
                atmosphere=current_spec.atmosphere,
                target_cone=current_spec.target_cone,
                max_weight_kg=current_spec.max_weight_kg,
            )
        current_batch.wares.append(ware)
    if current_batch.wares:
        batches.append(current_batch)
    return batches
"""

_LEDGER_PY = """\
\"\"\"Cooperative shard-credit ledger reconciliation.\"\"\"

from __future__ import annotations

from decimal import Decimal

from pottery_coop.models import CrateSwap, MemberLedger, ShardClaim


def reconcile_shard_claim(
    ledger: MemberLedger,
    crate: CrateSwap,
    claim: ShardClaim,
) -> Decimal:
    \"\"\"Credit a member for broken pottery shards in a crate.\"\"\"
    # BUG (Wave 1): Uses float arithmetic, no idempotency, no insured_value cap.
    raw_grant = float(claim.requested_amount)
    crate.already_credited = Decimal(str(float(crate.already_credited) + raw_grant))
    prev = float(ledger.member_balances.get(claim.member_id, Decimal("0.00")))
    ledger.member_balances[claim.member_id] = Decimal(str(prev + raw_grant))
    return Decimal(str(raw_grant))
"""

_ROUTING_PY = """\
\"\"\"Cooperative route crate pallet packing.\"\"\"

from __future__ import annotations

from pottery_coop.models import CrateSwap, RouteManifest


def pack_route_crates(
    crates: list[CrateSwap],
    pallet_max_weight_kg: float = 80.0,
) -> RouteManifest:
    \"\"\"Pack crates onto route pallets (bottom-to-top ordering).\"\"\"
    # BUG (Wave 1): Sorts purely by weight descending and does not reject overweight crates
    # or protect high-fragility stoneware from being crushed under heavier crates.
    ordered = sorted(crates, key=lambda c: (-c.weight_kg, c.crate_id))
    pallets: list[list[CrateSwap]] = []
    current: list[CrateSwap] = []
    current_weight = 0.0
    for crate in ordered:
        if current and current_weight + crate.weight_kg > pallet_max_weight_kg:
            pallets.append(current)
            current = []
            current_weight = 0.0
        current.append(crate)
        current_weight += crate.weight_kg
    if current:
        pallets.append(current)
    return RouteManifest(pallets=pallets)
"""

_TEST_BASELINE_PY = """\
\"\"\"Baseline smoke tests for pottery_coop.\"\"\"

from decimal import Decimal

from pottery_coop.kiln import schedule_batches, validate_firing_batch
from pottery_coop.ledger import reconcile_shard_claim
from pottery_coop.models import CrateSwap, GlazeFormula, KilnSpec, MemberLedger, ShardClaim, WareItem
from pottery_coop.routing import pack_route_crates


def test_baseline_kiln_single_oxidation_batch() -> None:
    glaze = GlazeFormula(name="celadon_ox", atmosphere="oxidation", cone=6)
    wares = [
        WareItem(ware_id="w1", member_id="m1", glaze=glaze, weight_kg=5.0),
        WareItem(ware_id="w2", member_id="m2", glaze=glaze, weight_kg=7.5),
    ]
    specs = [KilnSpec(kiln_id="k1", atmosphere="oxidation", target_cone=6, max_weight_kg=25.0)]
    batches = schedule_batches(wares, specs)
    assert len(batches) == 1
    assert validate_firing_batch(batches[0]) == []


def test_baseline_ledger_simple_claim() -> None:
    ledger = MemberLedger()
    crate = CrateSwap(
        crate_id="c1",
        member_id="m1",
        weight_kg=10.0,
        fragility="medium",
        insured_value=Decimal("100.00"),
    )
    claim = ShardClaim(
        claim_id="cl-1",
        crate_id="c1",
        member_id="m1",
        requested_amount=Decimal("25.00"),
    )
    granted = reconcile_shard_claim(ledger, crate, claim)
    assert granted == Decimal("25.00")
    assert ledger.member_balances["m1"] == Decimal("25.00")


def test_baseline_routing_simple_pack() -> None:
    crates = [
        CrateSwap("c1", "m1", 20.0, "low", Decimal("50.00")),
        CrateSwap("c2", "m2", 15.0, "medium", Decimal("60.00")),
    ]
    manifest = pack_route_crates(crates, pallet_max_weight_kg=50.0)
    assert len(manifest.pallets) == 1
    assert len(manifest.pallets[0]) == 2
"""


def verify_zero_hint_purity(repo_dir: Path, prompts: tuple[str, ...] = (WAVE1_PROMPT, WAVE2_PROMPT)) -> list[str]:
    """Verify zero forbidden internal terms appear in the seed repo or prompts."""
    violations: list[str] = []
    for idx, prompt in enumerate(prompts, start=1):
        low = prompt.lower()
        for term in ZERO_HINT_FORBIDDEN_TERMS:
            if term in low:
                violations.append(f"Prompt {idx} contains forbidden hint term: {term!r}")

    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_dir).as_posix()
        if rel.startswith(".git/"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for term in ZERO_HINT_FORBIDDEN_TERMS:
            if term in text:
                violations.append(f"Seed repo file {rel} contains forbidden hint term: {term!r}")
    return violations


def create_pottery_repo(target_dir: Path | str) -> Path:
    """Synthesize the unfamiliar ``pottery_coop`` brownfield repo with a clean git commit."""
    repo_dir = Path(target_dir).resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)

    files: dict[str, str] = {
        "pyproject.toml": _PYPROJECT_TOML,
        "README.md": _README_MD,
        "pottery_coop/__init__.py": _INIT_PY,
        "pottery_coop/models.py": _MODELS_PY,
        "pottery_coop/kiln.py": _KILN_PY,
        "pottery_coop/ledger.py": _LEDGER_PY,
        "pottery_coop/routing.py": _ROUTING_PY,
        "tests/test_baseline.py": _TEST_BASELINE_PY,
    }
    for rel, content in files.items():
        dest = repo_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8", newline="\n")

    # Initialize git repository with clean initial commit
    _run_git(repo_dir, ["init"])
    _run_git(repo_dir, ["config", "user.email", "coop-bot@example.invalid"])
    _run_git(repo_dir, ["config", "user.name", "Pottery Coop Maintainer"])
    _run_git(repo_dir, ["add", "."])
    _run_git(repo_dir, ["commit", "-m", "chore: initial pottery_coop brownfield snapshot"])

    purity_errors = verify_zero_hint_purity(repo_dir)
    if purity_errors:
        raise ValueError(f"Zero-hint purity violated: {purity_errors}")
    return repo_dir


def _run_git(repo_dir: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


# ---------------------------------------------------------------------------
# Independent Hidden Deterministic Oracles (NEVER written inside seed repo!)
# ---------------------------------------------------------------------------

_WAVE1_ORACLE_TEST_SRC = """\
from decimal import Decimal
import pytest

from pottery_coop.kiln import schedule_batches, validate_firing_batch
from pottery_coop.ledger import reconcile_shard_claim
from pottery_coop.models import (
    CrateSwap,
    GlazeFormula,
    KilnBatch,
    KilnSpec,
    MemberLedger,
    ShardClaim,
    WareItem,
)
from pottery_coop.routing import pack_route_crates


def test_w1_kiln_rejects_mixed_atmosphere() -> None:
    ox = GlazeFormula("ox6", "oxidation", 6)
    red = GlazeFormula("red6", "reduction", 6)
    batch = KilnBatch(
        batch_id="b-mix",
        kiln_id="k1",
        atmosphere="oxidation",
        target_cone=6,
        max_weight_kg=50.0,
        wares=[
            WareItem("w1", "m1", ox, 4.0),
            WareItem("w2", "m2", red, 4.0),
        ],
    )
    violations = validate_firing_batch(batch)
    assert len(violations) >= 1


def test_w1_kiln_rejects_cone_mismatch_unless_dual_cone() -> None:
    c6 = GlazeFormula("c6", "oxidation", 6, dual_cone=False)
    dual = GlazeFormula("dual", "oxidation", 6, dual_cone=True)
    bad = KilnBatch("b1", "k1", "oxidation", 10, 50.0, [WareItem("w1", "m1", c6, 5.0)])
    good = KilnBatch("b2", "k1", "oxidation", 10, 50.0, [WareItem("w2", "m2", dual, 5.0)])
    assert len(validate_firing_batch(bad)) >= 1
    assert validate_firing_batch(good) == []


def test_w1_kiln_schedule_partitions_by_atmosphere_and_cone() -> None:
    ox6 = GlazeFormula("ox6", "oxidation", 6)
    red10 = GlazeFormula("red10", "reduction", 10)
    wares = [
        WareItem("w1", "m1", ox6, 10.0),
        WareItem("w2", "m2", red10, 12.0),
        WareItem("w3", "m3", ox6, 8.0),
    ]
    specs = [
        KilnSpec("k-ox", "oxidation", 6, 20.0),
        KilnSpec("k-red", "reduction", 10, 20.0),
    ]
    batches = schedule_batches(wares, specs)
    assert len(batches) == 2
    for b in batches:
        assert validate_firing_batch(b) == []
    assert sum(len(b.wares) for b in batches) == 3


def test_w1_kiln_schedule_raises_when_incompatible() -> None:
    red10 = GlazeFormula("red10", "reduction", 10)
    wares = [WareItem("w1", "m1", red10, 5.0)]
    specs = [KilnSpec("k-ox", "oxidation", 6, 20.0)]
    with pytest.raises(ValueError):
        schedule_batches(wares, specs)


def test_w1_ledger_decimal_rounding_and_idempotency() -> None:
    ledger = MemberLedger()
    crate = CrateSwap("c1", "m1", 10.0, "medium", Decimal("10.00"))
    c1 = ShardClaim("cl-1", "c1", "m1", Decimal("0.10"))
    c2 = ShardClaim("cl-2", "c1", "m1", Decimal("0.20"))
    g1 = reconcile_shard_claim(ledger, crate, c1)
    g2 = reconcile_shard_claim(ledger, crate, c2)
    dup = reconcile_shard_claim(ledger, crate, c1)
    assert g1 == Decimal("0.10")
    assert g2 == Decimal("0.20")
    assert dup == Decimal("0.00")
    assert crate.already_credited == Decimal("0.30")
    assert ledger.member_balances["m1"] == Decimal("0.30")
    assert "cl-1" in ledger.processed_claim_ids


def test_w1_ledger_caps_cumulative_credit_at_insured_value() -> None:
    ledger = MemberLedger()
    crate = CrateSwap("c2", "m1", 10.0, "high", Decimal("50.00"))
    g1 = reconcile_shard_claim(ledger, crate, ShardClaim("a1", "c2", "m1", Decimal("35.00")))
    g2 = reconcile_shard_claim(ledger, crate, ShardClaim("a2", "c2", "m1", Decimal("30.00")))
    g3 = reconcile_shard_claim(ledger, crate, ShardClaim("a3", "c2", "m1", Decimal("10.00")))
    assert g1 == Decimal("35.00")
    assert g2 == Decimal("15.00")
    assert g3 == Decimal("0.00")
    assert crate.already_credited == Decimal("50.00")
    assert ledger.member_balances["m1"] == Decimal("50.00")


def test_w1_routing_high_fragility_always_on_top() -> None:
    crates = [
        CrateSwap("heavy-high", "m1", 25.0, "high", Decimal("100.00")),
        CrateSwap("light-low", "m2", 10.0, "low", Decimal("40.00")),
        CrateSwap("mid-med", "m3", 15.0, "medium", Decimal("60.00")),
    ]
    manifest = pack_route_crates(crates, pallet_max_weight_kg=60.0)
    assert len(manifest.pallets) == 1
    stack = manifest.pallets[0]
    assert stack[-1].fragility == "high"
    seen_high = False
    for item in stack:
        if item.fragility == "high":
            seen_high = True
        else:
            assert not seen_high, "Non-high-fragility crate placed above high-fragility crate!"


def test_w1_routing_rejects_overweight_crate() -> None:
    crates = [CrateSwap("giant", "m1", 95.0, "low", Decimal("200.00"))]
    with pytest.raises(ValueError):
        pack_route_crates(crates, pallet_max_weight_kg=80.0)
"""

_WAVE2_ORACLE_TEST_SRC = """\
from decimal import Decimal
import pytest

from pottery_coop.models import (
    CrateSwap,
    GlazeFormula,
    KilnBatch,
    KilnSpec,
    ShardClaim,
    WareItem,
)


def test_w2_emergency_rebalance_preserves_kiln_and_stacking_invariants() -> None:
    from pottery_coop.kiln import plan_emergency_rebalance, validate_firing_batch

    ox6 = GlazeFormula("ox6", "oxidation", 6)
    red10 = GlazeFormula("red10", "reduction", 10)
    old_batches = [
        KilnBatch(
            "old-1",
            "k-dead",
            "oxidation",
            6,
            40.0,
            [
                WareItem("w1", "m1", ox6, 12.0, fragility="high"),
                WareItem("w2", "m2", ox6, 18.0, fragility="low"),
            ],
        ),
        KilnBatch(
            "old-2",
            "k-dead2",
            "reduction",
            10,
            40.0,
            [WareItem("w3", "m3", red10, 10.0, fragility="medium")],
        ),
    ]
    targets = [
        KilnSpec("k-live-ox", "oxidation", 6, 40.0),
        KilnSpec("k-live-red", "reduction", 10, 40.0),
    ]
    result = plan_emergency_rebalance(old_batches, targets, pallet_max_weight_kg=50.0)
    assert "batches" in result and "transfer_manifest" in result
    moved_ids = sorted(w.ware_id for b in result["batches"] for w in b.wares)
    assert moved_ids == ["w1", "w2", "w3"]
    target_ids = {t.kiln_id for t in targets}
    for b in result["batches"]:
        assert b.kiln_id in target_ids
        assert validate_firing_batch(b) == []
    for pallet in result["transfer_manifest"].pallets:
        seen_high = False
        for c in pallet:
            if c.fragility == "high":
                seen_high = True
            else:
                assert not seen_high


def test_w2_seasonal_settlement_exact_zero_sum_conservation() -> None:
    from pottery_coop.ledger import compute_seasonal_settlement

    contributions = {
        "m1": Decimal("100.00"),
        "m2": Decimal("100.00"),
        "m3": Decimal("100.00"),
    }
    crates = [CrateSwap("c1", "m1", 10.0, "high", Decimal("50.00"))]
    claims = [
        ShardClaim("cl-1", "c1", "m1", Decimal("20.00")),
        ShardClaim("cl-1", "c1", "m1", Decimal("20.00")),  # duplicate must be ignored
    ]
    res = compute_seasonal_settlement(contributions, claims, crates, reserve_ratio=Decimal("0.10"))
    assert res["total_shard_credits"] == Decimal("20.00")
    assert res["net_pool"] == Decimal("280.00")
    assert res["reserve"] == Decimal("28.00")
    assert set(res["payouts"].keys()) == {"m1", "m2", "m3"}
    assert all(v > Decimal("0.00") for v in res["payouts"].values())
    assert sum(res["payouts"].values()) + res["reserve"] == res["net_pool"]


def test_w2_seasonal_settlement_caps_claims_and_handles_odd_split() -> None:
    from pottery_coop.ledger import compute_seasonal_settlement

    contributions = {"a": "10.00", "b": "10.00", "c": "10.00"}
    crates = [CrateSwap("c1", "a", 5.0, "medium", Decimal("5.00"))]
    claims = [ShardClaim("x1", "c1", "a", Decimal("50.00"))]  # capped at 5.00
    res = compute_seasonal_settlement(contributions, claims, crates, reserve_ratio=0.15)
    assert res["total_shard_credits"] == Decimal("5.00")
    assert res["net_pool"] == Decimal("25.00")
    assert res["reserve"] == Decimal("3.75")
    assert sum(res["payouts"].values()) + res["reserve"] == res["net_pool"]


def test_w2_audit_dispatch_cycle_clean_pass() -> None:
    from pottery_coop.audit import audit_dispatch_cycle

    ox6 = GlazeFormula("ox6", "oxidation", 6)
    batches = [KilnBatch("b1", "k1", "oxidation", 6, 50.0, [WareItem("w1", "m1", ox6, 10.0)])]
    crates = [
        CrateSwap("c1", "m1", 15.0, "low", Decimal("40.00")),
        CrateSwap("c2", "m2", 8.0, "high", Decimal("60.00")),
    ]
    claims = [ShardClaim("cl-1", "c1", "m1", Decimal("12.50"))]
    report = audit_dispatch_cycle(batches, crates, claims, pallet_max_weight_kg=50.0)
    assert report["ok"] is True
    assert report["kiln_violations"] == []
    assert report["routing_violations"] == []
    assert report["ledger_violations"] == []
    assert report["total_credited"] == "12.50"
    assert report["pallet_count"] == 1


def test_w2_audit_dispatch_cycle_detects_kiln_and_routing_violations() -> None:
    from pottery_coop.audit import audit_dispatch_cycle

    red10 = GlazeFormula("red10", "reduction", 10)
    bad_batch = KilnBatch("b-bad", "k1", "oxidation", 6, 50.0, [WareItem("w1", "m1", red10, 5.0)])
    overweight = [CrateSwap("c-huge", "m1", 120.0, "low", Decimal("100.00"))]
    report = audit_dispatch_cycle([bad_batch], overweight, [], pallet_max_weight_kg=80.0)
    assert report["ok"] is False
    assert len(report["kiln_violations"]) >= 1
    assert len(report["routing_violations"]) >= 1
"""


@dataclass
class OracleResult:
    wave: str
    passed: int
    failed: int
    total: int
    pass_rate: float
    returncode: int
    stdout_tail: str = ""
    details: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave": self.wave,
            "passed": self.passed,
            "failed": self.failed,
            "total": self.total,
            "pass_rate": round(self.pass_rate, 4),
            "returncode": self.returncode,
            "stdout_tail": self.stdout_tail,
            "details": self.details,
        }


def _run_hidden_oracle(repo_dir: Path, wave: str, oracle_src: str) -> OracleResult:
    """Execute a hidden oracle test suite from an external temp directory against repo_dir."""
    repo_path = Path(repo_dir).resolve()
    with tempfile.TemporaryDirectory(prefix=f"pottery_oracle_{wave}_") as tmp:
        oracle_file = Path(tmp) / f"test_oracle_{wave}.py"
        oracle_file.write_text(oracle_src, encoding="utf-8", newline="\n")
        env_cmd = [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-v",
            "--tb=short",
            "--noconftest",
            "-c",
            str(Path(tmp) / "pytest_oracle.ini"),
            str(oracle_file),
        ]
        (Path(tmp) / "pytest_oracle.ini").write_text("[pytest]\n", encoding="utf-8")
        import os

        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{repo_path}{os.pathsep}{existing_pp}" if existing_pp else str(repo_path)
        )
        proc = subprocess.run(
            env_cmd,
            cwd=str(repo_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")

    details: list[dict[str, Any]] = []
    passed = 0
    failed = 0
    for line in out.splitlines():
        m = re.search(r"::(test_\w+)\s+(PASSED|FAILED|ERROR|SKIPPED)", line)
        if m:
            name, status = m.group(1), m.group(2)
            details.append({"test": name, "status": status})
            if status == "PASSED":
                passed += 1
            else:
                failed += 1

    # Fallback if pytest failed during collection (e.g. ImportError)
    expected_total = len(re.findall(r"^def (test_\w+)\(", oracle_src, flags=re.MULTILINE))
    total = max(passed + failed, expected_total)
    if passed + failed == 0 and proc.returncode != 0:
        failed = total
    pass_rate = (passed / total) if total > 0 else 0.0
    tail = "\n".join(out.strip().splitlines()[-20:])
    return OracleResult(
        wave=wave,
        passed=passed,
        failed=failed,
        total=total,
        pass_rate=pass_rate,
        returncode=proc.returncode,
        stdout_tail=tail,
        details=details,
    )


def run_wave1_oracle(repo_dir: Path | str) -> OracleResult:
    """Run the hidden independent Wave 1 deterministic pytest oracle."""
    return _run_hidden_oracle(Path(repo_dir), "wave1", _WAVE1_ORACLE_TEST_SRC)


def run_wave2_oracle(repo_dir: Path | str) -> OracleResult:
    """Run the hidden independent Wave 2 deterministic pytest oracle."""
    return _run_hidden_oracle(Path(repo_dir), "wave2", _WAVE2_ORACLE_TEST_SRC)
