# Zero-Trust Federated Knowledge Tablet & Graveyard Scar Exchange Protocol (Epic E-2)

`fractalpus/federated_tablets.py` specifies a zero-trust, content-addressed exchange protocol for
sharing reusable knowledge tablets, graveyard scars, and evaluation receipts across independent
open-source Fractalpus installations using only the Python 3.10+ standard library.

## 1. Overview & Design Goals

Independent swarms accumulate hard-won operational knowledge: verified rules (`knowledge_tablet`),
falsified hypotheses with reproducible failure witnesses (`graveyard_scar`), and honest benchmark
outcomes (`eval_receipt`). Sharing these artifacts over Git, pull requests, or synced directories
compounds collective intelligence **only** if receivers never confuse unverified remote prose with
locally proven truth.

Core invariants:

- **Zero external dependencies:** Implemented strictly with the Python 3.10+ standard library.
- **Fail-closed public hygiene on both sides:** Both export and import scan every key and string
  value recursively and reject secrets, private keys, private local paths, RFC1918 addresses, and
  custom forbidden patterns before writing or admitting a bundle.
- **Zero-trust local re-verification:** Remote self-grades, prose assertions, and `remote_claims`
  never admit an artifact. A knowledge tablet is promoted to `locally_verified` only after an
  injected local verifier callback executes and passes.
- **Honest preservation of negative and inconclusive results:** `eval_receipt` treats `fail`,
  `negative`, and `inconclusive` as first-class outcomes alongside `pass`, preventing survivorship
  bias and benchmark gaming across federated installations.
- **Bi-temporal staleness control:** Every bundle carries explicit `created_utc`, `reason`, and
  `expiry_utc` bounds alongside optional deterministic `supersedes_bundle_id` links so stale rules
  expire cleanly instead of silently rotting active registries.

## 2. Canonical Content-Addressed Wire Format (`schema_version: "1.0"`)

### Deterministic Serialization & Content Addressing

All wire hashing and optional signing operate over canonical UTF-8 JSON produced by:

```python
def canonical_json_bytes(obj: Any) -> bytes: ...
```

Canonical encoding enforces:

- `sort_keys=True`
- `separators=(",", ":")`
- `ensure_ascii=False`
- `allow_nan=False`
- UTF-8 byte encoding

Content addressing computes the immutable digest over `bundle.unsigned_body()`:

```python
def compute_bundle_id(unsigned_body: Mapping[str, Any]) -> str: ...
# Returns "sha256:<64-lowercase-hex>"
```

Both `bundle_id` and `signature` are excluded from `unsigned_body()`, guaranteeing key-order
invariance across serializers and immediate tamper detection whenever any envelope field or payload
value is modified after creation.

### `FederatedBundle` Envelope Schema

| Field | Type | Constraints |
| --- | --- | --- |
| `schema_version` | `str` | Must equal `SCHEMA_VERSION` (`"1.0"`). |
| `artifact_type` | `str` | One of `ARTIFACT_TYPES = ("knowledge_tablet", "graveyard_scar", "eval_receipt")`. |
| `publisher_id` | `str` | Non-empty identifier for the publishing swarm or installation. |
| `created_utc` | `str` | ISO-8601 UTC timestamp with `Z` suffix. |
| `reason` | `str` | Non-empty rationale explaining why this artifact exists. |
| `expiry_utc` | `str` | ISO-8601 UTC timestamp with `Z` suffix; **must be strictly after `created_utc`**. |
| `scope_tags` | `tuple[str, ...]` | Serialized as a JSON array of strings scoping applicability. |
| `payload` | `dict[str, Any]` | Type-specific object validated against the artifact schema below. |
| `supersedes_bundle_id` | `str \| None` | Optional (default `None`); `"sha256:<64-lowercase-hex>"` pointing to a predecessor bundle. |
| `remote_claims` | `dict[str, Any]` | Optional (default `{}`); **explicitly UNTRUSTED** advisory metadata only, never used to bypass local verification. |
| `bundle_id` | `str` | `"sha256:<64-lowercase-hex>"` auto-computed by `FederatedBundle.create(...)`. |
| `signature` | `dict[str, Any] \| None` | Optional HMAC envelope: `{"algorithm": "hmac-sha256", "key_id": "<id>", "digest": "<hex>"}`. |

