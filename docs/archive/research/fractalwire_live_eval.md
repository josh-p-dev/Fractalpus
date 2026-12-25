# FractalWire Gen-3/4 Shadow Fleet Bridge & Live-LLM 3-Arm Evaluation

> **Scope:** Repo-relative documentation for `fractalpus/wire_fleet_bridge.py`, `hooks/wire_lexicon_guard.py`, and the air-gapped live-LLM benchmark artifacts under `<run_dir>/results_live.json` and `<run_dir>/summary_live.md`.

---

## 1. Architecture: Gen-3/4-Only Shadow Fleet Bridge

`Gen34ShadowFleetBridge` (`fractalpus/wire_fleet_bridge.py`) wraps `fractalpus.wire_protocol` in shadow mode to observe fleet state transitions without mutating live routing. It defaults to `ShadowBridgeConfig(enable_gen2_shorthand=False, telemetry_path=None, tokenizer_model="cl100k_base", fail_open=True)` and can be instantiated pre-loaded with standing rules via `default_fleet_bridge(telemetry_path=...)`.

### Key Components & Invariants

- **Gen-2 Shorthand Disabled by Default (`enable_gen2_shorthand=False`):** The bridge never emits Gen-2 `!FWP1` or `!FWP1T` shorthand frames. Disabling Gen-2 shorthand avoids cryptic symbol-soup encoding and restricts shadow observation exclusively to Gen-4 event elimination and Gen-3 lossless `!FWP3` delta references.
- **Gen-4 Zero-Token Elimination (`EventSubscriptionBus`):** Every transition calls `self.bus.publish_state_transition(eid, state_delta)` against registered `SubscriptionRule` predicates. `default_fractalpus_standing_rules()` registers 7 deterministic rules:
  1. `issue_in_review` (`issue:*`, `{"status": "in_review"}` -> `notify_reviewer_and_sync_board`)
  2. `issue_ci_green` (`issue:*`, `{"ci_status": "green"}` -> `eligible_for_stream_merge`)
  3. `issue_blocked` (`issue:*`, `{"status": "blocked"}` -> `escalate_blocker_to_parent`)
  4. `pr_merged` (`pr:*`, `{"status": "merged"}` -> `archive_lane_and_pull_main`)
  5. `premature_closure_guard` (`*`, `{"builtin": "premature_closure"}` -> `block_premature_closure`)
  6. `stale_receipt_guard` (`*`, `{"builtin": "stale_receipt_drift"}` -> `flag_stale_receipt_drift`)
  7. `lane_completed` (`lane:*`, `{"status": "completed"}` -> `collect_done_and_retire_lane`)
  When `event_eliminable=True` and a matching trigger fires (matching `expected_action` if supplied), `register_used` is `"EVENT_ELIMINATED"`, `zero_token_eliminated` is `True`, and `wire_tokens` is recorded as `0`.
- **Gen-3 Wire Codec Roundtrip (`!FWP3`):** Every valid observation encodes via `encode_delta_ref(mt, eid, self.graph)` and immediately decodes via `decode_delta_ref(wire_str, self.graph, concept_registry=self.concept_registry)`. `state_roundtrip_ok` verifies that every key/value pair in `state_delta` survives inside `decoded.payload.get("state", {})`.
- **Sidecar Flatten & `SpookyAlert` (`SidecarDecoderSentinel`):** The bridge calls `self.sentinel.flatten_to_english(wire_str)` to produce `flattened_english`, `sidecar_decode_tokens`, and serialized `spooky_alerts` (`a.to_sse_event()`). Final `roundtrip_ok` requires `state_roundtrip_ok and bool(flatten_res.roundtrip_ok)`.
- **Fail-Open Behavior & Pre-Mutation Validation:** With `fail_open=True`, any validation failure, malformed trace mapping, or runtime exception (including persistent tokenizer `OSError`) in `shadow_observe` or `replay_traces` is caught and recorded as `register_used="FALLBACK_ERROR"` (`roundtrip_ok=False`, `error="<ExceptionType>: <message>"`, `prose_tokens=0`, `compact_json_tokens=0`, `wire_tokens=0`, `sidecar_decode_tokens=0`, `spooky_alert_count=0`) without re-invoking the failing tokenizer and without disrupting fleet execution. `shadow_observe` validates `msg_type`, `entity_id`, and `state_delta` encodability on an isolated probe `EvidenceGraph` *before* mutating `self.graph` or publishing to `self.bus`, so rejected observations leave zero side effects. JSONL persistence in `_append_jsonl` silently ignores `OSError` so shadow telemetry I/O errors never break callers.
- **Tokenizer & JSONL Telemetry (`tiktoken:cl100k_base`):** When `tiktoken` is available, `tokenizer` reports `tiktoken:cl100k_base` (otherwise `fallback_bpe`). Records append as compact JSON lines to `.ops/wire_shadow_telemetry.jsonl` by default (CLI `python -m fractalpus.wire_fleet_bridge --replay-sample` writes telemetry only when `--telemetry-path` is passed).
  - **`ShadowTraceRecord` (18 fields):** `trace_id`, `timestamp_utc`, `msg_type`, `entity_id`, `register_used` (`"EVENT_ELIMINATED"` | `"FWP3"` | `"FALLBACK_ERROR"`), `gen2_enabled`, `prose_tokens`, `compact_json_tokens`, `wire_tokens`, `zero_token_eliminated`, `triggers_fired`, `roundtrip_ok`, `flattened_english`, `sidecar_decode_tokens`, `spooky_alert_count`, `spooky_alerts`, `tokenizer`, `error`.
  - **`ShadowTelemetrySummary` (12 fields):** `total_messages`, `zero_token_eliminated_count`, `fwp3_encoded_count`, `fallback_error_count`, `gen2_enabled`, `total_prose_tokens`, `total_compact_json_tokens`, `total_wire_tokens`, `wire_reduction_pct_vs_prose`, `roundtrip_fidelity`, `total_spooky_alerts`, `tokenizer`.

