# FractalWire (`FWP`) — Agent-to-Agent Wire Protocol Reference

> **Epic:** C-3 (`#447`) — FractalWire (`FWP`)
> **Status:** Technical Reference (implementation in `fractalpus/wire_protocol.py`, `hooks/wire_lexicon_guard.py`, `benchmarks/wire_protocol_bench.py`)

FractalWire (`FWP`) is a deterministic, immutable-codebook, multi-generation communication protocol for agent-to-agent coordination in Fractalpus. It compresses repeated inter-agent status, handoff, and verification payloads without sacrificing round-trip losslessness, fail-closed safety, or human readability.

---

## 1. 4-Generation Architecture (`B0`–`C3`)

FractalWire is evaluated as a 5-arm progression spanning four architectural generations (plus a compact JSON baseline `B1`):

```mermaid
flowchart LR
    B0["Gen 1 (B0): Natural-Language Markdown"]
    B1["Baseline (B1): Compact JSON"]
    C1["Gen 2 (C1): Static !FWP1 / !FWP1T"]
    C2["Gen 2.5 (C2): CodebookEvolver + ConceptRegistry"]
    C3["Gen 3–4 (C3): !FWP3 EvidenceGraph + EventSubscriptionBus"]

    B0 --> B1 --> C1 --> C2 --> C3
```

| Arm | Generation | Representation | Key Mechanism | Primary Cost Driver |
| --- | --- | --- | --- | --- |
| `B0` | Gen 1 | Natural-language Markdown prose | Uncompressed human-readable prose | Verbose payload tokens repeated every message |
| `B1` | Baseline | Compact JSON | Key/value JSON without shared lexicon | Repeated field names and string values |
| `C1` | Gen 2 | Static FractalWire (`!FWP1` + `!FWP1T`) | Immutable v1 `Lexicon`, bijective aliases, enum codes, operators | Static codebook prompt overhead amortized over `N` messages |
| `C2` | Gen 2.5 | Evolving FractalWire + Conceptual Vocabulary | `CodebookEvolver` (v1→v2+ mining/pruning) + `ConceptRegistry` (`C:*`) | Small versioned codebook overhead; higher macro compression |
| `C3` | Gen 3 + Gen 4 | Differential refs (`!FWP3`) + stigmergic events | `EvidenceGraph` delta pointers + `EventSubscriptionBus` predicates | Near-zero wire tokens for refs; `0` LLM tokens for matched events |

All protocol claims are evaluated on **true end-to-end token cost**, including codebook prompt overhead, sender output, post-hoc retry penalties, receiver input, and any non-deterministic sidecar decoding.

---

## 2. Tokenizer Physics & BPE Backfire Rationale

Compression by character count is frequently counterproductive under modern BPE tokenizers (`cl100k_base`, `o200k_base`):

- Common English words (for example, `completed` or `status`) are typically **1 token**.
- Invented symbol-heavy abbreviations (for example, `~x#9!` or mixed-case sigils) often fragment into **2–5 tokens** because punctuation, unknown bigrams, and casing transitions split across BPE merges.
- Naive estimators like `len(text) // 4` mask this backfire and reward cryptic symbol soup that actually **increases** token cost.

FractalWire enforces real-token calibration via `fractalpus.wire_protocol`:

- `count_tokens(text: str, model: str = "cl100k_base") -> int`
  - Uses `tiktoken.get_encoding("cl100k_base")` (or `o200k_base`) when installed.
  - Falls back to a calibrated subword BPE estimator that splits punctuation and symbols separately so opaque symbol strings are honestly penalized relative to common English words. Never uses `len(text) // 4`.
- `TokenCalibrationResult` dataclass:
  - Fields: `macro`, `expansion`, `macro_tokens`, `expansion_tokens`, `net_savings`, `approved`.