`FederatedBundle` methods:

- `.unsigned_body() -> dict[str, Any]` — returns canonical unsigned envelope fields (excluding `bundle_id` and `signature`).
- `.to_dict() -> dict[str, Any]` — returns full JSON-serializable envelope dictionary.
- `.to_canonical_json() -> str` — returns canonical UTF-8 JSON string using `canonical_json_bytes`.
- `classmethod from_dict(data: Mapping[str, Any]) -> FederatedBundle` — parses and validates envelope structure.
- `classmethod create(...) -> FederatedBundle` — validates timestamps/payload, computes `bundle_id`, and returns an immutable bundle instance.

### Type-Specific Payload Schemas & Valid JSON Examples

#### 1. `knowledge_tablet`

Required payload fields: `rule_id` (non-empty `str`), `statement` (non-empty `str`), `mechanism`
(non-empty `str`), `counterexamples` (`list`), `verifier_suite` (non-empty `list` of `dict`),
`domain_tags` (non-empty `list` of `str`).

```json
{
  "schema_version": "1.0",
  "artifact_type": "knowledge_tablet",
  "publisher_id": "swarm-alpha",
  "created_utc": "2026-12-01T00:00:00Z",
  "reason": "Prevent duplicate worktree writes during parallel dispatch",
  "expiry_utc": "2027-06-01T00:00:00Z",
  "scope_tags": ["coordination", "git"],
  "payload": {
    "rule_id": "disjoint-writer-lock-001",
    "statement": "Each parallel worker must own a strictly disjoint file set.",
    "mechanism": "Validate normalized file ownership partitions before launching sibling workers.",
    "counterexamples": [
      "Two workers editing the same index module concurrently causes silent overwrite."
    ],
    "verifier_suite": [
      {
        "check_id": "partition-disjointness",
        "kind": "unit",
        "command": "pytest -q tests/test_partition_guard.py"
      }
    ],
    "domain_tags": ["orchestration", "safety"]
  },
  "supersedes_bundle_id": null,
  "remote_claims": {
    "self_certified": false,
    "note": "Advisory only; receiver must re-verify locally."
  },
  "bundle_id": "sha256:0000000000000000000000000000000000000000000000000000000000000001",
  "signature": null
}
```

#### 2. `graveyard_scar`

Required payload fields: `scar_id` (non-empty `str`), `hypothesis` (non-empty `str`),
`failure_mode` (non-empty `str`), `failing_witness` (non-empty `dict` — prose-only scar notes
without structured witness data are rejected), `domain_tags` (non-empty `list` of `str`).

```json
{
  "schema_version": "1.0",
  "artifact_type": "graveyard_scar",
  "publisher_id": "swarm-alpha",
  "created_utc": "2026-12-01T00:00:00Z",
  "reason": "Record falsified symlink sync optimization",
  "expiry_utc": "2027-12-01T00:00:00Z",
  "scope_tags": ["transport", "security"],
  "payload": {
    "scar_id": "scar-symlink-traversal-002",
    "hypothesis": "Allowing symlinks inside federated sync directories simplifies shared caches.",
    "failure_mode": "A symlink targeting a parent directory bypasses the sync root boundary.",
    "failing_witness": {
      "test_id": "test_sync_rejects_symlink",
      "exit_code": 1,
      "observed": "escape_attempt_detected"
    },
    "domain_tags": ["security", "filesystem"]
  },
  "supersedes_bundle_id": null,
  "remote_claims": {},
  "bundle_id": "sha256:0000000000000000000000000000000000000000000000000000000000000002",
  "signature": null
}
```