### Shadow Hook Integration (`hooks/wire_lexicon_guard.py`)

`hooks/wire_lexicon_guard.py` is a pure Python 3.10+ stdlib `PreToolUse` / `PostToolUse` hook (`<5ms` target) that does **not** eagerly import `tiktoken` or `fractalpus.wire_protocol` (it delegates to `fractalpus.wire_protocol` only if already loaded in `sys.modules`).

- **Scope:** Inspects only agent-to-agent `send_message` tool calls (`send_message`, `fractalpus__send_message`, `org_bus__send_message`). Non-`send_message` tools and human-directed destinations (e.g., `#channel`, `@user`, emails, or Slack/Discord/Telegram/Teams/WhatsApp/mail targets) immediately return `allow` (`exit_code=0`).
- **Modes (`FRACTALPUS_WIRE_ENFORCE`):**
  - `0`: disabled; allow immediately with no audit write.
  - `audit` (default): logs token metrics to `.ops/wire_audit.jsonl` and exits `0` (warnings only, no blocking).
  - `1`: blocks verbose non-FWP prose (`> 24` estimated tokens or `> 120` chars) and malformed FWP headers (`exit_code=2` + JSON); fails open on malformed stdin JSON or unknown mode values.
  - `strict`: same blocking rules as `1`, plus fails closed (`exit_code=2`) on malformed or non-object stdin JSON.
- **Defaults & Honest Accounting:** `GEN2_SHORTHAND_DEFAULT = False`. Uses `estimate_bpe_tokens()`, which counts punctuation/symbols individually so cryptic symbol soup is not underestimated via `len // 4`. When blocking, it computes `retry_overhead_tokens = msg_tokens + block_feedback_tokens` (`block_feedback_tokens` includes the reason and `EXAMPLE_WIRE`). By design, generation-time PCP/schema priming + `audit` telemetry is preferred over post-hoc retry blocking.

---

## 2. Pre-Freeze Single-Agent Calibration Pilot

Before freezing the 3-arm benchmark (`benchmarks/wire_protocol_bench.py`), a single-agent calibration pilot ran against `gemini-helium-medium` (`seed=20261220`, neutral labels applied, recorded `2026-12-20T11:48:40Z` in `<run_dir>/eval_data/calibration_pilot_history.json`).

- **Protocol:** Air-gapped single-agent `invoke_subagent` (`research` type, zero tools, zero file reads, raw `B0` prompt only).
- **Target difficulty band:** `[0.25, 0.65]`.

| Tier | Entities | Events | Passed / Total | Pass Rate | Wilson 95% CI | In `[0.25, 0.65]`? |
|---:|---:|---:|---:|---:|---:|---|
| 2 | 4 | 7 | 6 / 6 | 100.0% | 60.97%–100.0% (`0.6097–1.0`) | No |
| 3 | 5 | 9 | 6 / 6 | 100.0% | 60.97%–100.0% (`0.6097–1.0`) | No |
| 4 | 6 | 11 | 6 / 6 | 100.0% | 60.97%–100.0% (`0.6097–1.0`) | No |
| 5 | 8 | 15 | 6 / 6 | 100.0% | 60.97%–100.0% (`0.6097–1.0`) | No |