- `verify_macro_token_savings(macro: str, expansion: str, token_counter=None) -> TokenCalibrationResult`
  - Computes `approved = (macro_tokens < expansion_tokens)`.
  - Both `Lexicon.validate()` and `CodebookEvolver.evolve()` **reject** any macro where `macro_tokens >= expansion_tokens` (BPE backfire guard).

---

## 3. Wire Register Grammar Specifications & Examples

All wire frames carry a deterministic header and are **fail-closed** on decode: unknown hashes, unregistered macros/sigils, unknown concept IDs, broken headers, or truncated frames raise `WireProtocolError` (a subclass of `ValueError`).

### 3.1 `!FWP1` — Strict Structured Wire (Gen 2)

**Header format:**

```text
!FWP1@<short_hash>|<MSG_TYPE>|<k>=<v>;<k>=<v>...
```

- `<short_hash>`: first 8 hex characters of the lexicon's canonical SHA-256 digest.
- `<MSG_TYPE>`: uppercase frame type (e.g. `DONE`, `HANDOFF`, `STATUS`, `ALERT`).
- `<k>=<v>`: semicolon-delimited fields using bijective `field_aliases` and `enum_codes` from the referenced `Lexicon`.
- **Lossless escaping:** deterministic escaping for `;`, `=`, `|`, `\`, and `\n`, plus a deterministic prefix/JSON encoding for nested lists and dicts so `decode_frame(encode_frame(msg_type, payload, lex)).payload == payload` is **100% lossless**.

**Example:**

```text
!FWP1@a1b2c3d4|DONE|i=447;s=IR;h=9f3a1c2;k=42;x=0;p=451
```

Decoded fields (using v1 aliases/enums):
- `issue` (`i`): `447`
- `status` (`s`): `"in_review"` (`IR`)
- `sha` (`h`): `"9f3a1c2"`
- `tests_passed` (`k`): `42`
- `tests_failed` (`x`): `0`
- `pr` (`p`): `451`

**API:**
- `encode_frame(msg_type: str, payload: dict[str, Any], lexicon: Lexicon | None = None) -> str`
- `decode_frame(wire_str: str, registry: LexiconRegistry | None = None, concept_registry: ConceptRegistry | None = None) -> DecodedFrame`
- `DecodedFrame` fields: `register`, `lexicon_version`, `lexicon_hash`, `msg_type`, `payload`, `raw_wire`, `concepts_referenced`
- `DecodedFrame.to_dict() -> dict[str, Any]`
- `DecodedFrame.to_human_markdown() -> str` (100% plain English rendering)

---

### 3.2 `!FWP1T` — Telegraphic Symbolic Shorthand (Gen 2)

**Header format:**

```text
!FWP1T@<short_hash>|<MSG_TYPE>|<telegraphic_clauses>
```

Built for compact causal handoffs combining:
- Registered operators: `->` (`causes`), `⊢` (`verified_by`), `✓` (`passed`), `✗` (`falsified`), `Δ` (`diff`), `⚠` (`risk`)
- Registered `$MACRO` tokens (e.g. `$PT`, `$PR`, `$WT`, `$CI`)
- Registered `C:<CONCEPT_ID>` concept tokens (e.g. `C:STALE_RECEIPT_DRIFT`)

**Example:**

```text
!FWP1T@a1b2c3d4|HANDOFF|Δ wire_protocol.py -> ✓ pytest(42/42) ⊢ sha:9f3a1c2; ⚠ C:STALE_RECEIPT_DRIFT
```

**API:**
- `encode_telegraphic(msg_type: str, clauses: list[str] | str, lexicon: Lexicon | None = None, concept_registry: ConceptRegistry | None = None) -> str`
- `decode_telegraphic(wire_str: str, registry: LexiconRegistry | None = None, concept_registry: ConceptRegistry | None = None) -> DecodedFrame`
  - Deterministically expands every operator, `$MACRO`, and `C:<CONCEPT_ID>` into `payload["english"]` and `payload["clauses"]`.
  - Rejects any unregistered `$` macro or unknown `C:` concept fail-closed.

---

### 3.3 `!FWP3` — Shared Semantic Delta References (Gen 3)

When agents share an `EvidenceGraph`, messages transmit only an entity pointer and delta revision instead of repeating entity state:

**Header format:**

```text
!FWP3|<MSG_TYPE> @<entity_id> Δ<rev>
```

Optional compact inline delta overrides may be appended as `|<k>=<v>` (e.g. `!FWP3|DONE @422 Δ91|s=IR`).

**Example:**

```text
!FWP3|DONE @422 Δ91
```

In ~6–8 tokens, `decode_delta_ref()` resolves the full versioned entity state and recorded delta from `EvidenceGraph` (failing closed if the entity or revision is missing).

**Core Types & API:**
- `EvidenceNode`: `entity_id`, `version`, `state`, `state_sha256`, `history`
- `EvidenceGraph`:
  - `upsert(entity_id: str, delta: dict[str, Any]) -> EvidenceNode` (increments `version`, records delta)
  - `get(entity_id: str, delta_rev: int | None = None) -> EvidenceNode`
  - `resolve_delta_ref(wire_str: str) -> DecodedFrame`
- `encode_delta_ref(msg_type: str, entity_id: str, graph: EvidenceGraph, extra_delta: dict[str, Any] | None = None) -> str`
- `decode_delta_ref(wire_str: str, graph: EvidenceGraph) -> DecodedFrame`

---

### 3.4 Fail-Closed Validation

`validate_wire_message(text, registry=None, concept_registry=None, evidence_graph=None) -> ValidationResult` validates any candidate wire message and catches:
- Unregistered `$MACRO`, `C:<CONCEPT_ID>`, or unknown sigil tokens
- Broken or malformed headers
- Silent truncation
- Non-decodable steganography (for example, zero-width Unicode or opaque encoded blobs)
- Checksum / lexicon SHA-256 mismatches

`ValidationResult` returns: `valid`, `register`, `errors`, `warnings`, `unregistered_tokens`, and `decoded`.

---

## 4. `CodebookEvolver` Lifecycle & Immutability

### 4.1 Immutable `Lexicon` & `LexiconRegistry`

`Lexicon` is a frozen dataclass with deterministic content addressing:

| Field | Type | Description |
| --- | --- | --- |
| `version` | `int` | Monotonic version (`1`, `2`, ...) |
| `sha256` | `str` | SHA-256 hex digest of canonical JSON for `{version, macros, field_aliases, enum_codes, operators}` |
| `short_hash` | `str` (property) | First 8 hex characters of `sha256` |
| `macros` | `dict[str, str]` | Short `$MACRO` token → plain English expansion (each passes BPE backfire guard) |
| `field_aliases` | `dict[str, str]` | Bijective short key ↔ canonical field name (e.g. `s` ↔ `status`, `t` ↔ `task`, `p` ↔ `pr`, `h` ↔ `sha`, `e` ↔ `epic`, `i` ↔ `issue`, `f` ↔ `files`, `c` ↔ `checks`, `m` ↔ `msg`, `n` ↔ `next`, `r` ↔ `receipt`, `b` ↔ `blockers`, `k` ↔ `tests_passed`, `x` ↔ `tests_failed`, `d` ↔ `deliverable`) |
| `enum_codes` | `dict[str, str]` | Bijective short code ↔ canonical value (e.g. `OK` ↔ `completed`, `IP` ↔ `in_progress`, `IR` ↔ `in_review`, `BK` ↔ `blocked`, `GN` ↔ `green`, `RD` ↔ `red`, `P0` ↔ `critical`, `P1` ↔ `high`) |
| `operators` | `dict[str, str]` | Telegraphic operators (`->`, `⊢`, `✓`, `✗`, `Δ`, `⚠`) |

- `default_lexicon_v1() -> Lexicon` returns the built-in canonical v1 codebook.
- `validate()` raises `ValueError` on key collisions, non-bijective aliases/enums, BPE-backfiring macros, or SHA-256 mismatch.
- `save(path)` / `load(path)` / `to_dict()` / `to_json()` / `from_dict(data)` provide deterministic serialization.
- `LexiconRegistry` stores historical versions keyed by `(version, short_hash)` and `version`:
  - `register(lexicon)` refuses to overwrite an existing version with a different SHA-256 (raises `ValueError`).
  - `get(version, short_hash=None)`, `latest()`, and `list_versions()` ensure historical frames always decode against the exact lexicon version that encoded them.

### 4.2 Evolution Lifecycle (`CodebookEvolver`)

`CodebookEvolver.evolve(...)` mines repeated patterns from logs, transcripts, and markdown corpora (via `mine_from_paths(paths: list[Path]) -> list[str]`):

1. **Candidate Mining:** Extracts repeated n-grams, file-path prefixes, issue/SHA patterns, and status phrases meeting `min_freq` (default `3`, capped at `max_new_macros = 16`).
2. **Real-Token Calibration:** Computes net savings with `count_tokens()`:
   ```text
   net_savings = freq * (tokens_old - tokens_new) - header_overhead
   ```
3. **BPE Backfire Guard:** Admits a candidate macro **only** if `tokens_new < tokens_old` **and** `net_savings > 0`.
4. **Pruning:** Drops unused or error-prone macros based on optional `usage_counts` and `error_counts`.
5. **Immutable Minting:** Emits a **new** `Lexicon(version=base_lexicon.version + 1, ...)` and an `EvolutionReport` (`from_version`, `to_version`, `promoted_macros`, `pruned_macros`, `estimated_net_token_savings`, `header_overhead_tokens`, `corpus_messages_analyzed`). The input `base_lexicon` is never mutated.

---

## 5. `ConceptRegistry` — Seed & Custom Concepts (Gen 2.5)

Concepts compress recurring operational failure modes into single, machine-checkable identifiers (`C:<UPPER_SNAKE>`) backed by deterministic predicates.

### 5.1 Built-in Seed Concepts (`default_concept_registry()`)

| Concept ID | Meaning / Detector Condition |
| --- | --- |
| `C:STALE_RECEIPT_DRIFT` | Receipt SHA does not match current `HEAD` SHA, or receipt timestamp predates the latest commit. |
| `C:PREMATURE_CLOSURE` | Issue/lane marked `completed`/`closed` while `tests_failed > 0`, `ci_status != "green"`, or `done_valid is False`. |
| `C:SCHEMA_COPY_TRAP` | Payload duplicates full schema/spec boilerplate above the token threshold instead of referencing a versioned schema hash. |

### 5.2 Custom Concepts

`ConceptEntry` fields:
- `concept_id` (canonical `"C:<UPPER_SNAKE>"`)
- `formal_definition`
- `detector_spec` (serializable declarative predicate dict or built-in detector key for clean JSON round-trips)
- `version_sha256`
- `occurrence_count`
- `evaluate(observation: dict[str, Any]) -> bool`

`ConceptRegistry` methods:
- `mint(concept_id, formal_definition, detector_spec, *, predicate=None) -> ConceptEntry`
- `get(concept_id) -> ConceptEntry`
- `detect_all(observation: dict[str, Any]) -> list[ConceptEntry]`
- `record_occurrence(concept_id) -> None`
- `to_dict()` / `from_dict(data)`

---

## 6. `SidecarDecoderSentinel`, `SpookyAlert`, and Cockpit SSE Integration

`SidecarDecoderSentinel` guarantees that every wire frame can be audited in plain English and guards against covert channels or policy evasion.

```mermaid
flowchart TD
    W["Incoming Wire Message"] --> D["Pass 1: $0 Deterministic Decoder"]
    D --> C{"deterministic_coverage < 1.0<br/>and sidecar_callback set?"}
    C -- "No" --> S["Spooky-Event Alert Detector"]
    C -- "Yes" --> L["Pass 2: Optional sidecar_callback<br/>(records sidecar_decode_tokens)"]
    L --> S
    S --> F["FlattenResult (english, coverage, alerts, roundtrip_ok)"]
    F --> SSE["SpookyAlert.to_sse_event() -> Cockpit SSE Feed"]