#### 3. `eval_receipt`

Required payload fields: `benchmark_id` (non-empty `str`), `manifest_sha256` (strict 64-character
lowercase hex SHA-256), `outcome` (one of `EVAL_OUTCOMES = ("pass", "fail", "inconclusive", "negative")`),
`metrics` (`dict`), `domain_tags` (non-empty `list` of `str`). Negative, failing, and inconclusive
outcomes are preserved verbatim so peers learn what did **not** work.

```json
{
  "schema_version": "1.0",
  "artifact_type": "eval_receipt",
  "publisher_id": "swarm-beta",
  "created_utc": "2026-12-02T12:00:00Z",
  "reason": "Publish honest negative delta for aggressive cache pruning variant",
  "expiry_utc": "2027-03-02T12:00:00Z",
  "scope_tags": ["evaluation", "rsi"],
  "payload": {
    "benchmark_id": "e2-cache-retention-v1",
    "manifest_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "outcome": "negative",
    "metrics": {
      "win_rate": 0.41,
      "loss_rate": 0.59,
      "n_pairs": 100
    },
    "domain_tags": ["benchmark", "memory"]
  },
  "supersedes_bundle_id": null,
  "remote_claims": {},
  "bundle_id": "sha256:0000000000000000000000000000000000000000000000000000000000000003",
  "signature": null
}
```

### Supporting Types & Exceptions

| Symbol | Fields / Purpose |
| --- | --- |
| `HygieneViolation` | `(code, field_path, detail)` structured record for a single public-hygiene finding. |
| `HygieneViolationError(ValueError)` | Raised on fail-closed hygiene failure; exposes `.violations`. |
| `IntegrityError(ValueError)` | Raised on digest mismatch, invalid `bundle_id`, missing/invalid signature, or malformed envelope integrity. |
| `VerificationResult` | `(passed, witness, duration_ms=0.0)` returned by local verifier callbacks. |
| `BundleRecord` | `(bundle, trust_tier, admitted_utc, verification_witness, superseded_by=None)` stored by `FederatedRegistry`. |
| `SyncReport` | `(admitted, rejected_local_check, rejected_hygiene, rejected_integrity, duplicates, expired, superseded)` list-typed summary returned by `sync_from_directory`. |
| `PruneReport` | `(expired_ids, superseded_ids, active_remaining)` summary returned by `prune`. |

## 3. Zero-Trust Local Re-Verification Admissions Flow (`FederatedRegistry`)

```mermaid
flowchart TD
    A["Publisher: export_bundle"] --> B["Export Public-Hygiene Gate (scan_bundle_hygiene)"]
    B -->|"Violations"| BX["Raise HygieneViolationError (blocked)"]
    B -->|"Clean"| C["Git / PR / Directory Transport"]
    C --> D["Receiver: sync_from_directory (sorted .json/.jsonl; reject symlinks & traversal)"]
    D --> E["Import Public-Hygiene Gate (scan_bundle_hygiene)"]
    E -->|"Violations"| EX["Raise HygieneViolationError -> SyncReport.rejected_hygiene"]
    E -->|"Clean"| F["verify_bundle_integrity (digest + optional HMAC keyring)"]
    F -->|"Mismatch / Invalid Sig"| FX["Raise IntegrityError -> SyncReport.rejected_integrity"]
    F -->|"Valid"| G{"expiry_utc <= now_utc?"}
    G -->|"Yes"| GX["Trust tier: expired -> SyncReport.expired"]
    G -->|"No"| H{"bundle_id already stored?"}
    H -->|"Yes"| HX["Return existing BundleRecord -> SyncReport.duplicates"]
    H -->|"No"| I["Local Verifier Callback (ignore remote_claims)"]
    I -->|"Missing verifier / passed=False / raises"| IX["Trust tier: rejected_local_check (quarantined)"]
    I -->|"passed=True"| J["Trust tier: locally_verified (update supersedes_bundle_id chain)"]
```