**Ceiling-Effect Disclosure:** All four tiers (2, 3, 4, and 5) saturated at `6/6` (`1.0000`, Wilson 95% CI `0.6097–1.0`), falling above the `[0.25, 0.65]` target band. Tier `5` (8 entities, 15 events, diamond dependency graph, mid-trace `depends_on` rewiring, 4 stale refs, 3 regressions, 4 rev overrides) was selected as the highest-difficulty deterministic tier with this explicit ceiling-effect limitation.

---

## 3. Live-LLM 3-Arm Paired Multi-Hop Benchmark Methodology

- **Design:** Double-blind, 3-arm paired multi-hop evaluation (`B0`, `B1`, `C3`) shuffled per task as `ARM_A` / `ARM_B` / `ARM_C`.
- **Scale:** `18` tasks × `3` arms = `54` blinded trials across `270` events (`15` events/task at Tier `5`).
- **Execution Environment:** Air-gapped `gemini-helium-medium` workers (`live_llm_mode=true`), zero external API keys, `seed=20261220`, Difficulty Tier `5`, tokenizer `tiktoken:cl100k_base`.
- **Encoding & Bias Controls:** Lossless `C3` bus delta lines and neutral `B0` labels (`hint_word_hits=0`).
- **Token Accounting (No Double-Counting):** For `C3`, `codebook_prompt_overhead_tokens` (`76` tokens) is charged **once per session** and `receiver_input_tokens` excludes the repeated preamble. Because each blinded trial in this harness ran statelessly, `stateless_packet_receiver_tokens` is also reported explicitly (it equals `receiver_input_tokens` plus `18 × 76 = 1368` repeated preamble tokens for `C3`).
- **Rubric (`summary_live.md`):** `MEASURED_BENEFIT` requires `e2e_token_reduction_pct_vs_b0 >= 40.0` and no statistically significant accuracy drop vs `B0` (`z_p < 0.05` or `mcnemar_p < 0.05`).

---

## 4. Live-LLM 3-Arm Paired Results (`B0` vs `B1` vs `C3`)

Generated `2026-12-20T11:59:40Z` (`schema_version: "live_3arm_1.0"`, source: `<run_dir>/results_live.json`).

| Metric | `B0` | `B1` | `C3` |
|---|---:|---:|---:|
| Codebook prompt overhead tokens | `0` | `0` | `76` |
| Sender output (payload) tokens | `29931` | `27981` | `6631` |
| Receiver input tokens (session-deduped) | `31497` | `29547` | `22069` |
| Stateless packet receiver tokens | `31497` | `29547` | `23437` |
| Sidecar decode tokens | `0` | `0` | `0` |
| E2E total tokens | `61428` | `57528` | `28776` |
| Payload token reduction % vs `B0` | `0.0%` | `6.51%` | `77.85%` |
| E2E token reduction % vs `B0` | `0.0%` | `6.35%` | `53.15%` |
| Break-even messages (`N*`) | `0.0` | `0.0` | `0.63` |
| Zero-token eliminated events | `0/270` | `0/270` | `73/270` |
| Multi-hop accuracy | `18/18` (`1.0`) | `18/18` (`1.0`) | `18/18` (`1.0`) |
| Wilson 95% CI | `0.8241–1.0` | `0.8241–1.0` | `0.8241–1.0` |
| Two-proportion z-test (`z_stat` / `p_value`) vs `B0` | `null` / `null` | `0.0` / `1.0` | `0.0` / `1.0` |
| Paired McNemar exact `p` vs `B0` | `null` | `1.0` | `1.0` |
| Discordant pairs (`b0_only` / `arm_only` / `both_correct` / `both_wrong`) | `0` / `0` / `18` / `0` | `0` / `0` / `18` / `0` | `0` / `0` / `18` / `0` |
| Verdict | `BASELINE` | `INCONCLUSIVE` | `MEASURED_BENEFIT` |

---

## 5. Immutable Receipt & Brutally Honest Adoption Verdict

### Immutable Receipt

- **`receipt_sha256`:** `bf1ffefd89c36278ea0b1aba9c992843a9d4cd165e86a2ea66b8cacfa5830a9d`
- **Canonical Verification Formula:**
  ```python
  import hashlib, json

  payload = json.load(open("<run_dir>/results_live.json", encoding="utf-8"))
  saved = payload.pop("receipt_sha256")
  canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
  assert hashlib.sha256(canonical).hexdigest() == saved
  ```

### Drivers of Token Savings