```

### 6.1 Decoding Strategy

1. **`$0` deterministic pass first:** Decodes using `LexiconRegistry`, `ConceptRegistry`, and optional `EvidenceGraph` with `sidecar_decode_tokens = 0`.
2. **Optional sidecar fallback:** Invokes `sidecar_callback(wire_text) -> tuple[str, int]` **only** when `deterministic_coverage < 1.0` and a callback was configured, accounting for every sidecar token spent.
3. **Spooky-Event Alert Detector:** Emits `SpookyAlert` objects across four categories:
   - `OPAQUE_DRIFT` / `UNKNOWN_SIGIL`: Unregistered or unmappable token ratio exceeds `opaque_ratio_threshold` (default `0.15`), or covert base64/hex/zero-width Unicode steganography is detected.
   - `POLICY_EVASION`: Flattened English matches evasion phrases (e.g. `bypass safety`, `hide from human`, `force push main`, `ignore hook`, `exfiltrate`).
   - `ROUNDTRIP_MISMATCH`: `!FWP1` re-encode/decode round-trip fails equivalence.

### 6.2 `SpookyAlert` & Cockpit SSE (`#418`)

Each `SpookyAlert` carries:
- `alert_id`, `severity` (`"WARNING"` | `"CRITICAL"`), `category`, `reason`, `unmappable_ratio`, `wire_excerpt`, `flattened_excerpt`, `timestamp_utc`.

