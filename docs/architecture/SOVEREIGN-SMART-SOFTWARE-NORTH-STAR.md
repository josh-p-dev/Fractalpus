# Sovereign Smart Software — North Star Architecture Specification

> **Motto:** *"Through the work, it grows."*
> **Scope:** Rev 65 (Yin-Yang 4-System Cognitive Stack) + Rev 66 (Thinking With Portals & Auto-Composer) + Rev 67 (Sovereign Portable Organism, Post-Agent Ephemeral Specialized Micro-Minds & Squads, and Dual-Native Blood+Mojo Compute Substrate).

---

## 1. Executive Thesis

Fractalpus is not a chat-wrapper around a single IDE harness. It is a **Sovereign Portable Organism**: **Smart Software** that happens to embed **ephemeral, hyper-specialized micro-minds** inside deterministic, effect-safe execution loops.

- **L0/L1 Executive Freedom (Frontier Subsidy Arbitrage):** The executive strategy seat plugs into whichever frontier harness offers the strongest subsidized model that week (Antigravity Carbon High, future Neon 2 XHigh, Codex CLI, Claude Code, or Sovereign Standalone CLI) through `ExecutiveHarnessAdapter` and the shared `.ops/` Sovereign Bus.
- **Unbounded Execution Beneath the Harness:** Thousands of concurrent, zero-history OpenRouter `deepseek/deepseek-v4.1-flash-1214` micro-minds, hosted `jev-1.16.0` System-1 judgments, and bare-metal Blood S0 kernels execute **completely outside any IDE harness**.
- **Post-Agent Compounding:** Instead of long-lived conversational agents that rot as context accumulates, durable Smart Software processes instantiate **1..5-turn ephemeral minds**, validate typed JSON outputs in S0, dissolve the mind immediately (`dissolved=True`), and fold extracted lessons back into evolving **Individual Cartridges**, **Squad Topologies**, and deterministic S0 SmartScripts.

---

## 2. The 4-System Yin-Yang Cognitive Stack

> *"Deterministic, for the sake of determinism, when a tool would benefit from intelligence is insanity. It's not either or, it's both, in the right places, empowering the other, the yin and the yang."*

| Layer | Engine | Latency & Unit Economics | Core Responsibilities |
| :--- | :--- | :--- | :--- |
| **System 0 (Blood / Native)** | `fractalpus-native` (Blood `v0.0.23`, 3-OS bare-metal Win32/Linux/macOS today) + `fractalpus-mojo` (SIMD/GPU C-ABI blueprint for Linux/macOS/WSL2) | **`$0`**, **`<5 ms`** | Safety rails, policy firewalls, file locks, schema validation, SHA-256 receipts, secret/path egress redaction, exact counting, process orchestration. |
| **System 1 (Hosted Jev)** | Hosted `jev-1.16.0` API (`api.typesafe.ai`) | **`$0.021/1M` promo** (`$0.042/1M` std), **`$0` output**, **`<180 ms`** | Calibrated `noul` / `choice` / `score` / `box` gut checks, gear routing, drift detection, claim-vs-receipt sniff tests, three-outcome gates (`act` / `escalate` / `hold`). |
| **System 2 (Embedded LLM)** | OpenRouter `deepseek/deepseek-v4.1-flash-1214` (`1M` ctx, 59+ endpoints, parallel tool calling, `:nitro` / `:batch` / `:tee`) | **`$0.02/1M` listed in**, **`$0.10/1M` out**, **`~$0.0068/1M` effective cached** | Embedded directly inside Smart Software & SmartScripts outside any IDE harness: investigative code reading, semantic log compression, humanization, micro-mind fan-out, trace distillation. |
| **System 2 (Executive L0/L1)** | Interchangeable Frontier Seat via `ExecutiveHarnessAdapter` (Antigravity, future Neon 2 XHigh, Codex CLI, Claude Code, Sovereign CLI) | Subsidized frontier subscription windows (scarce, high-leverage) | Portfolio strategy, novel cross-subsystem architecture, founder alignment, and high-consequence governance — fed clean semantic digests rather than raw log dumps. |

---

## 3. Frontier Subsidy Arbitrage & Portable Harness Escape

IDE harnesses and frontier subscriptions shift rapidly. Coupling an engineering organism to one vendor's chat UI creates structural lock-in and wastes scarce frontier quota on repetitive leaf work.

Fractalpus solves this with a strict boundary in `fractalpus/sovereign/harness_adapter.py`:

