# Ghost Hands Workloads: 7 Universal Stories

No special slash commands, no manual mode switching, and no hijacking your mouse or keyboard. Just ask for what you want in plain English—Ghost Hands handles GUI, desktop, and browser work autonomously while you stay focused in your own workspace.

---

## How Autonomic Ghost Hands Works

Whenever you send a normal prompt that involves visual inspection, native desktop software, or a live browser, **Ghost Hands** engages automatically:

1. **S0/S1 Intent Reflex** — The fast intent router detects GUI, visual, browser, or desktop cues in your natural-language prompt and selects the right execution lane without requiring any manual trigger.
2. **Watchable PiP Preview** — A compact, always-optional Picture-in-Picture preview surfaces live progress so you can glance at what Ghost Hands is doing without switching windows.
3. **Isolated `HDESK` & Browser Tab-Group Leases** — Native desktop actions run inside an isolated Windows desktop (`HDESK`) lease, and browser actions run inside a dedicated tab-group lease. Your foreground window focus and hardware cursor stay yours (`focus_stolen: false`, `cursor_stolen: false`).
4. **Tier-A Autonomous vs. Tier-B Hard Wall Pauses** —
   - **Tier A** executes safe, reversible automation autonomously (navigation, layout checks, non-destructive edits, local exports, renders, and verification captures).
   - **Tier B** pauses cleanly at the exact action or tab when it hits a hard wall—payments, billing changes, external publishes/messages, destructive mutations, or login/MFA/CAPTCHA prompts—hands control to you, and resumes only after you confirm.
5. **Local-Only Privacy Rail** — Screenshots, diffs, and verification captures stay strictly on your local machine under `.ops/captures/prove_live/` (gitignored by default) and are never committed or posted externally.

---

## 1. Creative Audio / DAW

> *"Normalize the lead vocal track to -14 LUFS, route the backing harmonies through a shared reverb bus, and export separate dry and mastered stems to my project output folder."*

*(Applies to any desktop DAW or audio editor, e.g., REAPER, Audacity.)*

- **How Ghost Hands activates automatically:** The S0/S1 intent reflex spots audio-mixing, track-routing, and stem-export intent targeting a native desktop app, spins up a Ghost Hands lane, and opens a Watchable PiP preview showing the mixer and render dialog.
- **Isolation & safety posture:** Runs in an isolated `HDESK` desktop lease with zero focus theft—keep typing, browsing, or taking a call while tracks normalize and render. Destructive overwrites of original raw takes are avoided; outputs write to a separate target folder.
- **Verifiable receipt / output:** Exported dry/mastered stem file paths, measured loudness targets, render completion capture saved locally under `.ops/captures/prove_live/`, and SHA-256 hashes of the rendered stems.

---

## 2. 3D / Design / Video

> *"Open the latest project scene, switch between the front, quarter, and overhead camera angles, render PNG previews at 1080p, and export the final overlay asset pack."*

*(Applies to any 3D suite, design tool, or broadcast studio, e.g., Blender, Figma, OBS.)*

- **How Ghost Hands activates automatically:** S0/S1 detects visual rendering, scene/camera switching, and asset-export intent, attaches automatically without a manual command, and streams keyframe progress to the Watchable PiP preview.
- **Isolation & safety posture:** Uses an isolated `HDESK` lease for native tools (and a dedicated browser tab-group lease when exporting from web-based design apps) so heavy viewport updates and modal export dialogs never steal your cursor or foreground focus.
- **Verifiable receipt / output:** Timestamped render files per camera angle, exported asset bundle listing, local visual inspection captures in `.ops/captures/prove_live/`, and render status/error-free exit checks.

---

## 3. Live Full-Stack Web QA

> *"Open the staging web app on both desktop and mobile viewports, walk through the sign-up and form-submission flows, check for broken layouts or overlapping text, and confirm there are zero console or network errors."*

*(Applies to any local or staging web application in a real browser.)*

- **How Ghost Hands activates automatically:** S0/S1 recognizes live browser navigation, responsive viewport checks, and visual/console verification intent, automatically provisioning a Ghost Hands browser lane with a Watchable PiP preview cycling through desktop and mobile views.
- **Isolation & safety posture:** Runs inside an isolated browser tab-group lease so your active tabs and scroll position remain untouched. Tier-A runs read-only checks and safe test-form submissions autonomously; if a flow hits a real login, MFA, CAPTCHA, or live payment gate, Tier-B pauses that single tab for your input while keeping other checks clear.
- **Verifiable receipt / output:** Pass/fail checklist covering desktop and mobile viewports, console/network error counts, full-flow status summary, and local viewport captures under `.ops/captures/prove_live/`.

---

## 4. Local Desktop Productivity

> *"Update the quarterly summary sheet formulas, highlight rows missing status notes, export the report and linked reference notes as PDFs, and bundle them into the review folder."*