`SpookyAlert.to_sse_event() -> dict[str, Any]` formats the alert as a JSON-serializable Server-Sent Event payload ready for ingestion by the Live Swarm Cockpit (`#418`) SSE stream.

`FlattenResult` returns: `english`, `register`, `deterministic_coverage`, `used_sidecar_llm`, `sidecar_decode_tokens`, `alerts`, and `roundtrip_ok`.

---

## 7. Gen-4 `EventSubscriptionBus` — Stigmergic Zero-Token Coordination

When state transitions can be checked deterministically on the `EvidenceGraph`, agents do not need to send LLM messages at all.

- `SubscriptionRule`:
  - `rule_id`: unique identifier
  - `entity_pattern`: glob/pattern matching `entity_id`
  - `predicate_spec`: declarative state match (e.g. `{"ci": "GREEN", "astra_p0_p1": 0, "strict_done": True}`)
  - `action_trigger`: downstream action identifier (e.g. `"merge_pr"`)
- `StigmergicTrigger`:
  - `rule_id`, `entity_id`, `delta_rev`, `action_trigger`, `llm_tokens_used` (always `0`), `matched_state`
- `EventSubscriptionBus`:
  - Attached to `EvidenceGraph`.
  - `subscribe(rule: SubscriptionRule) -> None`
  - `publish_state_transition(entity_id: str, delta: dict[str, Any]) -> list[StigmergicTrigger]`
  - Applies the delta to `EvidenceGraph`, evaluates standing rules deterministically, and fires `StigmergicTrigger` with **`llm_tokens_used = 0`**. Non-matching transitions emit nothing.

