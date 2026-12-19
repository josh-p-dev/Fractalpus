# Jev Routing Contract (`jev_routing.md`)

> **Status:** Public contract specification  
> **Scope:** Optional pure-stdlib `scripts/jev_adapter.py` and `scripts/routing_bandit.py` v2 integration

---

## 1. Purpose

This contract defines the optional integration between:

- `scripts/jev_adapter.py` — a zero-dependency, pure-stdlib Python HTTP adapter for the TypeSafe System One API (`jev-1.16.0` by default).
- `scripts/routing_bandit.py` v2 — a contextual routing bandit that can consult `jev_adapter.py` to score, classify, and gate model-tier routing decisions while falling back cleanly when the adapter is disabled, unconfigured, or rate-limited.

The integration is **strictly optional**: callers MUST continue to function using local/default routing policies when `JEV_API_KEY` is unset or `--dry-run` is active.

---

## 2. HTTP & Authentication Contract

| Item | Specification |
| --- | --- |
| **Base URL** | `https://api.typesafe.ai` |
| **Inference endpoint** | `POST /v1/systemone` |
| **Model discovery endpoint** | `GET /v1/models` |
| **Default pinned model** | `jev-1.16.0` (overridable via explicit config/flag) |
| **Authentication** | `Authorization: Bearer <JEV_API_KEY>` |
| **Credential source** | Environment variable `JEV_API_KEY` **only**. Never commit, persist to disk, echo, or log the key or full `Authorization` header. |
| **Content-Type** | `application/json` |
| **Optional long-context header** | `TypeSafe-Danger-Zone-Long-Context: true` (opt-in only; omitted by default) |

Implementations MUST reject non-HTTPS base URLs outside explicit local test harnesses and MUST redact `Authorization` headers in all exception messages and telemetry.

---

## 3. Request Hygiene & Response Validation

### Request Hygiene
Before issuing `POST /v1/systemone`, the adapter MUST validate:
1. **Encoding:** Valid UTF-8 JSON with **no BOM** (`\xef\xbb\xbf`).
2. **Numeric safety:** Finite numbers only (`NaN`, `Infinity`, and `-Infinity` rejected via `allow_nan=False`).
3. **Nesting depth:** Maximum JSON nesting depth `<= 64`.
4. **Payload size:** Serialized request body `<= 32 MiB` (`33,554,432` bytes).

### Response Validation
On a `2xx` response, the adapter MUST validate:
1. Valid UTF-8 JSON object with finite numeric values only.
2. Required response keys are present and match expected types (e.g., `model`, `scores` / probabilities map, or `noul` field when requested).
3. All probability and score values lie strictly within `[0.0, 1.0]`.
4. Missing keys, non-finite values, or out-of-range scores MUST be treated as invalid responses and trigger safe fallback rather than silent coercion.

---

## 4. HTTP Error & Retry Semantics

| Status / Condition | Classification | Retry Policy | Caller Behavior |
| --- | --- | --- | --- |
| `400`, `413`, `415`, `422` | Client / schema error | **Do not retry** | Surface structured error; fall back to local routing policy. |
| `401` | Authentication error | **Do not retry** | Mark adapter unavailable for current run; redact secrets; fall back. |
| `429` | Rate limit (engine-level) | **Respect `Retry-After`**, bounded exponential backoff with jitter | Record engine-level `429` counter/cooldown; fall back once budget exhausted. |
| `529` | Service overloaded | Bounded exponential backoff with jitter | Retry up to max attempts; fall back cleanly on exhaustion. |
| Network / DNS / timeout | Transient transport error | Bounded exponential backoff with jitter (within timeout budget) | Fall back cleanly on exhaustion without blocking critical paths. |

---

## 5. Agent-Native Patterns

1. **Companion `noul` guard:**  
   Routing decisions pair primary classification/scoring with a companion `noul` check:
   - `noul > 0.70` → **high-confidence allow** (accept the Jev routing signal).
   - `noul < 0.30` → **reject / fallback** (ignore the Jev signal and use local/default routing).
   - `0.30 <= noul <= 0.70` → **ambiguous band** (treat as uncertain; apply conservative tie-breaker or fallback).

2. **Option-order rotation (`--verify-order`):**  
   When `--verify-order` is enabled, the adapter re-runs evaluation with rotated option order to detect position bias. Divergent top choices lower confidence and trigger conservative fallback.

