# W24A: Proof-Carrying Capsules

> **Status:** Architecture & Prior-Art Specification  
> **Module:** `fractalpus.proof_carrying_capsules` & `fractalpus.federated_tablets`  
> **Goal:** Enable zero-trust, fail-closed exchange of learned primitives and capsules across federated Fractalpus nodes without leaking local secrets, paths, or unverified code.

---

## 1. Architecture Overview

Proof-Carrying Capsules (PCC) extend Fractalpus's federated tablet exchange with self-contained cryptographic provenance, formal/executable proof obligations, and a fail-closed admission pipeline. Every capsule carries both its payload (compressed library primitives / skills) and the evidence required for an independent receiver to verify safety and integrity before admission.

### 1.1 Core Components

| Component | Responsibility |
| :--- | :--- |
| **`ProofCarryingCapsule`** | Immutable, canonicalizable envelope containing `capsule_id` (`sha256:...`), payload primitives, proof obligations/witnesses, provenance metadata, and optional detached/embedded signature. |
| **`CapsuleKeyring`** | Manages trusted publisher public keys, key rotation, revocation status, and signing operations (`sign_proof_capsule`). |
| **`CapsuleTrustPolicy`** | Declarative admission policy specifying `require_signature`, allowed publisher key IDs, minimum proof/verification level, expiration/clock-skew bounds (`now_utc`), and hygiene rules. |
| **`CapsuleLedger`** | Append-only audit log recording admitted capsules (`admit_verified(capsule_obj, receipt)`) and their verification receipts for replay protection and provenance auditing. |

### 1.2 Three-Step Fail-Closed Verification Pipeline

Every capsule undergoes a strict, sequential three-step verification pipeline (`verify_and_import_capsule`) before any primitive is admitted into `target_library` or `CapsuleLedger`:

1. **Step 1 — Structural & Cryptographic Integrity:**
   - Canonicalizes the capsule payload (`canonical_json_bytes`) and verifies content-addressable `capsule_id` integrity.
   - Validates signature presence and cryptographic authenticity against `CapsuleKeyring` unless `CapsuleTrustPolicy.require_signature` is explicitly `False`.
   - Rejects malformed schemas, unknown fields, or tampered payloads immediately.
2. **Step 2 — Proof & Sandbox Verification:**
   - Evaluates the capsule's carried proof obligations / witness assertions in an isolated, zero-leakage verification context.
   - Confirms that all claimed invariants, type/contract checks, and hygiene constraints hold without executing untrusted side effects on the host.
3. **Step 3 — Trust Policy & Admission Gate:**
   - Enforces `CapsuleTrustPolicy` constraints (trusted signer, non-expired timestamp relative to `now_utc`, hygiene scan free of forbidden patterns/local paths/secrets).
   - Emits a structured verification receipt (`status="ACCEPTED"` or `"REJECTED"`, `capsule_id`, `reject_reason`).
   - Only on `ACCEPTED` does `import_proof_capsule` admit primitives into `target_library` and append the receipt to `CapsuleLedger`.

### 1.3 `federated_tablets.py` CLI & API Wiring

`fractalpus/federated_tablets.py` exposes both programmatic APIs and a CLI for capsule lifecycle management:

- **Programmatic APIs:**
  - `export_proof_capsule(capsule, dest_path, *, keyring=None, key_id=None, cfg=None, repo_root=None)`: Enforces `assert_tablet_export_allowed` (fail-closed unless `federated_tablets.export_enabled` is `True` and `privacy.airgap_mode` is not `True`), refuses symlink destinations, optionally signs via `sign_proof_capsule`, and writes atomically via `tempfile.mkstemp` + `os.replace`.
  - `verify_proof_capsule(capsule_or_path, trust_policy, *, keyring=None, now_utc=None)`: Loads capsule JSON or object and runs `verify_and_import_capsule` with `target_library=None`, returning the verification receipt.
  - `import_proof_capsule(capsule_or_path, trust_policy, target_library=None, *, keyring=None, ledger=None, now_utc=None)`: Verifies the capsule and, if `receipt.status == "ACCEPTED"`, admits primitives into `target_library` and records the admission in `CapsuleLedger` via `ledger.admit_verified(...)`.