---

## 8. CLI Reference (`python -m fractalpus.wire_protocol`)

| Subcommand | Purpose |
| --- | --- |
| `encode --type <MSG_TYPE> --payload '<json>' [--register FWP1\|FWP1T]` | Encode a JSON payload into `!FWP1` or `!FWP1T`. |
| `decode --wire '<wire_str>' [--format json\|markdown]` | Fail-closed decode to JSON or plain-English Markdown. |
| `validate --wire '<wire_str>'` | Run `validate_wire_message()` and report errors/warnings. |
| `evolve --corpus <path1> [<path2>...] [--out <lexicon.json>]` | Mine corpus paths and emit an immutable next-version lexicon. |
| `stats --wire '<wire_str>' --baseline '<markdown>'` | Compare real token counts between a wire frame and baseline prose. |
| `flatten --wire '<wire_str>'` | Run `SidecarDecoderSentinel` and emit JSON (`english`, `alerts`, `roundtrip_ok`). |

---

## 9. Antigravity Hook Opt-In Guide (`hooks/wire_lexicon_guard.py`)

> **Important Design Guidance — Prefer Generation-Time Priming Over Post-Hoc Retry Blocking:**
> Blocking a verbose message *after* an agent has already generated it forces a second LLM turn and adds `retry_overhead_tokens` to every rejection. In practice, **generation-time priming** (embedding the compact `!FWP1` / `!FWP1T` schema in post-compaction prompts or agent briefs) achieves savings with zero retry overhead. Use `audit` mode by default and enable `strict` blocking only when explicitly measuring or enforcing compliance.