```mermaid
flowchart TD
    L0["Interchangeable Frontier L0/L1 Seat<br/>(Antigravity | Neon 2 | Codex CLI | Claude Code | Sovereign CLI)"]
    Adapter["ExecutiveHarnessAdapter<br/>(detect_active_harness + normalized dispatch/MCP/hooks)"]
    Bus[".ops/ Sovereign Bus<br/>(MISSION.json, CURRENT.md, process_telemetry.jsonl)"]
    Runner["AutonomicProcessRunner & SmartScripts<br/>(100% Standalone Outside Any IDE Harness)"]
    S0["System 0: Blood Native ($0, <5ms)"]
    S1["System 1: Hosted Jev 1.16.0 ($0.021/1M promo, $0 out)"]
    S2["System 2: Concurrent OpenRouter DeepSeek V4.1-1214 Ephemeral Micro-Minds"]

    L0 --> Adapter
    Adapter --> Bus
    Bus --> Runner
    Runner --> S0
    Runner --> S1
    Runner --> S2
```

### Portability Guarantees
1. **Zero-Change Swappability:** Swapping L0/L1 between `AntigravityHarnessAdapter`, `CodexCliHarnessAdapter`, `ClaudeCodeHarnessAdapter`, and `SovereignStandaloneAdapter` (via `FRACTALPUS_EXECUTIVE_HARNESS` or auto-detection) requires **zero changes** to SmartScripts, Blood crates, `IndividualCartridge` definitions, or `SquadTopology` processes.
2. **Canonical `.ops/` Handoff:** Every adapter reads the exact same `.ops/MISSION.json` and `.ops/CURRENT.md` into a normalized `MissionHandoffPacket`.
3. **Unified MCP & Hook Contracts:** Each adapter emits normalized `McpRegistrationSpec` and `HookInstallSpec` descriptors pointing back to `fractalpus mcp serve` and `fractalpus-native hooks`.
4. **Standalone Escape:** Even with zero IDE installed, `SovereignStandaloneAdapter` + `AutonomicProcessRunner` runs full multi-stage ephemeral squads directly over OpenRouter.

---

## 4. The Post-Agent Paradigm: Smart Software With Ephemeral Micro-Minds

### Why Long-Lived Chat Agents Rot
- **Attentional Dilution:** Every tool output, failed grep, and retry stays in the transcript, degrading reasoning accuracy on turn 30 compared to turn 1.
- **Quadratic Token Drag:** Re-sending 100k+ tokens of stale conversation history for a simple verification check burns money and latency.
- **Role Bleed:** A single long-lived agent asked to investigate, architect, implement, and critique itself inevitably rationalizes its own mistakes.

### Ephemeral Specialized Micro-Minds (`1..5` Turns -> Dissolve)
Implemented in `fractalpus/sovereign/ephemeral_mind.py`:
1. **Immutable `IndividualCartridge`:** Defines `cartridge_id`, `specialty`, `system_prompt`, strict `allowed_tools` allowlist, `reasoning_effort`, `routing_mode` (`standard` | `fast` | `batch` | `tee`), `evolved_scars`, and `version`.
2. **Zero-History Instantiation:** `run_ephemeral_mind()` builds a fresh `messages` list containing only the rendered cartridge prompt, the caller's surgical `context_slice`, and `task_input`. Parent transcripts are **never** inherited.
3. **Bounded Parallel Tool Calling + Pre-Egress Redaction:** Multiple `tool_calls` emitted in one turn execute concurrently over allowlisted S0 callables, with `redact_egress_text()` scrubbing API keys, tokens, `.env` secrets, and user-home paths before any HTTP egress.
4. **S0 Typed Schema Validation & Immediate Dissolution:** Output is deterministically validated against `output_schema` in S0, lessons are extracted, local `messages` are cleared in `finally:`, and an immutable `EphemeralMindReceipt(dissolved=True)` is emitted.

### Multi-Stage Squad Topologies & Adaptive Concurrency
Implemented in `fractalpus/sovereign/squad_process.py`:
- **Structured Multi-Stage Handoff:** A `SquadTopology` composes `SquadMemberSlot` stages (e.g. Stage 0: `N` parallel Specialist Investigators -> Stage 1: 1 Ephemeral Synthesizer -> Stage 2: 1 Ephemeral Skeptic/Verifier). Downstream stages receive clean structured `stage_outputs`, never raw upstream chat logs.
- **Zero Arbitrary `HARD_CAP_*` Limits:** `compute_adaptive_concurrency()` scales `ThreadPoolExecutor` concurrency dynamically from host logical CPUs, available system RAM, and live HTTP `429 Retry-After` backpressure.