- **CLI Subcommands (`python -m fractalpus.federated_tablets`):**
  - `export-capsule --input <path> --output <path> [--allow-export]`
  - `verify-capsule --input <path> [--allow-unsigned]`
  - `import-capsule --input <path> [--ledger <path>] [--allow-unsigned]`

---

## 2. Prior-Art Pyramid

W24A synthesizes four established research and engineering foundations:

| Layer | Prior Art | Contribution to W24A |
| :--- | :--- | :--- |
| **1. Proof-Carrying Code** | **Necula (1997)** — *Proof-Carrying Code (PCC)* | Shifts trust from the code producer to a small, fast, independent proof checker at the consumer. Capsules carry verifiable proof witnesses so receivers never trust unverified claims. |
| **2. Supply-Chain & Key Trust** | **TUF / in-toto / Sigstore** | Separates key roles, supports key rotation/revocation (`CapsuleKeyring`), enforces explicit trust policies (`CapsuleTrustPolicy`), and binds artifacts to immutable audit logs (`CapsuleLedger`). |
| **3. Library & Abstraction Learning** | **DreamCoder / Plotkin's LGG** | Guides how reusable primitives are compressed, generalized (Least General Generalization), and packaged as portable abstractions across tasks and nodes. |
| **4. Isolation & Hygiene** | **Zero-Leakage Sandbox** | Ensures capsule export and verification never leak machine-local paths, usernames, credentials, or environment state, and never mutate host state on failed verification. |

---

## 3. Threat Model & Fail-Closed Invariants

### 3.1 Threat Model
- **Malicious or Compromised Publisher:** Attempts to inject backdoored primitives, forged signatures, or expired/revoked keys.
- **Tampered Transit / Storage:** Modifies capsule JSON in flight or on disk, or attempts symlink-based arbitrary file overwrite during export.
- **Data Exfiltration / Leakage:** Attempts to smuggle local filesystem paths, usernames, API keys, or secrets inside exported capsules.
- **Replay & Downgrade Attacks:** Re-submits previously valid or unsigned capsules against a strict receiver policy.

### 3.2 Fail-Closed Invariants
1. **Default-Off Export:** `assert_tablet_export_allowed` blocks all exports unless `federated_tablets.export_enabled` is explicitly `True` and `privacy.airgap_mode` is not `True`.
2. **Symlink Refusal:** `export_proof_capsule` refuses to write to a symlink destination (`IntegrityError`).
3. **Atomic Writes:** Exports write to a temporary file in the destination directory and atomically replace via `os.replace`, cleaning up on failure.
4. **Signature-Required by Default:** `CapsuleTrustPolicy` requires valid cryptographic signatures by default; unsigned capsules are rejected unless explicitly permitted (`--allow-unsigned` / `require_signature=False`).
5. **No Partial Admission:** Any failure in Step 1, Step 2, or Step 3 aborts admission; `target_library` and `CapsuleLedger` remain untouched on `REJECTED` receipts.
6. **Zero-Leakage Hygiene:** Capsules containing forbidden patterns, secrets, or machine-local identifiers are rejected before export or admission.

---

## 4. Measured Benchmark & Test Receipts

> **Note:** Placeholder section for W24A verification. Populate with relative/repo-scoped test commands and measured results once implementation and test suites are finalized. Ensure **zero** local paths, usernames, or secrets are included.

- **Unit & Integration Tests:** `[PENDING — e.g., pytest tests/test_w24a_proof_carrying_capsules.py]`
- **CLI Self-Test:** `[PENDING — e.g., python -m fractalpus.federated_tablets --self-test]`
- **Benchmark Receipts:** `[PENDING — e.g., verification latency p50/p99, capsule size overhead, rejection rate on tampered/unsigned fixtures]`