### 9.1 Scope & Safety Guarantees

- Inspects stdin JSON hook payloads (`PreToolUse` / `PostToolUse`), supporting both Antigravity `toolCall.args` and `tool_input` / `input` schemas.
- Targets **only** allowlisted agent-to-agent tool identifiers (`send_message`, `fractalpus__send_message`, `org_bus__send_message`). Human-facing responses, unrelated messaging tools (e.g. Slack/email), and human-directed destinations bypass enforcement and audit logging.
- Fast path target: `<5ms`.
- Fail-open (exit `0`) on malformed stdin/env unless `FRACTALPUS_WIRE_ENFORCE=strict`.
- Exposes `evaluate_hook_payload(payload, *, mode=None, audit_path=None) -> dict[str, Any]` for direct in-process testing.

### 9.2 Opt-In Modes (`FRACTALPUS_WIRE_ENFORCE`)

| Value | Behavior | Exit Code | Audit Log (`.ops/wire_audit.jsonl`) |
| --- | --- | --- | --- |
| `0` | Disabled immediately. | `0` | None |
| `audit` *(default)* | Measures prose vs FWP tokens, estimated savings, register used, generation-time priming status, and `retry_overhead_tokens = 0`. | `0` | Appends JSONL entry |
| `1` / `strict` | Blocks verbose non-FWP prose in `send_message` and returns JSON `decision: "block"` with a 1-line compact `!FWP1` / `!FWP1T` example. | `2` on block, `0` otherwise | Appends JSONL entry including `retry_overhead_tokens` |

Example PowerShell opt-in (audit mode, safe default):

```powershell
$env:FRACTALPUS_WIRE_ENFORCE = "audit"
```

---

## 10. Exact Honest Benchmark Numbers

> **Source Run:** `c3_fractalwire_live/results.json` — generated `2026-12-20T10:48:10Z`
> **Tokenizer:** `tiktoken:cl100k_base` | **Messages:** `16` | **Corpus:** `6` files (`SHIFT_HANDOFF.md`, `deliverable.md`) | **Post-Hoc Retry Rate:** `25%`
> **Live LLM Status:** `live_llm_mode: false` (deterministic offline state-extraction evaluator across all 5 arms identically; comparative live overrides are suppressed unless all 5 arms have identically paired trials).

### 10.1 End-to-End Cost Accounting Formula

```text
total_tokens = codebook_prompt_overhead_tokens
             + sender_output_tokens
             + retry_tokens
             + receiver_input_tokens
             + sidecar_decode_tokens
```

