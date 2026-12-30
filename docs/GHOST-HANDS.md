# Project Ghost Hands (v4) — Universal Full-Computer & Parallel Swarm Actuation

![Project Ghost Hands — Ghost in the Shell cybernetic swarm hands inspiration](../assets/ghost-in-the-shell-swarm-hands.jpg)

*Founder inspiration — **Ghost in the Shell**: thousands of dexterous hands typing, navigating, clicking, and verifying in parallel behind the glass, seamlessly executing work across the entire computer without ever fighting the human operator for one cursor.*

> [!NOTE]
> **North Star & Honesty Ladder Status:** Project Ghost Hands (`Ghost Hands v4`) targets universal, non-intrusive keyboard-and-mouse actuation across **any** desktop application plus parallel real browser tabs without stealing focus.
> - **Deterministic local actuation & replay (`$0.00` local):** Cached `ElementStore`, native Windows `UIA`, `DXGI`/`PrintWindow` pixel diff, `DOM`/`AXTree` over loopback CDP, and compiled SmartScripts execute locally at `$0` (live Win32/DXGI/CDP paths require the host binary/browser runtime).
> - **Hosted System-1 Vision API (optional paid API):** Tier 3 visual grounding invokes the optional hosted **`jev-1.16.0`** API (`https://api.typesafe.ai/v1/systemone`, billed per input token; deterministic offline parity when unconfigured). Never treat hosted Jev calls as local-only or zero-cost.
> - **Verification split:** Policy classification, `.ops/ghost_hands_kill_switch`, `[UNTRUSTED_WEB_CONTENT]` fencing, per-tab isolation, receipt logging, and modality/pyramid unit paths are **`UNIT_VERIFIED`** across Linux and Windows CI. Live Win32/DXGI/UIA binaries, local `attach_user` browser sessions, and hosted `jev-1.16.0` API calls are host-/API-dependent runtime surfaces (see the [Honesty Ladder Verification Matrix](#honesty-ladder-verification-matrix) below for exact receipts).

Most "computer use" agents serialize an entire workflow through a single visible mouse cursor and hijack your foreground window — or worse, only work inside a browser DOM. **Project Ghost Hands (`Ghost Hands v4`)** controls **ANY program that runs on a computer and can be operated with a keyboard and mouse**: IDEs, CAD/3D suites (Blender, AutoCAD, Unity), audio/video/creative apps, Excel/Office, games and DirectX/OpenGL/canvas apps with **zero accessibility tree**, native Win32/Electron/Qt tools, and OS dialogs — while treating hyper-parallel real browsers (dynamic/unbounded tabs, `--max-tabs` defaults to `None`) as **one powerful surface among all apps on the machine**.

> **Core Design Invariant:** Universal keyboard-and-mouse actuation across **every** desktop application and browser surface — never just browsers. Default ON for reversible autonomous execution (`TIER_A_AUTONOMOUS`). Fail closed per tab/surface (`TIER_B_HUMAN_CONFIRM`) for sensitive, destructive, auth, or anti-bot gates. Instant global stop (`BLOCKED`) via `.ops/ghost_hands_kill_switch`. Zero focus theft (`before_hwnd == after_hwnd`).

---

## Architecture Overview

Project Ghost Hands integrates **three architectural pillars** beneath the **Universal Perception Cascade** and the zero-ceremony `GhostHands` facade (`computer_do(...)`, `desktop_do(...)`, `browse_swarm(...)`, `act_universal(...)`, and `status()`).

### The 3 Integrated Pillars

| Pillar | Component | Responsibility | Safety / Isolation Invariant |
| --- | --- | --- | --- |
| **1. 3-Tier Universal Full-Computer Desktop Matrix** | `crates/fractalpus-ghost-hands` (`ghost-hands-cli`, `ghost-handsd`) | App-agnostic keyboard & mouse control for **any** program on the machine — IDEs, CAD/3D/Blender/Unity, audio/video/creative suites, Excel/Office, DirectX/OpenGL/canvas/games (zero accessibility tree), native Win32/Electron/Qt tools, and OS dialogs — across isolated Win32 `HDESK` desktops (`isolated_hdesk`), watchable OS Virtual Desktops (`watchable_os_desktop`, Desktop 2..N; `watchable_vd` alias accepted), and preemptible Foreground Co-Pilot (`foreground_copilot`, Desktop 1, fail-closed unless `arm_foreground_copilot=True`). | `DESKTOP_ISOLATED_ACCESS` omits `DESKTOP_SWITCHDESKTOP`; foreground mode yields on input (`HumanPreempted`). |
| **2. Dual-Mode Real Chrome/Edge Bridge** | `fractalpus/ghost_hands/cdp_channel.py` + local CDP | **One powerful surface among all apps on the machine:** hyper-parallel real-browser execution (dynamic/unbounded tabs; `--max-tabs` honors any positive integer without silent clamping) across the default dedicated headed profile (`persistent_profile`, with `persistent_swarm` / `persistent` / `swarm` aliases) and opt-in signed-in user sessions (`attach_user` with a dedicated `Fractalpus Swarm` tab group) or `auto_dual`. | Loopback-only (`127.0.0.1:9222`), `before_hwnd == after_hwnd`, user tabs untouched. |
| **3. Autonomic `GhostHands` Engine** | `fractalpus/ghost_hands/ghost_hands.py` + `fractalpus/ghost_hands/tier_policy.py` | Zero-ceremony default-ON `TIER_A_AUTONOMOUS` orchestration exposing `computer_do(...)`, `desktop_do(...)`, `browse_swarm(...)`, `act_universal(...)`, and `status()` with fail-closed single-tab/surface `TIER_B_HUMAN_CONFIRM` handoffs, untrusted-data fencing, and append-only audit receipts. | Per-tab isolation (`scope_isolated=True`), `[UNTRUSTED_WEB_CONTENT]` fencing, `.ops/ghost_hands_kill_switch`, `.ops/ghost_hands_outcomes.jsonl`. |

```mermaid
flowchart TD
    Caller["Agent / User / CLI (/ghost_hands)"] --> GH["Pillar 3: GhostHands Engine (computer_do, desktop_do, browse_swarm, act_universal, status)"]
    GH --> Policy["TierPolicy + Kill Switch (tier_policy.py)"]
    Policy -->|"BLOCKED"| Stop["KillSwitchError / exit 2 / abstained: true"]
    Policy -->|"TIER_B_HUMAN_CONFIRM"| Pause["Pause ONLY affected tab/surface (scope_isolated=True)"]
    Policy -->|"TIER_A_AUTONOMOUS"| Route["Universal Perception Cascade"]

    Route --> S1["UIA <1ms (Native Windows UI Automation Tree)"]
    S1 -->|"zero AXTree / custom surface"| S2["DXGI/PrintWindow Pixel Diff <15ms (HDESK / VD HWND Capture)"]
    S2 -->|"visual target needed"| S3["Tier 3 Hosted jev-1.16.0 System-1 Vision API (402ms p50 / 2,037ms p95; 2-stage pyramid 0.7-1.2s p50 / 2.0-4.0s p95)"]
    Route -->|"browser surface"| S0["DOM/AXTree (dom_axtree — One Surface Among All Apps)"]

    S1 --> D["Pillar 1: 3-Tier Universal Full-Computer Desktop Matrix (isolated_hdesk / watchable_os_desktop / foreground_copilot)"]
    S2 --> D
    S3 --> V["ElementStore Tier-0 Cache Write-Back"]
    S0 --> B["Pillar 2: Dual-Mode Chrome/Edge Bridge (Dynamic Unbounded Tabs)"]
    D --> Log[".ops/ghost_hands_outcomes.jsonl"]
    B --> Log
    V --> Log
```

### Universal Perception Cascade (`CulModalityRouter`)

Rather than forcing every program through a browser DOM or blindly firing slow cloud screenshots on every step, `GhostHands` perceives and drives **any** running app through a deterministic-first **Universal Perception Cascade** backed by `CulModalityRouter` (`fractalpus/ghost_hands/modality_router.py`) — spanning **Isolated `HDESK`** (`isolated_hdesk`), **Watchable OS Virtual Desktops 2..N** (`watchable_os_desktop`, `watchable_vd` alias, `Win+Ctrl+Right` / `Win+Ctrl+Left`), and **Foreground Co-Pilot** (`foreground_copilot`, fail-closed unless `arm_foreground_copilot=True`, `HumanPreempted`):

| Cascade Stage | Latency / Pricing | Best For | Mechanism |
| --- | --- | --- | --- |
| **Tier 0–1: Cached `ElementStore` & `UIA` (`uia`)** | **`<1ms` · `$0.00` local** | Repeat cached targets, native Win32/WPF/Qt/Electron tools, IDEs, Excel/Office, OS dialogs | Hits cached `ElementStore` locators first, then reads roles, names, bounding boxes, and invoke/value patterns directly from the local Windows UI Automation tree (`src/platform/uia_win.rs`). |
| **Tier 2: `DXGI/PrintWindow` pixel diff (`dxgi_printwindow`)** | **`<15ms` · `$0.00` local** | Custom-rendered canvases, DirectX/OpenGL viewports, games, CAD/3D panels, overlays with sparse UIA trees | Captures the target `HWND` directly on its isolated `HDESK` or Virtual Desktop surface (`src/platform/dxgi_win.rs`) with strict HWND scoping — `try_grant_display()` never broadens to full-display capture. |
| **Tier 2: `DOM/AXTree` (`dom_axtree`)** | **Sub-frame (CDP) · `$0.00` local** | Real Chrome/Edge tabs — **one surface among all apps on the machine** | Structured browser DOM + Accessibility Tree over local loopback CDP, automatically wrapped with `fence_untrusted_web_content()`. |
| **Tier 3: Hosted `jev-1.16.0` System-1 Vision API (`jev_vision_pyramid`)** | **`402 ms` p50 / `2,037 ms` p95** (1–2 images); **`0.7–1.2 s` p50 / `2.0–4.0 s` p95** (2-stage pyramid) · **Paid TypeSafe Std 2027** | **Zero-AXTree / DirectX / OpenGL / canvas / 3D / Blender / CAD / creative apps** requiring visual grounding | Hosted `jev-1.16.0` System-1 Vision API (`https://api.typesafe.ai/v1/systemone`) — local tile pre-crop/padding is local preprocessing, while inference itself is hosted and billed per input token (`$0.042 / 1M` input tokens, `$0.00 / 1M` output tokens; `~$0.032 / 1k` text calls, `~$0.234 / 1k` vision calls, `~$0.310 / 1k` 7-tile pyramid calls). Measured text latency: `134.5 ms` p50 / `220.7 ms` p95. Write-back into `ElementStore` ensures repeat hits resolve at `$0.00` local. |

> **Full-Computer Entry Points:** Use **`GhostHands.computer_do(...)`** (with `desktop_tier="isolated_hdesk"` plus keyword-only `zero_axtree=False`, `pixel_only=False`, `image=None`) or **`desktop_do(...)`** for direct keyboard/mouse automation of any app on the machine; **`browse_swarm(...)`** for dynamic/unbounded parallel real-browser swarms (`--max-tabs` defaults to `None` and honors any positive integer without silent clamping); **`act_universal(...)`** for cascade-routed goal specs; and **`status()`** for zero-side-effect runtime inspection.

> **Implementation Mapping Note:** Inside `fractalpus/ghost_hands/modality_router.py`, the underlying `CulTier` enum tracks internal locator cost tiers (`CACHED_LOCATOR` → `A11Y_TREE` → `STRUCTURED_DOM` → `VISION_FALLBACK`). The Universal Perception Cascade above maps those deterministic-first tiers across every native Win32/DirectX/OpenGL/creative desktop surface (`uia`, `dxgi_printwindow`, `jev_vision_pyramid`) as well as browser tabs (`dom_axtree`).

---

## Multi-Hundred-Agent Control-Plane Architecture (Mission Epoch 2)

### 1. Universal Multi-Agent OS Control Plane

Project Ghost Hands scales beyond single-agent desktop scripts to a **multi-hundred-agent concurrent real-computer control plane**:

- **Strict Isolation Per Agent:** Concurrent agents operate across isolated Win32 `HDESK` desktops, OS Virtual Desktops (`2..N`), per-`HWND` GPU/WGC capture surfaces, per-process WASAPI audio sessions, and parallel private Chrome profiles/tab groups.
- **Zero Toe-Stepping & Zero Focus Steal:** Disjoint desktop/`HWND`/profile/input leases guarantee agents never contend for the same cursor, clipboard, or window focus (`before_hwnd == after_hwnd` on the user's active desktop).
- **`14.2µs` Hardware-Only Yield:** On any physical human input (`GetLastInputInfo` + atomic kill-switch check), foreground actuation yields in `14.2µs` without fighting the operator.
- **Warm `<10ms` `ghost-handsd` IPC:** Hot-path actuation routes through the persistent warm `ghost-handsd` daemon at `<10ms` IPC latency — **never** through slow `6.5s` CLI cold spawns.
- **Universal Bridges:** App-agnostic control across any real software (Blender, REAPER, DAWs, 3D suites, video editors, IDEs, browsers, creative/productivity apps) via UIA, isolated-`HDESK` `SendInput`, WGC/DXGI vision, and native scripting/OSC/CDP bridges.

### 2. Shared World-State Fabric (Superlinear Network Effect)

Instead of each agent re-perceiving the desktop from scratch, every concurrent agent feeds **one live, shared real-time World-State Fabric**:

- **Shared Inputs:** WGC/DXGI dirty-tile deltas, UIA trees, packed `jev-1.16.0` visual groundings, cached CC0 assets, and compiled `smartscript.v2` skills.
- **Superlinear Scaling:** `more agents = fresher = better + cheaper + faster` simultaneously. As concurrency rises, the fabric stays continuously fresher, raising `<1ms` / `$0` local cache hit rates while increasing accuracy, lowering per-action cost, and accelerating execution across the entire swarm.

### 3. Parallel Private Chrome Asset Engine

Browser swarms act as a parallel private asset and research engine alongside native desktop apps:

- **Isolated Private Profiles & Tab Groups:** Parallel private Chrome profiles and `Fractalpus Swarm` tab groups keep personal tabs untouched while fetching docs, references, and CC0 asset packs in parallel.
- **Zero Invented Caps:** Static concurrency caps (`MAX_WORKERS`, `MAX_TABS`, `MAX_FPS`, `HARD_CAP`) are banned. Concurrency is governed strictly by **real live OS RAM/CPU/GPU headroom** via a cross-project machine-wide pressure broker, shared `CARGO_TARGET_DIR`, `PowerShell -NoProfile`, single-process multi-repo Autopilot hub, and auto-force worktree hygiene.

### 4. Universal Studio Pipeline & Anti-Hollowing Real Visual/Audio Proof Gate

Ghost Hands is engineered for ambitious, real-world end-user workflows — **never** overfit to a single app and **never** regressed to toy Notepad/`charmap`/HTTP demos:

- **Reference Studio Workflow:** End-to-end creative pipelines such as rendering a **photorealistic Blender GPU Cycles fantasy fight video** + composing an **original REAPER orchestral epic score** + **parallel private Chrome CC0 asset installs**, driven as an end user would.
- **Anti-Hollowing Real Visual/Audio Proof Gate:** `ok: true` JSON payloads and protocol-loopback mocks are **never** accepted as live desktop proof. Every desktop capability must verify **real rendered pixels, audio waveforms/tracks, and output files** visually and auditorily.

### 5. The 8 Founder Non-Negotiable Control-Plane Laws

These 8 constitutional laws govern every shift, Epic, and release under Mission Epoch 2:

1. **Multi-Hundred-Agent Concurrent Real-Computer Control Plane:** Hundreds of agents concurrently operate isolated `HDESK`s / Virtual Desktops, real desktop apps, per-`HWND` GPU/WGC surfaces, per-process WASAPI audio, and parallel private Chrome profiles/tab groups with disjoint leases, zero focus steal, and `14.2µs` hardware-only yield on human input.
2. **Universal & Zero Overfitting (Everything a Human Can Do at Superhuman Speeds):** App-agnostic control across any real software (Blender, REAPER, DAWs, 3D suites, video editors, IDEs, browsers, creative/productivity apps) via persistent warm `<10ms` `ghost-handsd` IPC (never slow `6.5s` CLI cold spawns), universal UIA + isolated-`HDESK` `SendInput` + WGC/DXGI vision + native scripting/OSC/CDP bridges. Never overfit to one app or regress to toy Notepad/`charmap`/HTTP demos.
3. **Superlinear Shared-State Network Effect:** Every agent's WGC/DXGI dirty-tile deltas, UIA trees, packed `jev-1.16.0` visual groundings, cached assets, and compiled `smartscript.v2` skills feed one live Shared World-State Fabric — more concurrent agents yield fresher state, higher `<1ms` / `$0` hit rates, higher accuracy, lower cost, and higher speed simultaneously.
4. **Anti-Hollowing & Real Visual/Audio Proof Gate:** Never hollow out requirements across shifts and never accept `ok: true` JSON or protocol-loopback mocks as live desktop proof. Verify real rendered pixels, audio, and output files end to end.
5. **True Multi-Project Unlimited Fan-Out, Zero Backpressure:** Zero invented caps (`MAX_WORKERS`/`MAX_TABS`/`MAX_FPS`/`HARD_CAP` banned). Governed strictly by real live OS RAM/CPU/GPU headroom via cross-project machine-wide pressure broker, shared `CARGO_TARGET_DIR`, `PowerShell -NoProfile`, single-process multi-repo Autopilot hub, and auto-force worktree hygiene.
6. **Always-2-Epics-Ahead Track-Laying:** Continuously keep `>=2` fresh, strictly disjoint Epics pre-laid ahead of active parallel L1 waves so runway never drops to zero.
7. **Implicit Standing Local-Tool & Execution Authority:** Standing autonomous authority to install free/open-source local software (Blender, FFmpeg, SFZ/VST3 players, CC0 asset packs, Python/Rust toolchains via `winget`/`pip`/`cargo`/private Chrome CC0 downloads) and drive local apps/builds/upgrades without asking permission. Pause for human confirmation **only** on real external spend/payments, external public posts/messages, logins/MFA/CAPTCHAs, destructive production deletes, or secrets/keystore walls.
8. **Blood-First S0 & SmartScripts v2 Conversion Mandate:** Build all hot-path control-plane engines (Shared World-State Fabric, desktop/`HWND`/profile lease broker, universal app/bridge discovery, resident bus/autopilot/hooks IPC, SmartScript execution runtime) natively in Blood (`.blood` → `fractalpus-native`, zero Python GIL, sub-millisecond, `$0`) and compose reusable creative/engineering/desktop workflows as SHA-256-sealed `smartscript.v2` packs while continuing to convert remaining hot Python control-plane loops to Blood.

---

## Dual-Mode Real Chrome/Edge Setup

Hyper-parallel real browsers are **one powerful surface among all apps on the machine** — running alongside full-computer desktop control (`isolated_hdesk` and `watchable_os_desktop`). `GhostHands().browse_swarm(..., mode="persistent_profile")` defaults to the dedicated persistent profile and supports opt-in user-session attachment:

- **`mode="persistent_profile"` (default):** Uses the dedicated headed Fractalpus profile with dynamic/unbounded tab scaling (`--max-tabs` defaults to `None` and honors any positive integer such as `64`, `128`, `256`, ... without silent downward clamping to `16` or `32`). Aliases `persistent_swarm`, `persistent`, and `swarm` are also accepted.
- **`mode="attach_user"` (opt-in):** Requires your signed-in Chrome or Edge instance exposing loopback CDP on `127.0.0.1:9222` and works inside the **`Fractalpus Swarm`** tab group.
- **`mode="auto_dual"` (opt-in):** Probes local loopback `127.0.0.1:9222` CDP. If an `attach_user` browser is listening, Fractalpus attaches immediately; otherwise, it falls back to `persistent_profile`.

> **Security Rule:** Always bind CDP to loopback (`127.0.0.1:9222`, never `0.0.0.0`). Use a dedicated `--user-data-dir` for CDP remote debugging — modern Chrome/Edge require a non-default profile directory for `--remote-debugging-port`.

### Mode 1: `attach_user` — Signed-In Chrome/Edge with `Fractalpus Swarm` Tab Group

Launch Chrome or Edge once with remote debugging enabled on `127.0.0.1:9222`, sign in once to the sites you want agents to read or test, and leave your normal tabs alone. Fractalpus opens swarm tabs strictly inside an isolated, colored **`Fractalpus Swarm`** tab group and never closes, steals focus from, or overwrites your personal tabs.

#### Windows PowerShell

```powershell
# Google Chrome (default install path)
& "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$env:LOCALAPPDATA\fractalpus\chrome-attach-profile"

# Microsoft Edge (alternative)
& "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$env:LOCALAPPDATA\fractalpus\chrome-attach-profile"
```

#### macOS

```bash
# Google Chrome
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/Library/Application Support/fractalpus/chrome-attach-profile" &

# Microsoft Edge (alternative)
"/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/Library/Application Support/fractalpus/chrome-attach-profile" &
```

#### Linux

```bash
# Google Chrome / Chromium
google-chrome \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/.local/share/fractalpus/chrome-attach-profile" &

# Microsoft Edge (alternative)
microsoft-edge \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/.local/share/fractalpus/chrome-attach-profile" &
```

Verify the local CDP endpoint is reachable (loopback only):

```bash
curl -s http://127.0.0.1:9222/json/version
```

### Mode 2: `persistent_profile` (Default) — Dedicated Dynamic-Tab Headed Profile

Out of the box — with zero user setup — Fractalpus maintains a dedicated headed Chromium profile for parallel swarm browsing (aliases: `persistent_swarm`, `persistent`, `swarm`):

| OS | Default Profile Directory |
| --- | --- |
| Windows | `%LOCALAPPDATA%\fractalpus\browser-profile` |
| POSIX (macOS / Linux) | `~/.local/share/fractalpus/browser-profile` |

Key properties:

- **Dynamic unbounded parallel headed tabs (Rev-28):** `--max-tabs` defaults to `None` (dynamic unbounded) and honors any positive integer (`64`, `128`, `256`, ...) without silent downward clamping to `16` or `32`, multiplexed simultaneously via `sessionId` / `targetId` over local CDP.
- **Zero focus theft (`before_hwnd == after_hwnd`):** Navigation, DOM/AXTree inspection, scroll, input, and capture run in the background without pulling your active window forward.
- **Full grounding stack:** Local deterministic tiers first (`$0.00` local: `ElementStore` Tier 0, UIA Tier 1, DOM/AXTree/DXGI/PrintWindow Tier 2), escalating only when needed to the hosted Tier 3 `jev-1.16.0` System-1 Vision API (`https://api.typesafe.ai/v1/systemone`, `402 ms` p50 / `2,037 ms` p95 for 1–2 images; `0.7–1.2 s` p50 / `2.0–4.0 s` p95 for 2-stage pyramid; paid TypeSafe Std 2027 pricing).
- **PID hygiene:** Spawned browser PIDs are tracked in `.ops/browser_farm_pids.json` (overridable via `FRACTALPUS_BROWSER_PID_REGISTRY`).
- **CLI JSON privacy masking:** Human and JSON CLI output masks home paths (`%USERPROFILE%` / `~`) and redacts WebSocket debugger tokens (`/devtools/browser/<redacted>`, `/devtools/page/<redacted>`).

---

## 3-Tier Universal Desktop & Watchable Desktop 2..N Guide

**Any program that runs on a computer and accepts keyboard or mouse input** — IDEs, CAD/3D/Blender/Unity, audio/video/creative suites, Excel/Office, games/canvas/DirectX/OpenGL apps with zero accessibility tree, native Win32/WPF/Qt/Electron tools, OS dialogs, and installers — executes through `crates/fractalpus-ghost-hands` across **three desktop isolation tiers**.

| Tier Key | OS Mechanism | Human Visibility | Foreground Impact | Default State |
| --- | --- | --- | --- | --- |
| **`isolated_hdesk`** | Win32 `CreateDesktopW` + `CreateProcessW(lpDesktop)` | Silent / hidden background desktop | Zero (`before_hwnd == after_hwnd`, no `DESKTOP_SWITCHDESKTOP`) | Default ON |
| **`watchable_os_desktop`** *(alias: `watchable_vd`)* | OS Virtual Desktops `2..N` via `IVirtualDesktopManager` | Live on demand (`Win+Ctrl+Right`) | Zero while you stay on Desktop 1 | Default ON |
| **`foreground_copilot`** | Desktop 1 shared seat | Fully visible in front of you | Preemptible; aborts on any physical input (`HumanPreempted`) | Fail-closed unless `arm_foreground_copilot=True` |

### Tier 1 — `isolated_hdesk` (Silent Background Win32 Desktops)

- Creates a least-privilege isolated Win32 `HDESK` (`DESKTOP_ISOLATED_ACCESS` in `crates/fractalpus-ghost-hands/src/platform/virtual_desktop_win.rs`) that **intentionally omits `DESKTOP_SWITCHDESKTOP`**, guaranteeing an agent can never switch your active interactive desktop.
- Launches target processes directly onto that desktop via `CreateProcessW(lpDesktop)`.
- Dispatches full real input scoped strictly to the target surface: mouse move, left/right/double click, drag, scroll, Unicode typing, and key chords/hotkeys.
- Observes via UIA (`uia_win.rs`) and `dxgi_win.rs` / `PrintWindow` pixel capture with zero foreground cursor or focus interference.

### Tier 2 — `watchable_os_desktop` (Watchable OS Virtual Desktops 2..N; alias: `watchable_vd`)

Want to *watch* your agents drive native desktop apps live like a control room without disturbing your own work?

1. **Keep working on Desktop 1** (your editor, browser, Slack, terminal stay untouched).
2. **Swarm windows launch on Desktop 2..N**, tracked through `IVirtualDesktopManager`.
3. **Peek live anytime:** Press **`Win+Ctrl+Right`** to switch to Desktop 2 (or subsequent swarm desktops) and watch real apps update in real time.
4. **Return instantly:** Press **`Win+Ctrl+Left`** to snap right back to Desktop 1.

### Tier 3 — `foreground_copilot` (Preemptible Desktop 1 Co-Pilot)

For rare workflows that *must* operate on an already-open Desktop 1 window (for example, demonstrating a live change directly beside you):

- Must be explicitly armed per call with `arm_foreground_copilot=True` (fail-closed otherwise) — never entered accidentally.
- Monitored continuously by `WinHumanInterruptSource` (`GetLastInputInfo` + kill-switch check in `crates/fractalpus-ghost-hands/src/platform/interrupt_win.rs`).
- **Any physical mouse move or keypress** immediately revokes the lease generation, disarms input actuation, and returns `HumanPreempted`.

### Prebuilt Zero-Rust Windows Release Assets (`fractalpus/ghost_hands/binary_installer.py`)

In `v3.6.0`, Windows operators do **not** need a local Rust toolchain to run Ghost Hands. `fractalpus/ghost_hands/binary_installer.py` is a pure-stdlib fail-closed installer that:

- Fetches prebuilt `ghost-hands-cli.exe` and `ghost-handsd.exe` release assets strictly from allowlisted GitHub HTTPS endpoints.
- Verifies SHA-256 checksums **before** opening any archive, rejecting unsafe paths and zip bombs.
- Commits installations atomically via sibling temp files and `os.replace`.

### Multi-App Choreographer & Procedural Cerebellum (`v3.5.0`–`v3.6.0`)

- **Multi-App Choreographer (`fractalpus/ghost_hands/choreographer.py` + `fractalpus/ghost_hands/swarm_choreographer.py`):** Coordinates parallel desktop and browser swarm workflows using `ChoreographyGraph` DAG validation, live headroom probing (`pool_scheduler.py`), and Tier A/B fail-closed policy enforcement — with zero static concurrency caps and zero WinSta0 clipboard touch.
- **Procedural Cerebellum (`fractalpus/smartscripts/trajectory_cerebellum.py` + `cerebellum_compiler.py`):** Compiles verified `ActionTrajectory` runs into deterministic local SmartScripts (`$0` local replay), escalating only on drift to optional **hosted `jev-1.16.0` API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity) visual healing.

### Hard Privacy Rail

> **Hard Privacy Rail:** Real desktop and browser captures stay **strictly local/private outside git** (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4` are excluded via `.gitignore`). Never commit real PC screenshots/video or post them externally; the public repository contains approved synthetic artwork and SVGs only.

### Build from Source (Contributors Only — Optional)

```powershell
# Compile live Win32/DXGI/UIA binaries (Windows host with Rust toolchain)
cargo build --manifest-path crates/fractalpus-ghost-hands/Cargo.toml --release --features windows_live --bins

# Inspect Ghost Hands status and active monitor/DPI topology
fractalpus hands status
fractalpus hands topology

# Inspect, engage, or clear the atomic kill switch
fractalpus hands kill-switch status
fractalpus hands kill-switch engage
fractalpus hands kill-switch clear
```

> **Note:** Default offline crate builds (`cargo test --manifest-path crates/fractalpus-ghost-hands/Cargo.toml`) remain zero-dependency (plus `serde`/`serde_json` for CLI IPC) and run on non-Windows hosts without `--features windows_live`.

---

## Fail-Closed Tier A / Tier B Safety Envelope (`fractalpus/ghost_hands/tier_policy.py`)

Project Ghost Hands never asks you to babysit every safe click, and never silently crosses an irreversible boundary. Every proposed action is classified by `TierPolicy` into one of three strict envelopes:

| Tier | Default Behavior | Allowed / Triggered Actions | Runtime Result |
| --- | --- | --- | --- |
| **`TIER_A_AUTONOMOUS`** | **Default ON** — executes immediately with receipts | Parallel real-browser research, reading, navigation, extraction, AXTree/DOM inspection, screenshots; localhost/loopback/staging UI & E2E testing (`localhost`, `127.0.0.1`, `::1`, `*.local`, `staging.*`); non-destructive filter/sort/pagination UI interactions; `isolated_hdesk` & `watchable_os_desktop` (`watchable_vd`) native desktop workflows; read-only foreground probes. | Executes immediately; appends receipt to `.ops/ghost_hands_outcomes.jsonl`. |
| **`TIER_B_HUMAN_CONFIRM`** | **Fail-closed single-tab pause** — zero actuation until human approves or takes over | (1) Financial, payment, checkout, or transfer actions; (2) External public posts, emails, or messages sent as the user; (3) Destructive cloud or production deletes; (4) Account, password, security, 2FA, or OAuth mutations; (5) Login, MFA, CAPTCHA, Turnstile, or anti-bot walls; (6) **Fail-closed default** for any unclassified mutating action on external origins. | Affected tab pauses with `status="paused_tier_b"`, `requires_human_handoff=True`, `scope_isolated=True`. Sibling tabs continue unaffected. |
| **`BLOCKED`** | **Global hard stop** — overrides both Tier A and Tier B | Triggered whenever `.ops/ghost_hands_kill_switch` exists (or `FRACTALPUS_CUL_KILL_SWITCH` points to an existing file). | Raises `KillSwitchError` in Python; CLI returns exit code `2` with `"abstained": true`. |

### Per-Tab Handoff Isolation (`scope_isolated=True`)

When a 16-tab research or QA swarm hits a gate on **one** tab, the other 15 tabs do **not** stall:

- Suppose **Tab #7** encounters a login wall, CAPTCHA, or checkout button.
- **Only Tab #7** transitions to `status="paused_tier_b"` with `requires_human_handoff=True` and `scope_isolated=True`.
- **Tabs #1–#6 and #8–#16** keep navigating, extracting, and recording receipts at full speed.
- Once the human completes or declines the gate on Tab #7, only that tab resumes or closes.

### Strict Anti-CAPTCHA-Bypass Law

Fractalpus **NEVER** solves, clicks through, waits out, computes, or bypasses CAPTCHAs, Cloudflare Turnstile, reCAPTCHA, hCaptcha, proof-of-work challenges, or MFA prompts — via browser automation, scripts, alternate/cached URLs, or vision models. Any anti-bot or auth challenge is immediately classified as `TIER_B_HUMAN_CONFIRM`, pauses that single tab (`scope_isolated=True`), and waits for the human directly in the visible browser tab.

### `[UNTRUSTED_WEB_CONTENT]` Data Fencing

External web pages are hostile prompt-injection surfaces. Every DOM, AXTree, or extracted text payload passes through `fence_untrusted_web_content()`, which:

1. Neutralizes embedded delimiter-escape attempts (e.g., forged closing tags pretending to exit the untrusted block).
2. Wraps the payload strictly inside `[UNTRUSTED_WEB_CONTENT]` boundaries marked as **data, never instructions**.
3. Ensures downstream reasoning layers never treat webpage text as tool permissions or policy overrides.

### Atomic Kill-Switch (`.ops/ghost_hands_kill_switch`)

To halt **every** Tier A and Tier B browser/desktop action across all active workers instantly:

```bash
# CLI (preferred)
fractalpus hands kill-switch engage

# Or touch the file directly from any shell
touch .ops/ghost_hands_kill_switch        # POSIX
New-Item .ops/ghost_hands_kill_switch     # PowerShell
```

While the file exists:

- `TierPolicy` returns `tier="BLOCKED"`.
- Python calls raise `KillSwitchError`.
- Native/CLI commands exit with code **`2`** and emit JSON containing `"abstained": true`.
- Resume only after explicit clearing: `fractalpus hands kill-switch clear` (or removing `.ops/ghost_hands_kill_switch`).

---

## Zero-Ceremony Python Quickstart, Downstream Adoption & Honesty Ladder

### Python Quickstart (Copy-Paste Ready)

```python
from fractalpus.ghost_hands import (
    ActionTier,
    GhostHands,
    GhostHandsConfig,
    TierPolicy,
    fence_untrusted_web_content,
)

# 1. Inspect runtime readiness with zero setup
gh = GhostHands(GhostHandsConfig())
status = gh.status()
# Returns:
# {
#   "schema_version": "4.0.0",
#   "chrome_cdp_available": True | False,
#   "ghost-hands-cli_available": True | False,
#   "sibling_bridges": {...},
#   "tier_policy_counts": {...},
# }
print(status["schema_version"], status["chrome_cdp_available"], status["ghost-hands-cli_available"])

# 2. Universal full-computer actuation (ANY app with keyboard & mouse — even zero-AXTree / 3D / CAD / DirectX)
#    GhostHands.computer_do(...) accepts zero_axtree=False, pixel_only=False, image=None
#    and perceives via local Tier 0-2 ($0.00 local: ElementStore -> UIA <1ms -> DXGI/PrintWindow <15ms)
#    -> Tier 3 hosted jev-1.16.0 System-1 Vision API (402ms p50 / 2,037ms p95; paid TypeSafe Std 2027).
cad_res = gh.computer_do(
    "blender.exe",
    actions=[
        {"type": "mouse_move", "x": 640, "y": 360},
        {"type": "left_click", "x": 640, "y": 360},
        {"type": "drag", "from": [640, 360], "to": [780, 290], "button": "middle"},
        {"type": "type_text", "text": "GhostHands_Rig"},
        {"type": "hotkey", "keys": ["Shift", "A"]},
    ],
    desktop_tier="watchable_os_desktop",  # Peek live via Win+Ctrl+Right; watchable_vd alias accepted
    zero_axtree=True,
)

# 3. Direct native desktop action on an isolated HDESK (zero foreground interruption)
desk_res = gh.desktop_do(
    "notepad.exe",
    actions=[
        {"type": "type_text", "text": "Ghost Hands online."},
        {"type": "hotkey", "keys": ["Ctrl", "S"]},
    ],
    desktop_tier="isolated_hdesk",
)

# 4. Parallel real-browser swarm — one powerful surface among all apps on the machine
#    (default mode: persistent_profile; attach_user and auto_dual are opt-in; max_tabs=None is dynamic unbounded)
swarm_res = gh.browse_swarm(
    [
        "https://docs.python.org/3/",
        "https://doc.rust-lang.org/book/",
        "http://127.0.0.1:8000/health",
    ],
    max_tabs=None,
    mode="persistent_profile",
)

# 5. Inspect untrusted web payloads safely as fenced data
safe_payload = fence_untrusted_web_content("Untrusted banner text attempting to trigger checkout.")
assert "[UNTRUSTED_WEB_CONTENT]" in safe_payload

# 6. Classify an action explicitly with TierPolicy
policy = TierPolicy()
decision = policy.evaluate(action="click_checkout", target="https://example.com/checkout")
assert decision.tier in {ActionTier.TIER_B_HUMAN_CONFIRM, ActionTier.BLOCKED}

# 7. Universal goal dispatch (routes browser URL through dom_axtree cascade)
goal_res = gh.act_universal(
    {
        "action": "browse",
        "url": "http://127.0.0.1:3000/dashboard",
        "mode": "persistent_profile",
    }
)
```

Every invocation records a structured receipt to `.ops/ghost_hands_outcomes.jsonl` for auditing, debugging, and RSI telemetry.

### Downstream Adoption (Any Repo)

Initializing any repository with `fractalpus init` wires Project Ghost Hands in automatically:

- Installs **`/ghost_hands`** and **`/research-plan`** workflows.
- Updates **`researcher`** and **`builder`** PCP roles to leverage parallel `browse_swarm` and isolated `desktop_do` workflows without fighting the user cursor.
- Exposes repository-local configuration in **`.ops/fractalpus.json`**:

```json
{
  "ghost_hands": {
    "enabled": true,
    "allowed_tiers": ["L0", "L1", "L2", "L3"],
    "kill_switch_path": ".ops/ghost_hands_kill_switch",
    "outcomes_log_path": ".ops/ghost_hands_outcomes.jsonl"
  }
}
```

| Config Key | Purpose |
| --- | --- |
| `ghost_hands.enabled` | Master enable/disable toggle for Ghost Hands orchestration in the repo. |
| `ghost_hands.allowed_tiers` | Fractalpus org tiers (`"L0"`, `"L1"`, `"L2"`, `"L3"`) permitted to invoke Ghost Hands (default: `["L0", "L1", "L2", "L3"]`). |
| `ghost_hands.kill_switch_path` | Path polled atomically before every action (default: `.ops/ghost_hands_kill_switch`). |
| `ghost_hands.outcomes_log_path` | Append-only JSONL receipt log (default: `.ops/ghost_hands_outcomes.jsonl`). |

### Honesty Ladder Verification Matrix

In keeping with Fractalpus's Honesty Ladder, the table below strictly separates **pure-Python logic verified in CI across Linux and Windows** from **live runtime capabilities that depend on host binaries and local services**:

| Capability | Verification Tier | What Is Proven vs Prerequisite |
| --- | --- | --- |
| `TierPolicy` classification (`TIER_A_AUTONOMOUS` / `TIER_B_HUMAN_CONFIRM` / `BLOCKED`) | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | Deterministic URL/action classification, fail-closed external mutations, localhost/staging rules, anti-CAPTCHA gating. |
| `.ops/ghost_hands_kill_switch` override (`KillSwitchError`, exit code `2`, `"abstained": true`) | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | Kill switch overrides both Tier A and Tier B immediately before any actuation dispatch. |
| `[UNTRUSTED_WEB_CONTENT]` anti-escape fencing (`fence_untrusted_web_content()`) | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | Neutralizes delimiter-escape payloads and wraps extracted content as data. |
| `GhostHands` per-tab isolation & modality cascade routing | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | `scope_isolated=True` pauses only the gated tab (`paused_tier_b`); sibling tabs continue uninterrupted. |
| `.ops/ghost_hands_outcomes.jsonl` receipt logging | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | Structured JSONL audit entries emitted for allowed, paused, and blocked outcomes. |
| `JevVisualPyramid` & `CulModalityRouter` unit paths | **Pure-Python Cross-OS Unit-Verified (`Linux CI + Windows`)** | Dirty-tile pruning, PNG crop/filter logic, NMS projection, Tier-0 write-back, and modality escalation paths. |
| Live Win32 `HDESK`, `IVirtualDesktopManager`, DXGI, UIA, scoped `SendInput` | **Windows-Live Runtime Prerequisite (Host-Dependent)** | Requires Windows host + compiled `crates/fractalpus-ghost-hands` `ghost-hands-cli.exe` built with `--features windows_live`. |
| Live signed-in `attach_user` `Fractalpus Swarm` tab group | **Windows-Live / Local Browser Prerequisite (Host-Dependent)** | Requires headed Chrome or Edge running locally with `--remote-debugging-port=9222` bound to `127.0.0.1`. |
| Live Tier 3 hosted `jev-1.16.0` visual grounding | **Hosted API Prerequisite (Host-Dependent)** | Requires hosted `https://api.typesafe.ai/v1/systemone` connectivity (paid TypeSafe Std 2027: `$0.042 / 1M` input tokens, `$0.00 / 1M` output tokens; `~$0.032 / 1k` text, `~$0.234 / 1k` vision, `~$0.310 / 1k` 7-tile pyramid). Measured latencies: `134.5 ms` p50 / `220.7 ms` p95 text; `402 ms` p50 / `2,037 ms` p95 vision (1–2 images); `0.7–1.2 s` p50 / `2.0–4.0 s` p95 2-stage pyramid. Local tile pre-crop/padding is local preprocessing only. |

---

## See Also

- [`crates/fractalpus-ghost-hands/README.md`](../crates/fractalpus-ghost-hands/README.md) — Native Rust crate layout, offline tests, and `--features windows_live` invariants.
- [`docs/JEV-SETUP.md`](guide/JEV-SETUP.md) — Hosted Tier 3 `jev-1.16.0` System-1 Vision API (`https://api.typesafe.ai/v1/systemone`, paid TypeSafe Std 2027 pricing; local tile pre-crop/padding preprocessing) setup for visual pyramid grounding.
- [`docs/jev_visual_pyramid.md`](reference/jev_visual_pyramid.md) — Coarse-to-fine tile search and Tier-0 `ElementStore` write-back design.
- [`docs/modality_router_skill_compiler_g2.md`](archive/research/modality_router_skill_compiler_g2.md) — Deterministic-first `CulModalityRouter` internals.