### `FederatedRegistry` API Signatures

```python
class FederatedRegistry:
    def __init__(
        self,
        *,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        keyring: PublisherKeyring | None = None,
        require_signature: bool = False,
        forbidden_patterns: Sequence[str] = (),
    ) -> None: ...

    def import_bundle(
        self,
        source: FederatedBundle | Mapping[str, Any] | str | bytes | Path,
        *,
        now_utc: str | None = None,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
    ) -> BundleRecord: ...

    def get_record(self, bundle_id: str) -> BundleRecord | None: ...

    def prune(self, *, now_utc: str | None = None) -> PruneReport: ...

    def active_bundles(
        self,
        *,
        artifact_type: str | None = None,
        domain_tag: str | None = None,
        now_utc: str | None = None,
    ) -> list[BundleRecord]: ...

    def sync_from_directory(
        self,
        directory: Path | str,
        *,
        now_utc: str | None = None,
    ) -> SyncReport: ...
```

### Trust Tier State Machine (`TRUST_TIERS`)

Every record stored in `FederatedRegistry` carries one of five trust tiers defined in `TRUST_TIERS`:

1. **`locally_verified`:** Passed hygiene, integrity, expiry, and admissions checks; returned by
   `active_bundles()` until expired or superseded.
   - `knowledge_tablet`: requires `tablet_verifier` to execute and return `passed=True`.
   - `graveyard_scar`: runs `scar_verifier` when provided; otherwise admits with
     `verification_witness={"passed": True, "failing_witness_present": True}`.
   - `eval_receipt`: admits honestly while recording `outcome` and `manifest_sha256` in
     `verification_witness` (`{"passed": True, "outcome": ..., "manifest_sha256": ...}`).
2. **`rejected_local_check`:** Failed local verification, including when `tablet_verifier` is
   `None` (records `verification_witness={"error": "local_verifier_required", "passed": False}`),
   when the verifier returns `passed=False`, or when the verifier raises an exception. Even if
   `remote_claims` asserts `self_certified: true` or `grade: "PASS"`, the bundle is never returned
   by `active_bundles()`.
3. **`quarantined`:** Reserved policy tier present in `TRUST_TIERS` for external/future policy
   holds. Current `FederatedRegistry` assigns `locally_verified`, `rejected_local_check`, `expired`,
   and `superseded`.
4. **`superseded`:** Previously active record replaced by a newer `locally_verified` bundle pointing
   at it via `supersedes_bundle_id` (sets `superseded_by = bundle.bundle_id`).
5. **`expired`:** Reached or passed `expiry_utc <= now_utc` either at import time or during
   `prune()`.

### Directory Transport & Error Handling Semantics

`sync_from_directory` scans sorted `.json` and `.jsonl` files under the given root directory and
strictly rejects symlinks and path-traversal entries escaping the sync root. Each bundle is
processed independently so a single poisoned file never aborts the entire sync.

Note the strict distinction between failure classes:

- **`HygieneViolationError`:** Raised directly by `import_bundle()`; caught and counted in
  `SyncReport.rejected_hygiene` during `sync_from_directory()`.
- **`IntegrityError`:** Raised directly by `import_bundle()`; caught and counted in
  `SyncReport.rejected_integrity` during `sync_from_directory()`.
- **`rejected_local_check`:** Returned as a quarantined `BundleRecord` (not raised) and counted in
  `SyncReport.rejected_local_check`; never returned by `active_bundles()`.

## 4. Fail-Closed Public-Hygiene & Redaction Gate

```python
def scan_bundle_hygiene(
    obj: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> list[HygieneViolation]: ...
```

```python
def export_bundle(
    bundle: FederatedBundle,
    dest_path: Path | str,
    *,
    keyring: PublisherKeyring | None = None,
    key_id: str | None = None,
    forbidden_patterns: Sequence[str] = (),
    append_jsonl: bool = False,
) -> Path: ...
```