3. **Top-to-second separation (`p_max / p_second`):**  
   Routing evaluates the ratio between the highest probability (`p_max`) and runner-up (`p_second`). Narrow separation indicates an undecided state where escalation or default routing is preferred.

4. **MAD confidence for `score`:**  
   For multi-sample or rotated `score` evaluations, confidence is measured using the **Median Absolute Deviation (MAD)** across samples so outliers do not distort routing confidence.

5. **`--dry-run` default:**  
   CLI invocations default to `--dry-run` (validating payloads, checking cache keys, and reporting planned requests without issuing live network calls). Live calls require an explicit opt-in flag plus `JEV_API_KEY`.

6. **Digest-keyed caching:**  
   Responses may be cached locally by a deterministic SHA-256 digest of the canonicalized request payload, pinned model identifier, and relevant headers. Cached entries MUST NOT contain credentials.

7. **Engine-level `429` tracking:**  
   `429` responses are tracked at the engine/provider level (not just per-item) so subsequent calls in the same window back off or short-circuit to fallback instead of amplifying rate-limit pressure.

---

## 6. Tier-to-Model Mapping

| Routing Tier | Primary Model | Role & Escalation Criteria |
| --- | --- | --- |
| **Worker / Routine** | `helium-low` | Default low-cost tier for routine, well-scoped tasks and high-confidence classifications. |
| **Coordinator / Standard** | `helium-medium` | Standard tier for multi-step coordination, ambiguous routing bands, or elevated complexity. |
| **Critical Escalation (`<5%`)** | `gpt-6.3-astra` | Reserved for `<5%` of traffic: high-stakes decisions, repeated low-confidence/divergent checks, or critical failure escalation. |

---

## 7. Getting & Configuring a Jev Key (Agent-Native)

1. **Obtain a key:** Sign up at TypeSafe (`https://api.typesafe.ai`) and create an API key.
2. **Keep it outside git:** Store the key in a local file outside the repository (never commit it to git or paste it into logs/prompts).
3. **Key resolution order:** `scripts/jev_adapter.py` resolves the key in strict priority order, stripping whitespace and any UTF-8 BOM (`\ufeff`):
   - `env` — `JEV_API_KEY` environment variable
   - `env_file` — file path in `JEV_API_KEY_FILE`
   - `local_config` — `jev_key_file` pointer in gitignored `.ops/fractalpus.local.json`
   - `none` — unconfigured (safe fallback)
4. **1-step setup (`configure-key`):**
   ```bash
   python scripts/jev_adapter.py configure-key --from-file <path>
   ```
   Validates that the key file is non-empty and reports only `configured=true`, `length=<n>`, and `source=...` — it **never** prints, echoes, or logs the secret. Pass `--persist-env` to also persist the pointer/environment setting.
5. **Verify configuration (`status`):**
   ```bash
   python scripts/jev_adapter.py status
   ```
   Reports `configured: true/false`, `source` (`env|env_file|local_config|none`), and `default_model: jev-1.16.0` without revealing key contents.
6. **Check mode (`--dry-run` vs `--live`):** Calls default to `--dry-run` (validating payloads and cache keys locally with zero network traffic). Pass `--live` explicitly when ready to send authenticated requests to `https://api.typesafe.ai`.

---

## 8. Context Assembly & Rubric Composition

- **Scoped Context Assembly:** Feed Jev the minimal sufficient evidence view (issue contract, diff hunk, touched file role, failing receipt excerpt) — never raw full transcripts or unrelated repo dumps.
- **Anchored Rubrics:** Write unambiguous, observable criteria for `noul` / `choice` / `score` questions. Pair forced `choice` questions with a companion `noul` guard, and use meaningful option labels since question IDs are hidden from the model.
- **Logic Composition Over Raw Probabilities:** Combine Jev's calibrated probabilities with deterministic Python rules (`p_max / p_second` separation, MAD bimodal confidence, multi-chunk `max` for risk / `min` for pass, and Brier tracking in `routing_ledger.jsonl` against real outcomes).

---

## 9. Public-Safety & Hygiene Guarantees

- This contract and its implementations MUST contain **zero** private repository names, **zero** machine-local or personal filesystem paths, and **zero** embedded API keys or secrets.
- Telemetry and audit logs MUST record only opaque request digests, pinned model names, status codes, latency, and validated numeric summaries.
