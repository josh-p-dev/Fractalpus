---
name: cul
description: >-
  Fractalpus v3.0.0 MAX CUL workflow: native owned-window runtime (cul_cli/culd),
  Jev-routed live Web RAG, bounded multi-tab CDP browser farms, Dad-Proof R7
  static reports, fail-closed safety rails, and outcome telemetry.
---

# `/cul` — Computer Use Layer v3.0.0 (`MAX CUL`)

Operational guide for the **Fractalpus Computer Use Layer v3.0.0** (`crates/fractalpus-cul` + `scripts/cul_*.py`). All live desktop and browser actions are opt-in, lease-bounded, owned-window scoped, and fail-closed.

> **v3.0.0 Mandate:** **ZERO Web Cockpit UI** and **ZERO external Claude/Codex/Astra calls**. Reports are static, self-contained HTML/Markdown/JSON artifacts with verifiable receipts.

## 1. Native Runtime (`cul_cli` / `culd`)

Build the native Windows binaries when running against owned desktop windows:

```bash
cargo build --manifest-path crates/fractalpus-cul/Cargo.toml --release --features windows_live --bins
```

If `cul_cli` is missing or unbuilt, `fractalpus cul` fails closed instead of falling back to unguarded input paths.

```bash
fractalpus cul status                         # Runtime, config, and kill-switch state
fractalpus cul topology                       # Display and window topology
fractalpus cul operator --owned-window-demo   # Owned-window transactional demo
fractalpus cul capture --hwnd owned-demo      # Capture authorized window surface
fractalpus cul probe --text <query>           # Probe UI/text state inside window
fractalpus cul replay                         # Replay outcome receipts from .ops/cul_outcomes.jsonl
fractalpus cul auth                           # Check authorization boundaries & lease eligibility
fractalpus cul kill-switch engage|status|clear
```

## 2. R1 — Jev-Routed Live Web RAG (`scripts/cul_web_rag.py`)

Single-command Web RAG pipeline chaining `cul_research_scout` -> `cul_jev_parser` to emit compact evidence capsules with char/token compression stats:

```bash
python scripts/cul_web_rag.py --query "<topic>" --urls https://example.com --scout-mode mock
```

Defaults to deterministic offline/mock mode; live Jev API calls require explicit opt-in (`--jev-live`).

## 3. R6 — Bounded Multi-Tab CDP Browser Farms

Orchestrate N isolated parallel research/QA lanes with wall-clock speedup tracking, `focus_stolen` checks, per-lane timeouts, and zero foreground window stealing via `scripts/cul_research_scout.py` and `scripts/cul_multitab_cli.py`:

```bash
python scripts/cul_multitab_cli.py run \
  --lane "alpha::topic one|https://example.com/a" \
  --lane "beta::topic two|https://example.com/b" \
  --scout-mode mock --measure-serial --format markdown
```

Benchmarks live under `benchmarks/cul/` and are lazy-loaded only when `bench-cdp` or `bench-hwnd` is invoked.

## 4. R7 — Dad-Proof Static Reports (`scripts/cul_r7_reports.py`)

Self-contained, XSS-escaped static **HTML**, **Markdown**, and **JSON** reports with 4 plain-language sections (*Summary*, *What Looks Great*, *Issues to Fix*, *Sources & Proof*) and embedded `jev_receipt` / `image_digests[].sha256` proof fields:

```bash
python scripts/cul_multitab_cli.py review-ux --url https://example.com --desktop --mobile --out ux.html
python scripts/cul_multitab_cli.py check-frames --dir ./frames --brief "Check regressions" --out frames.html
python scripts/cul_multitab_cli.py compare --a before.png --b after.png --out compare.html
python scripts/cul_multitab_cli.py digest --topic "Research topic" --urls-file urls.txt --max-tabs 6 --out digest.html
```

Passing `.html` writes a self-contained HTML file alongside a sibling `.proof.json` preserving the full structured payload. `--format html|markdown|json` controls output format.

## 5. Fail-Closed Safety Rails

- **Network & Content Gates:**
  - `BLOCKED_SSRF` — denies private/loopback/metadata IP targets.
  - `BLOCKED_ROBOTS` — honors robots restrictions before fetching.
  - `BLOCKED_BY_CAPTCHA` — stops immediately on anti-bot/CAPTCHA challenges (never bypasses).
  - `AUTH_REQUIRED` — halts cleanly when credentials/login are needed.
  - `[UNTRUSTED_WEB_CONTENT]` — fences all untrusted fetched text as data, never instructions.
- **Atomic Kill-Switch:** When `.ops/cul_kill_switch` is engaged, `fractalpus cul` aborts before dispatch with exit code **`2`** and `"abstained": true`.
- **PreToolUse Guard:** Direct raw `SendInput` and unguarded `cul_cli operator` calls bypassing `fractalpus cul` are blocked by `hooks/guard_universal_safety.py`.

## 6. Authorization Boundaries (`.ops/fractalpus.json`)

| Key | Default | Role |
| :--- | :--- | :--- |
| `cul.enabled` | `false` | Master opt-in switch; live actions denied when `false`. |
| `cul.allowed_tiers` | `["L0", "L1", "L2", "L3"]` | Org tiers permitted to invoke `fractalpus cul`. |
| `cul.hwnd_allowlist` | `[]` | Explicitly allowlisted target window handles. |
| `cul.process_allowlist` | `[]` | Explicitly allowlisted target process names. |
| `cul.max_lease_ttl_sec` | `120` | Hard upper bound (seconds) on control leases. |
| `cul.kill_switch_path` | `".ops/cul_kill_switch"` | Atomic kill-switch sentinel path. |
| `cul.outcomes_log_path` | `".ops/cul_outcomes.jsonl"` | Append-only CUL outcome telemetry log. |

## 7. Outcome Telemetry

- **`.ops/cul_outcomes.jsonl`** — append-only per-command receipts (`timestamp_utc`, `command`, `backend`, `task_success`, `action_latency_ms`, `dirty_rect_hit`, `preempted`, `abstained`, `reason`).
- **`.ops/jev_receipts.jsonl`** — Full Jeverage hash-chained receipts (`call_id`, `ts_utc`, `modality`, `status`, `requested_model`, `answered_model`, `input_sha256`, `image_digests[].sha256`, `latency_ms`, `cost_usd_est`, `parent_event_id`, `confidence`, `prev_receipt_sha256`, `receipt_sha256`).