*(Applies to any office, knowledge, or document app, e.g., LibreOffice Calc, Obsidian, PDF viewers.)*

- **How Ghost Hands activates automatically:** S0/S1 detects spreadsheet/document editing, annotation, and batch PDF export intent across local GUI apps, launching Ghost Hands autonomously with a Watchable PiP preview of the document window.
- **Isolation & safety posture:** Executes inside an isolated `HDESK` desktop lease with zero focus theft. Source files are preserved intact before batch export, and any external sharing or permanent deletion prompt triggers a Tier-B Hard Wall pause.
- **Verifiable receipt / output:** Generated PDF file list with page counts and sizes, formula-recalculation verification, local before/after capture stored in `.ops/captures/prove_live/`, and file-level SHA-256 digests.

---

## 5. SaaS Cloud Dashboard Ops with Tier-B Handoff

> *"Log into the staging workspace if already authenticated, update the campaign draft settings, upload the approved banner asset, and prepare the plan upgrade—stop before confirming billing or hitting publish so I can review."*

*(Applies to any web-based SaaS console, cloud dashboard, or publishing platform.)*

- **How Ghost Hands activates automatically:** S0/S1 identifies multi-step browser dashboard operations paired with sensitive final actions, launches a Ghost Hands browser lane automatically, and opens the Watchable PiP preview so you can watch the draft get prepared in real time.
- **Isolation & safety posture:** Uses an isolated browser tab-group lease with strict **Tier-A -> Tier-B handoff**: Ghost Hands completes all reversible preparation autonomously, then triggers a clean **Tier-B Hard Wall pause** right before payment/billing confirmation, live publish, or any login/MFA/CAPTCHA gate. It waits for your explicit confirmation and resumes from the paused state—never guessing past a boundary.
- **Verifiable receipt / output:** Exact summary of staged edits, explicit pause reason and URL/screen state recorded before handoff, confirmation timestamp after resume, and local-only pre-/post-confirmation captures under `.ops/captures/prove_live/`.

---

## 6. Parallel Multi-Desktop Swarms

> *"Run three checks at the same time: verify our desktop app's settings dialog in an isolated desktop, inspect the mobile pricing page in the browser, and export the release summary PDF—without interrupting my editor."*

*(Applies whenever multiple independent GUI and browser tasks can run concurrently.)*

- **How Ghost Hands activates automatically:** S0/S1 detects multi-lane desktop and browser intent and fans out concurrent Ghost Hands workers automatically, presenting live status in the Watchable PiP preview without needing manual orchestration commands.
- **Isolation & safety posture:** Each lane receives its own **disjoint `HDESK` desktop lease or browser tab-group lease**. Lanes never fight over the same window, clipboard, or cursor—maintaining zero focus theft (`focus_stolen: false`, `cursor_stolen: false`) across every concurrent worker. If one lane hits a Tier-B Hard Wall pause, only that lane pauses while the sibling lanes finish cleanly.
- **Verifiable receipt / output:** Per-lane completion receipts bundled with isolation telemetry, artifact paths, and local captures organized under `.ops/captures/prove_live/`.

---

## 7. Native App Regression QA

> *"Launch the desktop build, step through the File, View, and Settings menus using both clicks and keyboard shortcuts, compare the rendered layout against our baseline screenshots, and report any visual regressions with artifact hashes."*

*(Applies to any native desktop application on Windows.)*

- **How Ghost Hands activates automatically:** S0/S1 detects native UI traversal, hotkey verification, and visual diff intent, automatically engaging a Ghost Hands native lane with a Watchable PiP preview tracking each menu and dialog transition.
- **Isolation & safety posture:** Runs completely inside an isolated `HDESK` desktop lease so synthetic menu clicks and keyboard shortcuts stay confined to the target app and never leak into your active window or interrupt your typing.
- **Verifiable receipt / output:** Menu/hotkey traversal matrix, visual diff results against baseline frames, local captures stored under `.ops/captures/prove_live/`, and SHA-256 hashes of every compared artifact.

---

## Verify Live Behavior

Run the built-in live proof check to confirm Ghost Hands isolation, capture hygiene, and both native and browser execution paths on your machine:

```bash
fractalpus hands prove-live --json
```

Expect a machine-readable receipt containing:

- **`verification_status`** — Overall pass/fail status of the live proof run.
- **`focus_stolen`** — Confirms your foreground window focus was never taken (`false`).
- **`cursor_stolen`** — Confirms your hardware cursor was never moved (`false`).
- **`native_proof`** — Receipt for the isolated `HDESK` native desktop check and its local capture metadata.
- **`browser_proof`** — Receipt for the isolated browser tab-group check and its local capture metadata.

All local verification captures are written under `.ops/captures/prove_live/` (strictly gitignored). Every Ghost Hands run also appends an auditable outcome record to `.ops/ghost_hands_outcomes.jsonl` so you can inspect historical pass rates, isolation checks, and Tier-B pause events over time.