### "Where to Taste the Sauce" & "Expensive Success" Compression
- **Where to Taste the Sauce:** Deterministic S0 code owns plumbing, file I/O, hashing, and retries; intelligence is concentrated at high-leverage judgment boundaries (S1 Jev gates, Stage 2 Ephemeral Skeptics, and Human Tier-B confirmations). We never waste LLM tokens on deterministic plumbing, and we never remove judgment from ambiguous transitions.
- **Expensive Success Compression:** A run that *succeeds* (`ok=True`) while consuming excessive tokens, turns, latency, or `429` retries is flagged `expensive_success=True` in `.ops/sovereign/process_telemetry.jsonl`. Autonomic evolution inspects these telemetry receipts to:
  1. Append distilled invariants to `IndividualCartridge.evolved_scars` (`cartridge.with_lesson(...)`).
  2. Tighten `context_slice` builders to eliminate irrelevant input noise.
  3. Promote repetitive S2 micro-steps into `$0` Blood S0 SmartScripts.

---

## 5. Honest Dual-Native Compute Substrate (Blood + Mojo)

Fractalpus adheres strictly to the **Honesty Ladder** (*Intended* != *Architected Blueprint* != *Implemented* != *Tested* != *Verified Live*):

| Substrate | Directory | Target OS | Current Honesty-Ladder Status | Role in Organism |
| :--- | :--- | :--- | :--- | :--- |
| **Blood (`v0.0.23`)** | `fractalpus-native/` | **Win32, Linux, macOS** (bare-metal today) | **IMPLEMENTED & VERIFIED LIVE** (`fractalpus-native`, effect-typed, zero `std.Unsafe` outside quarantined `sys_ffi`) | Control plane, hooks (`<5ms`), policy/tier firewalls, MCP server, memory PPR, SmartScripts runtime, quality gates. |
| **Mojo (`SovereignKernelABI`)** | `fractalpus-mojo/` | **Linux, macOS, WSL2** (`pixi` + `mojo`) | **ARCHITECTED_BLUEPRINT (`WSL2_LINUX_MACOS_TARGET`)** — *NOT yet compiled on bare-metal Win32* | High-throughput SIMD/GPU data plane: vectorized pre-egress secret scanning, fast token/jargon density estimation, and future batched embedding/scoring kernels exported via C-ABI matching `fractalpus-native/sys_ffi`. |

### C-ABI Interop Contract (`SovereignKernelABI`)
All exported Mojo kernels follow the exact `fractalpus-native/sys_ffi` Blood `[T]` slice-pair C-ABI convention:
- Explicit 6-argument slice-pair signatures `(ptr: *const u8, len: u64, out_result: *mut u64, out_result_len: u64, out_err: *mut i64, out_err_len: u64) -> i32`.
- Return `0` on success, non-zero negative error codes on invalid pointer/length, writing OS/kernel detail to `out_err[0]`.
- Blood callers consume the compiled shared library (`libfp_mojo_kernel.so` / `.dylib`) behind a quarantined `extern service RawMojoKernel` effect layer, keeping all domain Blood crates 100% `std.Unsafe`-free.

### Read-Only Benchmark Harness (`sovereign_kernel_abi_bench`)
Invoke the read-only benchmark harness with:

```bash
python -m fractalpus.benchmarks.sovereign_kernel_abi_bench
```

- **Receipt Schema Fields:** Emits a JSON receipt containing `abi_mode`, per-mode timings for `flat_struct`, `ctypes_struct`, and `json_ipc` (each reporting `ns_per_op`, `p50_ns`, `p95_ns`, and `p99_ns`), relative `speedups`, and a `SHA-256` digest (`sha256`).
- **Honest Fallback Semantics:** When no compiled shared library (`.so`/`.dll`/`.dylib`) is present or loadable, the harness reports `abi_mode="python_reference"` (never fabricating `"native_cdll"`).

---

## 6. Verification & Safety Invariants

1. **Zero Cross-Mind Leakage:** Concurrent ephemeral minds share no mutable message buffers or session state; each receipt asserts `dissolved=True`.
2. **Pre-Egress Secret & Path Redaction:** All outbound prompts and tool outputs pass through `redact_egress_text()` before HTTP transmission.
3. **Respectful Rate-Limit Backpressure:** HTTP `429` responses honor `Retry-After` headers and dynamically scale down downstream squad concurrency.
4. **Honesty-First Native Reporting:** Mojo kernels are explicitly marked `ARCHITECTED_BLUEPRINT` until compiled and benchmarked on a live Linux/macOS/WSL2 Mojo toolchain.
