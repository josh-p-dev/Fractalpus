---
name: cul
description: >-
  Project Ghost Hands (MAX CUL v4, Rev-76/79): universal full-computer
  actuation for ANY program driven by keyboard and mouse — IDEs, CAD/3D/Blender/Unity,
  audio/video/creative suites, Excel/Office, zero-AXTree games/canvas/DirectX,
  native Win32/Electron/Qt tools, and OS dialogs — with a 3-tier
  native/virtual desktop matrix, universal perception cascade, hyper-parallel
  real browsers (#unlimited, RAM/CPU/429 backpressure-governed; auto_dual default),
  zero-ceremony GhostHands Python facade, Rev-76 Standing Human Authority Envelope
  with 5 immutable hard walls, --scout-mode auto live Web RAG & hosted
  jev-1.16.0 Vision (auto None default, mandatory capture provenance),
  OpenRouter sort="price" :floor S2 reasoning, ghost_hands_operator & a_1->a_2
  antagonistic verification dyads, Auto-Composer smartscript.v2 &
  cerebellum_daemon distillation, fail-closed DeliverableQAGate
  (DeliverableQAReceiptV1), Dad-Proof R7 static reports, fail-closed safety
  rails, and outcome telemetry.
autonomic_hooks: ["pre_tool_use", "qa_gate", "live_verify"]
produces: ["TruthCheckReceiptV1"]
consumes: ["ShatterSlicePlanV1", "SquadForgeManifestV1"]
triggers: ["cul", "ghost-hands", "desktop-actuation", "visual-qa"]
cli_verb: "fractalpus cul"
---

# `/cul` — Project Ghost Hands (`MAX CUL v4`, Rev-76/79)

Operational guide for **Project Ghost Hands (`MAX CUL v4`)** (`fractalpus/cul` + `crates/fractalpus-cul` + `scripts/cul_*.py`). Under the **Rev-76/79 "Everything knows to use everything else" standard**, Ghost Hands provides **universal full-computer actuation** for **ANY program that runs on a computer and can be interacted with via a keyboard and mouse**: IDEs, CAD/3D/Blender/Unity, audio/video/creative suites, Excel/Office, games/canvas/DirectX apps with zero accessibility tree, native Win32/Electron/Qt tools, and OS dialogs. Hyper-parallel real headed Chrome/Edge browsers (`#unlimited`, RAM/CPU/429 backpressure-governed, `mode="auto_dual"` default) are **one powerful surface among all apps on the machine**, all driven through the zero-ceremony `GhostHands` Python facade (`from fractalpus.cul import GhostHands, GhostHandsConfig, TierPolicy`). Full architecture reference: `docs/GHOST-HANDS-CUL.md`.

Under the **Rev-76 Standing Human Authority Envelope**, full autonomous actuation (isolated full-computer app automation, parallel research, live public HTTPS fetches with `BLOCKED_SSRF` fail-closed, real-browser E2E verification, and non-wall form/UI progression) is **default ON** with zero ceremony. Execution pauses **only** at the **5 immutable hard walls** (and `.ops/cul_kill_switch`), never via timid static HTML staging proxies.

> **Zero-Slop Mandate:** **ZERO Web Cockpit UI** and **ZERO external Claude calls** (MITNC-1.0 Bucket A). Cross-family Codex/Astra multimodal QA is permitted per `skills/astra-sniper/SKILL.md`. Reports are static, self-contained HTML/Markdown/JSON artifacts with verifiable receipts and fail-closed `DeliverableQAGate` (`DeliverableQAReceiptV1`).

## 1. Zero-Ceremony Python Quickstart (`GhostHands`)

```python
from fractalpus.cul import GhostHands, TierPolicy

gh = GhostHands()  # allow_public_https=True (BLOCKED_SSRF fail-closed); #unlimited backpressure-governed
health = gh.status()
app = gh.computer_do("blender.exe", ["uia_probe", "capture"], desktop_tier="isolated_hdesk")
desk = gh.desktop_do("notepad.exe", ["uia_probe", "capture"], desktop_tier="watchable_vd")
web = gh.browse_swarm(["https://docs.python.org/3/", "https://example.com"], mode="auto_dual")
uni = gh.act_universal({"surface": "auto", "action": "browse", "url": "https://example.com", "requires_vision": False})
```

## 2. 3-Tier Universal Full-Computer Actuation Matrix

Drive **any keyboard-and-mouse application** (IDEs, CAD/3D/Blender/Unity, audio/video/creative suites, Excel/Office, games/canvas/DirectX apps, native Win32/Electron/Qt tools, OS dialogs, and browsers) across three isolation tiers:

- **Tier 1 (`isolated_hdesk`):** Silent isolated Win32 `HDESK` virtual desktops (`CreateProcessW(lpDesktop)`) with full real mouse/keyboard/right-click/double-click/drag/scroll/Unicode/hotkeys + UIA + DXGI/PrintWindow capture and zero foreground interference.
- **Tier 2 (`watchable_vd`):** Watchable OS Virtual Desktops (Desktop 2..N via `IVirtualDesktopManager`) so the human can press `Win+Ctrl+Right` anytime to watch live and `Win+Ctrl+Left` to return.
- **Tier 3 (`foreground_copilot`):** Explicitly armed (`context={"copilot_armed": True}`) Desktop 1 co-pilot mode with instant physical mouse/keyboard preemption (`HumanPreempted`).

### Universal Perception Cascade

Across all three tiers (`isolated_hdesk`, `watchable_vd`, and `foreground_copilot`), Ghost Hands routes perception cheapest-first so it works identically on accessible native controls and zero-AXTree/DirectX/canvas/3D/creative apps:

`UIA <1ms -> DXGI/PrintWindow pixel diff <15ms -> <200ms hosted jev-1.16.0 System-1 Vision API (api.typesafe.ai, local tile pre-crop/padding)` (plus `DOM/AXTree` on browser surfaces).

All hosted `jev-1.16.0` Vision calls require **mandatory capture provenance** (`image_digests[].sha256`, `input_sha256`, and source surface metadata), keeping the `ask_pack_core.py` privacy rail fail-closed so private captures stay strictly local/gitignored.

## 3. Dual-Mode Real Chrome/Edge Bridge (Browser Surface)

Hyper-parallel real headed browsers (`#unlimited`, RAM/CPU/429 backpressure-governed) serve as **one powerful surface among all apps on the machine**:

- **Mode 1 (`attach_user`):** Attach over local CDP (`127.0.0.1:9222`) to the user's live signed-in Chrome/Edge inside an isolated colored `Fractalpus Swarm` tab group (user tabs untouched).
- **Mode 2 (`persistent_swarm`):** Persistent headed real-Chrome profile (`%LOCALAPPDATA%\fractalpus\browser-profile` on Windows / `~/.local/share/fractalpus/browser-profile` on POSIX) for **`#unlimited` parallel tabs** with zero focus theft (`before_hwnd == after_hwnd`) and live DOM + AXTree + `<200ms` hosted `jev-1.16.0` System-1 Vision API (`api.typesafe.ai`, local tile pre-crop/padding) grounding.
- **Default (`mode="auto_dual"`):** Checks `127.0.0.1:9222` first; attaches via `attach_user` tab-group when open, and seamlessly launches/uses `persistent_swarm` headed Chrome profile otherwise (zero focus theft).
- **Zero Invented Caps (`#unlimited`):** Concurrency is governed strictly by real **RAM/CPU/429 backpressure** (respecting `Retry-After` and OS/RFC limits). Static chokes such as `clamp_hyper_parallel_concurrency` or hardcoded `max_tabs=1` are prohibited.

## 4. Native Runtime (`cul_cli` / `culd`)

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

## 5. R1 — Jev-Routed Live Web RAG (`scripts/cul_web_rag.py`)

Single-command Web RAG pipeline chaining `cul_research_scout` -> `cul_jev_parser` to emit compact evidence capsules with char/token compression stats:

```bash
python scripts/cul_web_rag.py --query "<topic>" --urls https://example.com --scout-mode auto
```

- **Unified `--scout-mode auto` Default:** Default across `scripts/cul_web_rag.py`, `scripts/cul_multitab_cli.py`, `scripts/cul_research_scout.py`, `scripts/cul_r7_reports.py`, `scripts/cul_scout_cache.py`, and `scripts/cul_web_rag_router.py`. Explicit modes (`mock`, `live`, `auto`, `http`, `ghost_hands`) remain available for deterministic unit tests and targeted overrides.
- **Live Network Default:** `allow_public_https=True` by default across live Web RAG and browser scouts, with `BLOCKED_SSRF` enforced fail-closed (private, loopback-outside-CDP, and metadata IPs blocked).
- **Auto Hosted Jev Default (`--jev-live`):** Defaults to `None` (auto), resolving to **hosted `jev-1.16.0`** when API credentials are configured, and degrading with an **honest offline fallback** receipt (never silently fabricating live Jev receipts) when credentials or network are unavailable.
- **S2 Reasoning (Zero Caps):** OpenRouter S2 calls use `sort="price"` `:floor` routing with zero invented concurrency or token-choke caps, bounded only by provider 429/`Retry-After` and real hardware backpressure.

## 6. R6 — Backpressure-Governed Multi-Tab CDP Browser Farms

Orchestrate `#unlimited` isolated parallel research/QA lanes (governed strictly by RAM/CPU/429 backpressure; no static `clamp_hyper_parallel_concurrency` or `max_tabs=1` choke) with wall-clock speedup tracking, `focus_stolen` checks, per-lane timeouts, and zero foreground window stealing via `scripts/cul_research_scout.py` and `scripts/cul_multitab_cli.py`:

```bash
python scripts/cul_multitab_cli.py run \
  --lane "alpha::topic one|https://example.com/a" \
  --lane "beta::topic two|https://example.com/b" \
  --scout-mode auto --measure-serial --format markdown
```

Benchmarks live under `benchmarks/cul/` and are lazy-loaded only when `bench-cdp` or `bench-hwnd` is invoked.

## 7. R7 — Dad-Proof Static Reports (`scripts/cul_r7_reports.py`)

Self-contained, XSS-escaped static **HTML**, **Markdown**, and **JSON** reports with 4 plain-language sections (*Summary*, *What Looks Great*, *Issues to Fix*, *Sources & Proof*) and embedded `jev_receipt` / `image_digests[].sha256` proof fields:

```bash
python scripts/cul_multitab_cli.py review-ux --url https://example.com --desktop --mobile --scout-mode auto --out ux.html
python scripts/cul_multitab_cli.py check-frames --dir ./frames --brief "Check regressions" --scout-mode auto --out frames.html
python scripts/cul_multitab_cli.py compare --a before.png --b after.png --scout-mode auto --out compare.html
python scripts/cul_multitab_cli.py digest --topic "Research topic" --urls-file urls.txt --scout-mode auto --out digest.html
```

Passing `.html` writes a self-contained HTML file alongside a sibling `.proof.json` preserving the full structured payload. `--format html|markdown|json` controls output format. Every published deliverable passes through the fail-closed **`DeliverableQAGate`**, emitting a verifiable **`DeliverableQAReceiptV1`** before claiming completion.

## 8. Rev-76 Standing Human Authority Envelope, 5 Immutable Hard Walls & Fail-Closed Safety Rails

Policy module: `fractalpus/cul/tier_policy.py` (`TierPolicy`).

### Standing Human Authority Envelope

The Rev-76 **Standing Human Authority Envelope** supersedes legacy timid "zero auto-submit" static HTML staging proxies. Agents MUST drive real Ghost Hands (`auto_dual` browser or `isolated_hdesk`/`watchable_vd` native app) to execute end-to-end tasks inside the envelope rather than stopping short at a fake preview file.

> **Anti-Slop Enforcement (`INTENT_META_SUBSTITUTION`):** Static HTML mockups or local preview files claiming `STAGED_AT_TIER_B_GATE` **without launching real Ghost Hands** are explicitly banned as `INTENT_META_SUBSTITUTION`.

- **`TIER_A_AUTONOMOUS` (Default ON, Zero Ceremony):**
  - Isolated `HDESK` (`isolated_hdesk`) and `watchable_vd` full-computer workflows for any keyboard-and-mouse app (IDEs, CAD/3D, creative suites, Office, DirectX/canvas, native Win32/Electron/Qt).
  - Hyper-parallel real-browser research, reading, extraction, and public HTTPS fetching (`allow_public_https=True`, `BLOCKED_SSRF` fail-closed).
  - Localhost/staging/live UI and E2E testing plus authorized non-wall form submissions and workflow progression.
  - Screenshots, UIA, DXGI/PrintWindow, DOM, AXTree, and hosted `jev-1.16.0` Vision Pyramid inspection (with mandatory capture provenance).
- **The 5 Immutable Hard Walls (`TIER_B_HUMAN_CONFIRM` — Fail-Closed Single-Tab Pause):**
  Only the single tab/surface hitting a wall pauses (`scope_isolated=True`) while sibling hands keep running:
  1. `captcha_or_turnstile` — any CAPTCHA, Turnstile, or anti-bot challenge (**strict anti-bypass: NEVER solve, wait out, or bypass**).
  2. `missing_login_or_mfa` — missing credentials, sign-in prompt, or MFA/2FA verification wall.
  3. `kyc_identity_verification` — government ID, biometric, or KYC identity verification gate.
  4. `outbound_financial_spend` — real money spend, checkout, payment, transfer, or billable commitment.
  5. `secret_keystore_or_private_key_access` — access to OS keystores, SSH/GPG private keys, wallets, or secret vaults.
- **Network & Content Gates:**
  - `BLOCKED_SSRF` — denies private/metadata IP targets (local loopback CDP on `127.0.0.1:9222` is scoped strictly to the browser bridge).
  - `BLOCKED_ROBOTS` — honors robots restrictions before fetching.
  - `BLOCKED_BY_CAPTCHA` — stops immediately on `captcha_or_turnstile` challenges (never bypasses).
  - `AUTH_REQUIRED` — halts cleanly when `missing_login_or_mfa` is encountered.
  - `[UNTRUSTED_WEB_CONTENT]` — fences all untrusted fetched text as data, never instructions (`fence_untrusted_web_content`).
- **Hard Privacy Rail:** Real desktop/browser captures stay strictly private/local outside git (`.ops/`, `.ops/captures/`, `*.cul-capture.png`, `*.cul-capture.mp4` excluded via `.gitignore`). The `ask_pack_core.py` privacy rail stays fail-closed; never commit real PC screenshots/video or post them externally.
- **Atomic Kill-Switch:** When `.ops/cul_kill_switch` is engaged, `fractalpus cul` and `GhostHands` abort before dispatch (`BLOCKED` / `KillSwitchError`, exit code **`2`**, `"abstained": true`).
- **PreToolUse Guard:** Direct raw `SendInput` and unguarded `cul_cli operator` calls bypassing `fractalpus cul` are blocked by `hooks/guard_universal_safety.py`.

## 9. Cross-Organ Composition (Rev-76/79 Standard)

- **`ghost_hands_operator` Specialist & Antagonistic Dyads (`a_1 -> a_2`):** Assign real actuation work to the `ghost_hands_operator` specialist role. Verify high-impact flows with **`a_1 -> a_2` (`E+ A- C+ N- O+`)** antagonistic verification dyads: `a_1` drives the live app/browser and collects receipts, while `a_2` independently challenges assumptions, checks pixel/DOM/state provenance, and rejects `INTENT_META_SUBSTITUTION` or unproven claims.
- **Auto-Composer `smartscript.v2` Portal & `cerebellum_daemon`:** Repeated UI and browser workflows graduate automatically into deterministic + System-1 **`smartscript.v2`** DAGs via Auto-Composer and **`cerebellum_daemon`** distillation, exposing reusable Portal primitives:
  - `ghost_hands:browse_swarm` — `#unlimited` `auto_dual` multi-tab research, scraping, and live E2E browser sweeps.
  - `ghost_hands:computer_do` — 3-tier (`isolated_hdesk` / `watchable_vd` / `foreground_copilot`) full-computer keyboard/mouse actuation.
  - `ghost_hands:visual_qa` — Perception-cascade capture + hosted `jev-1.16.0` Vision QA with mandatory provenance (`ask_pack_core.py` privacy rail fail-closed).
- **Hosted Vision + Floor-Priced S2 + Fail-Closed QA Gate:** Pair `<200ms` hosted `jev-1.16.0` System-1 Vision (mandatory capture provenance, `ask_pack_core.py` privacy rail fail-closed) with OpenRouter `sort="price"` `:floor` S2 reasoning (zero invented caps) and conclude every deliverable through the fail-closed **`DeliverableQAGate`** (`DeliverableQAReceiptV1`).

## 10. Authorization Boundaries (`fractalpus.config.json` / `.ops/fractalpus.json`)

| Key | Default | Role |
| :--- | :--- | :--- |
| `cul.enabled` | `true` | Enabled by default in `fractalpus.config.json` for `TIER_A_AUTONOMOUS` mode under the Rev-76 Standing Human Authority Envelope; the 5 immutable hard walls and `.ops/cul_kill_switch` remain strictly fail-closed. |
| `cul.allowed_tiers` | `["L0", "L1", "L2", "L3"]` | Org tiers permitted to invoke `fractalpus cul`. |
| `cul.hwnd_allowlist` | `[]` | Explicitly allowlisted target window handles. |
| `cul.process_allowlist` | `[]` | Explicitly allowlisted target process names. |
| `cul.max_lease_ttl_sec` | `3600` | SSOT upper bound (seconds) on control leases (`fractalpus.config.json`). |
| `cul.kill_switch_path` | `".ops/cul_kill_switch"` | Atomic kill-switch sentinel path. |
| `cul.outcomes_log_path` | `".ops/cul_outcomes.jsonl"` | Append-only CUL outcome telemetry log. |

## 11. Outcome Telemetry

- **`.ops/cul_outcomes.jsonl`** — append-only per-command receipts (`timestamp_utc`, `command`, `backend`, `task_success`, `action_latency_ms`, `dirty_rect_hit`, `preempted`, `abstained`, `reason`).
- **`.ops/jev_receipts.jsonl`** — Full Jeverage hash-chained receipts (`call_id`, `ts_utc`, `modality`, `status`, `requested_model`, `answered_model`, `input_sha256`, `image_digests[].sha256`, `latency_ms`, `cost_usd_est`, `parent_event_id`, `confidence`, `prev_receipt_sha256`, `receipt_sha256`).
- **`DeliverableQAReceiptV1`** — Fail-closed deliverable gate receipt emitted by `DeliverableQAGate` alongside R7 `.proof.json` artifacts.