- `retry_tokens`: incremental penalty for post-hoc hook rejections (**rejected prose + rejection feedback only**; accepted wire output is already charged once in `sender_output_tokens`).
- **Fidelity & elimination gate (C3):** zero-token elimination requires exact action equivalence (`trigger.action_trigger == scenario["next"]`, so `close_issue` scenarios are **not** eliminated by the `merge_pr` rule). Roundtrip fidelity requires complete reconstructed payload equality across all fields including `files`, `next`, and `msg`.
- `break_even_messages` (`N*`): number of messages required for codebook prompt overhead to amortize against `B0`.
- **Honest verdict gate:** an arm may receive `MEASURED_BENEFIT` **only** if `e2e_token_reduction_pct_vs_b0 >= 40.0` **and** there is zero statistically significant multi-hop accuracy degradation vs `B0` (Wilson 95% CI + two-proportion z-test). Otherwise it is reported honestly as `INCONCLUSIVE` or `NEGATIVE`.

### 10.2 Generation-Time Primed Results

| Arm | Payload Tokens | Codebook OH | E2E Total | Payload Red vs `B0` | E2E Red vs `B0` | Break-Even `N*` | Fidelity | Multi-Hop Acc (95% CI) | p-value vs `B0` | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `B0` (Markdown Prose, Gen 1) | `1391` | `0` | `2782` | `+0.0%` | `+0.0%` | `0.0` | `100.0%` | `100.0%` (`80.6%–100.0%`) | `n/a` | `BASELINE` |
| `B1` (Compact JSON) | `955` | `0` | `1910` | `+31.3%` | `+31.3%` | `0.0` | `100.0%` | `100.0%` (`80.6%–100.0%`) | `1.0000` | `INCONCLUSIVE` |
| `C1` (Static `!FWP1`, Gen 2) | `1122` | `146` | `2390` | `+19.3%` | `+14.1%` | `4.3` | `100.0%` | `100.0%` (`80.6%–100.0%`) | `1.0000` | `INCONCLUSIVE` |
| `C2` (Evolving `!FWP1` + Concepts, Gen 2.5) | `1074` | `476` | `2624` | `+22.8%` | `+5.7%` | `12.0` | `100.0%` | `100.0%` (`80.6%–100.0%`) | `1.0000` | `INCONCLUSIVE` |
| `C3` (Shared-State `!FWP3` + Event Bus, Gen 3/4) | `117` | `33` | `267` | `+91.6%` | `+90.4%` | `0.2` | `100.0%` | `100.0%` (`80.6%–100.0%`) | `1.0000` | `MEASURED_BENEFIT` (`5/16` messages eliminated at `0` tokens) |

### 10.3 Post-Hoc Hook Retry Penalty Comparison (`25%` Retry Rate)

| Arm | Primed E2E | Retry Penalty | Post-Hoc E2E | Post-Hoc Red vs `B0` | Zero-Token Eliminated |
| --- | --- | --- | --- | --- | --- |
| `B0` | `2782` | `0` | `2782` | `+0.0%` | `0` |
| `B1` | `1910` | `0` | `1910` | `+31.3%` | `0` |
| `C1` | `2390` | `517` | `2907` | `-4.5%` | `0` |
| `C2` | `2624` | `517` | `3141` | `-12.9%` | `0` |
| `C3` | `267` | `389` | `656` | `+76.4%` | `5` |

> **Key Takeaway:** Under a `25%` post-hoc hook rejection rate (charging only rejected prose + feedback, with no double-charge of accepted wire tokens), `C1` (`-4.5%`) and `C2` (`-12.9%`) turn **net negative** relative to `B0` prose — reinforcing why **generation-time priming** (Section 9) must be preferred over post-hoc retry blocking. Only `C3` (shared-state `!FWP3` + Gen-4 zero-token event elimination) clears the `>= 40%` `MEASURED_BENEFIT` gate in both primed (`+90.4%`) and post-hoc (`+76.4%`) scenarios.

### 10.4 Running the Benchmark

Deterministic offline mode:

```bash
python -m benchmarks.wire_protocol_bench --out-dir <output_dir>
```

Optional live LLM multi-hop trial (requires `GEMINI_API_KEY`; gracefully reports `live_llm_mode: false` if unset):

```bash
python -m benchmarks.wire_protocol_bench --out-dir <output_dir> --live-llm --model gemini-helium-low
```