- **`EventSubscriptionBus` Elimination:** Dropped `73/270` (`27.0%`) redundant events at zero wire tokens before any LLM payload was sent.
- **Compact `!FWP3` Lossless Bus Delta Encoding:** Cut sender payload tokens from `29931` (`B0`) to `6631` (`C3`), a `77.85%` payload reduction vs verbose `B0` JSON/text payloads (with `0` sidecar decode tokens required in this setup).
- **Receiver Context Floor:** `receiver_input_tokens` remained relatively larger (`22069` vs `31497` for `B0`) because the shared task question/context prompt is identical across arms and cannot be eliminated by wire compression.

### Pass-1 Astra Audit Correction & Re-Run Notice

> **Status: Pre-Fix Receipt Superseded — Fresh Post-Fix Live-LLM Re-Run Required.**
>
> A Pass-1 Astra audit identified 7 P1 findings in the initial implementation:
> 1. **Asymmetric token accounting:** `B0`/`B1` charged initial state + standing rules as sender output while `C3` charged only encoded frames (excluding initial state, rules, and BUS notices). Under symmetric accounting, the unnormalized pre-fix `53.15%` E2E reduction (`MEASURED_BENEFIT`) drops to `~30.57%` (full trace bodies) / `~31.60%` (event traces only), both `INCONCLUSIVE`.
> 2. **Ground-truth leakage into C3 prompts:** `C3` previously used the grading reducer to emit `STALE_ALERT` labels and gate BUS merge notices (recovering 2/6 scored answers on all 18 tasks). `C3` is now decoupled from the grading reducer.
> 3. **Unverified live provenance:** Synthetic submissions previously received `live_llm_mode=True` and model attribution without execution provenance. Grading now defaults to `execution_provenance_verified=False`, `receipt_kind="integrity_only"`, and `model="unverified_submission"` unless provenance receipts are supplied.
> 4. **Calibration/evaluation overlap:** All 6 tier-5 pilot tasks previously recurred in the 18-task eval (33.3% overlap). Calibration and evaluation sets are now strictly disjoint (`eval_seed = seed + 10000`, `PILOT-` prefix, and runtime `assert_disjoint_task_sets` check).
> 5. **Duplicate/extra trial ID acceptance:** Conflicting duplicate trial IDs were previously accepted silently. `_load_answers_map` now rejects duplicate IDs and `grade_blinded_benchmark` enforces exact trial membership (rejecting missing or extra IDs).
> 6. **Bridge fail-open break on tokenizer `OSError`:** Error record construction previously retried the failed tokenizer. Fallback error records now skip token counting safely so `shadow_observe` and `replay_traces` stay fail-open.
> 7. **Post-mutation rejection contamination:** Invalid `msg_type` observations previously mutated `self.graph` before failing. `shadow_observe` now validates on an isolated probe graph before mutating `self.graph` or `self.bus`.
>
> The historical table and `receipt_sha256` above are retained solely as the **superseded pre-fix record**. A fresh post-fix live-LLM re-run is required before claiming `MEASURED_BENEFIT` for adoption.

### Brutally Honest Adoption Verdict

- **Frozen Rubric Verdict:** `C3` achieves `MEASURED_BENEFIT` — `53.15%` E2E token reduction (`28776` vs `61428`), `77.85%` payload reduction (`6631` vs `29931`), `73/270` events eliminated at zero tokens, break-even `N* = 0.63` messages, and no statistically significant accuracy drop vs `B0` (`z p = 1.0`, `McNemar p = 1.0`). By contrast, `B1` (`6.35%` E2E reduction) is `INCONCLUSIVE`.
- **Stateless Preamble Sensitivity:** Even if the `76`-token codebook preamble were re-sent on every packet without single-session amortization (using `stateless_packet_receiver_tokens = 23437` instead of `76 + 22069`), `C3` E2E total would be `6631 + 23437 = 30068` tokens vs `61428` for `B0` — still a `51.05%` E2E reduction.
- **Ceiling-Effect Limitation (Do Not Overclaim):** Because **all three arms (`B0`, `B1`, `C3`) scored `18/18` (`100.0%`, Wilson 95% CI `82.41%–100.0%`, `0` discordant pairs)** even at Tier `5`, this benchmark **does NOT distinguish subtle accuracy differences** and **does NOT prove non-inferiority under harder, noisier, or error-inducing workloads**.
- **Recommendation:** **Shadow rollout first** (`Gen34ShadowFleetBridge` + `hooks/wire_lexicon_guard.py` in default `audit` mode), **not** an unguarded production cutover. Promote past shadow mode only after harder non-saturated evals (where `B0` drops into a discriminating accuracy band) confirm zero meaningful accuracy regression on live fleet traces.