Hygiene scanning is enforced symmetrically on **both** boundaries:

- **Export (`export_bundle`):** Refuses symlink destinations (`IntegrityError`), optionally signs
  when both `keyring` and `key_id` are supplied, calls
  `verify_bundle_integrity(to_export, keyring=keyring, require_signature=False)`, runs
  `scan_bundle_hygiene(...)` (raising `HygieneViolationError` on any violation), and writes
  atomically via a temporary file + `os.replace()` (or appends newline-delimited canonical JSON
  when `append_jsonl=True`).
- **Import (`FederatedRegistry.import_bundle`):** Runs `scan_bundle_hygiene()` before admitting or
  verifying any bundle and raises `HygieneViolationError` if any violation is detected.

The scanner walks nested dictionaries and lists recursively, inspecting both keys and string values
for:

- **Secret and API tokens:** Provider-style access tokens, personal access tokens, bearer tokens,
  and secret/password/token key-value assignments (always replace with placeholders such as
  `<REDACTED_TOKEN>`).
- **Sensitive key names (`sensitive_key_value`):** Any mapping key matching `_SENSITIVE_KEY_NAMES`
  (case-insensitive: `password`, `passwd`, `secret`, `api_key`, `apikey`, `access_token`,
  `auth_token`, `private_key`, `client_secret`) with a non-empty string value.
- **Private key PEM headers:** Asymmetric private key block markers (never embed literal header
  lines in federated bundles or docs).
- **Private absolute local paths:** Windows drive user paths (`<DRIVE>:\Users\<username>\...`),
  macOS user directories (`/Users/<username>/...`), Linux home directories (`/home/<username>/...`),
  and UNC share paths.
- **RFC1918 private IPv4 ranges:** Internal network addresses in `10/8`, `172.16/12`, and
  `192.168/16` (refer to them conceptually or as `<PRIVATE_IPV4>`).
- **Custom `forbidden_patterns`:** Caller-supplied **case-insensitive literal substrings**
  (matched via `re.escape(pat), re.IGNORECASE`, not raw regexes) for private repository names,
  internal org markers, or confidential identifiers.

At repository CI level, `scripts/check_public_hygiene.py` enforces the equivalent zero-leak gate
across tracked files, schemas, and documentation.

## 5. Anti-Poisoning, Sybil & Staleness Defenses

- **Content-addressed deduplication & tamper resistance:** Re-importing an identical valid bundle
  returns the existing `BundleRecord` without duplicating state (`SyncReport.duplicates`). Any
  tampered payload reusing an existing `bundle_id` fails SHA-256 verification and raises
  `IntegrityError`.
- **Mandatory `reason` + `expiry_utc` TTL:** `expiry_utc` must be strictly later than
  `created_utc`. `FederatedRegistry.prune(now_utc=...)` deterministically transitions stale records
  to `expired` and returns a `PruneReport`.
- **Deterministic supersession chains with cycle guards:** `supersedes_bundle_id` links form a
  directed acyclic chain. Cycle detection prevents self-referential or circular supersession graphs,
  and **only** a `locally_verified` bundle may mark its predecessor as `superseded`.
- **Optional `PublisherKeyring` HMAC-SHA256 signing:**
  - `PublisherKeyring.add_key(key_id: str, secret: bytes) -> None` registers a non-empty signing
    secret under `key_id`.
  - `PublisherKeyring.sign_bundle(bundle, key_id)` signs the canonical unsigned body plus
    `bundle_id` using HMAC-SHA256.
  - `PublisherKeyring.verify_signature(bundle)` checks digests in constant time via
    `hmac.compare_digest`.
  - `verify_bundle_integrity` verifies signatures whenever `require_signature=True` **or**
    (`signature is not None and keyring is not None`). Setting `require_signature=True` in
    `verify_bundle_integrity` or `FederatedRegistry` enforces fail-closed cryptographic publisher
    authentication against the configured keyring.

## 6. Two-Swarm Git Exchange Walkthrough (End-to-End Example)

```python
from pathlib import Path

from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    VerificationResult,
    export_bundle,
)

# 1. Shared keyring provisioned out of band for Swarm A and Swarm B.
keyring = PublisherKeyring(keys={"swarm-a-k1": b"shared-demo-signing-secret"})

# 2. Swarm A creates, signs, and exports a knowledge tablet into a transport dir.
tablet = FederatedBundle.create(
    artifact_type="knowledge_tablet",
    publisher_id="swarm-a",
    created_utc="2026-12-01T00:00:00Z",
    reason="Prevent concurrent edits on shared module",
    expiry_utc="2027-06-01T00:00:00Z",
    scope_tags=("coordination", "git"),
    payload={
        "rule_id": "disjoint-writer-lock-001",
        "statement": "Each parallel worker owns a strictly disjoint file set.",
        "mechanism": "Check normalized path ownership before worker launch.",
        "counterexamples": ["Concurrent edits to one module silently overwrite."],
        "verifier_suite": [{"check_id": "disjoint-check", "kind": "unit"}],
        "domain_tags": ["orchestration"],
    },
    remote_claims={"self_certified": True},
)

transport_dir = Path("federated_outbox")
export_bundle(
    tablet,
    dest_path=transport_dir / "tablet_001.json",
    keyring=keyring,
    key_id="swarm-a-k1",
)

# 3. After Git/PR sync, Swarm B configures a zero-trust registry.
def local_tablet_verifier(bundle: FederatedBundle) -> VerificationResult:
    # Ignore bundle.remote_claims completely; verify strictly via local policy.
    if bundle.payload.get("rule_id") == "disjoint-writer-lock-001":
        return VerificationResult(passed=True, witness={"check": "local_ok"}, duration_ms=1.2)
    return VerificationResult(passed=False, witness={"check": "local_failed"}, duration_ms=0.8)

registry = FederatedRegistry(
    tablet_verifier=local_tablet_verifier,
    keyring=keyring,
    require_signature=True,
)

# 4. Sync the directory and inspect the report (SyncReport fields are lists).
report = registry.sync_from_directory(transport_dir, now_utc="2026-12-10T00:00:00Z")
assert len(report.admitted) == 1
assert len(report.rejected_local_check) == 0

# 5. A forged remote claim without local proof is quarantined as rejected_local_check.
poisoned = FederatedBundle.create(
    artifact_type="knowledge_tablet",
    publisher_id="swarm-a",
    created_utc="2026-12-01T00:00:00Z",
    reason="Unverified shortcut claim",
    expiry_utc="2027-06-01T00:00:00Z",
    scope_tags=("coordination",),
    payload={
        "rule_id": "unverified-shortcut-999",
        "statement": "Skip local checks when remote claims self_certified.",
        "mechanism": "Trust remote_claims field directly.",
        "counterexamples": [],
        "verifier_suite": [{"check_id": "none", "kind": "unit"}],
        "domain_tags": ["orchestration"],
    },
    remote_claims={"self_certified": True},
)
signed_poisoned = keyring.sign_bundle(poisoned, "swarm-a-k1")
quarantined = registry.import_bundle(signed_poisoned, now_utc="2026-12-10T00:00:00Z")
assert quarantined.trust_tier == "rejected_local_check"

# 6. Active queries exclude quarantined/expired records; prune retires stale ones.
active = registry.active_bundles(artifact_type="knowledge_tablet", now_utc="2026-12-10T00:00:00Z")
assert len(active) == 1
prune_report = registry.prune(now_utc="2028-01-01T00:00:00Z")
assert prune_report.active_remaining == 0
```

### Verification Commands

```bash
python -B -m pytest tests/test_federated_tablets_e2.py -q
python -B scripts/check_public_hygiene.py
```
