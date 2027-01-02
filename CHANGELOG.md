# Changelog

All notable changes to **Fractalpus** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [5.21.87] - 2027-01-02

**P0 100%-Green Crucible Final (`Epic #10077`: `CRUC-F1..F9B`) & Epistemic Integrity (`Epic #10113`: `EI-1..EI-5`)** shipping **14 merged commits** since `v5.21.86`!

### Fixed & Hardened — P0 100%-Green Crucible Final (`Epic #10077`)
- **Blocking Windows Live Release Gate & `main` CI Restoration (`CRUC-F6 #10103`, `CRUC-F7 #10111`, `CRUC-F8 #10110`, `CRUC-F9A #10112`, `CRUC-F9B #10122`):** Wired blocking `verify-windows-live-install-upgrade` (`windows-latest`) and core selftest gates into `release.yml` and `ci.yml`; restored `gh_board.py --self-test` and `guard_universal_safety.py --self-test`; cleared `sys.path.insert`/bare `scripts` imports and reconciled packaging, codex hook parity, and topology defaults.
- **Fast Windows Upgrade Swap, Crystallizer, SmartScripts DAG & CI-Triage Held-Rail Guards (`CRUC-F1-R2 #10121`, `CRUC-F3-R2 #10104`, `CRUC-F4 #10105`, `CRUC-F5-R2 #10106`):** Excluded non-runtime dirs and added EXDEV fallback in `plugin_recovery` for `<2s` Windows swap; wired SmartScripts auto-reconciliation and strict DAG write guard; emitted real executable `v1.py` and sealed `v1.manifest.json` in crystallizer; detected held `immutable_rail_modified` in `ci-triage`.

### Fixed & Hardened — Epistemic Integrity (`Epic #10113`)
- **Honest SmartScripts, Ledger, Crystallization, Capability Probes & Escalation Defaults (`EI-1..EI-5`: `#10124`, `#10125`, `#10126`, `#10120`, `#10123`):** Enforced truthful callable/step semantics and operational-vs-outcome separation; added unmeasured-savings gate and recommender quarantine in capability ledger; blocked crystallization reward-hacking on unverified and probe-only trajectories; enforced honest hands/creative packs and capability probes; restored advisory escalation default, custom-hook merge, and `objective_status` honesty.

## [5.21.86] - 2027-01-02

**Crucible B & Live Windows Upgrade/Install Cures (`Epic #10064`), Round-2 Emergent Onboarding Refinements (`Epic #10062`), & Live RSI Cures / Cellular Decomposition (`Epic #10050` `SING-43`, `SING-44B`)** (**42/42 consecutive published green micro-releases!**) shipping **9 merged commits** since `v5.21.85`!

### Fixed & Hardened — Crucible B & Live Windows Upgrade/Install Cures (`Epic #10064`)
- **Crucible B & Live Windows Upgrade/Install Cures (`Epic #10064`: `CRUCB-1..4`, `#10070`, `#10071`, `#10073`, `#10072`):** Cured Windows `stage=swap` 60s timeout in `upgrade --local-main` with fast robocopy/incremental mirror fallback (`CRUCB-1 #10065`); staged `install --mode copy` with `shutil.copy2` to avoid NTFS fsync storms (`CRUCB-2 #10066`); cured crystallizer starvation and S2 telemetry bug (`CRUCB-3 #10067`); cured Crucible B Loop 4 native routing hit rate with honest memo/cache and recency window (`CRUCB-4 #10068`).

### Added & Refined — Round-2 Emergent Onboarding (`Epic #10062`)
- **Round-2 Emergent Onboarding Refinements (`Epic #10062` / `#10063` / `#10069`):** Applied 4 post-eval emergent onboarding refinements.

### Fixed & Refactored — Live RSI Cures & Cellular Decomposition (`Epic #10050`)
- **Live RSI Cures & Cellular Decomposition (`Epic #10050` `SING-43`, `SING-44B`: `#10059`, `#10058`, `#10060`, `#10061`):** Cured `capability_ledger` lock `TimeoutError` with atomic per-PID spooling (`SING-43A`); added transient git ref-lock retry in `merge-closeout` (`SING-43B`); disabled `pytest-xdist` on Windows targeted `pre-pr-verify` runs (`SING-43C`); strangler-fig decomposed `repo_graph` into cohesive `repo_graph_cells` (`SING-44B`).

## [5.21.85] - 2027-01-02

**Emergent Human-Centered Onboarding (`Epic #9999`), Runtime/Upgrade/Autopilot & Native-Routing Cures (`Epic #10000`), Cold-Wheel Crucible & Release-Parity Cures (`Epic #10014`), Pure-Blood S0 (`SING-16B`) & SmartScripts/Epistemic Wave (`SING-39/40`, Wave-8)** (**41/41 consecutive published green micro-releases!**) shipping **22 merged commits** since `v5.21.84`!

### Added & Wired — Emergent Onboarding (`Epic #9999`), SmartScripts, Epistemic Integrity & Pure-Blood S0
- **Emergent Human-Centered Onboarding (`Epic #9999`: `EMERG-1..4`, `#10042`):** Replaced static menu-driven onboarding with a personalized, emergent human-centered onboarding engine.
- **SmartScripts, Epistemic Integrity & Pure-Blood S0 (`#10047`, `#10046`, `#10045`, `#10044`, `#10043`, `SING-16B #10034`, `SING-40 #10036/#10030/#10033/#10027`, `SING-39 #10038/#10039/#10031/#10028`):** Enforced Honesty Ladder & SHA-384 provenance in shift handoffs; wired closed-loop deopt auto-healer to canary pack rollout; added anti-vanity non-plumbing ROI attribution; bridged CI failure digests to cement-free gate proposals; quarantined phantom-completion organs; added pure-Blood S0 `organ_graph_s0` crate; live-wired 3-gear `exorcise-fast`, `update-and-verify`, dynamic `guide` superpower navigator, and `plan-to-board`; cured 32 silent-zero bus handlers and decomposed `check_organ_wiring`, `ghost_hands_research_scout`, and `rsi_metrics` into cell packages.

### Fixed & Hardened — Runtime, Upgrade, Autopilot, Cold-Wheel Crucible & Release-Parity (`Epic #10000`, `Epic #10014`)
- **Runtime, Upgrade, Autopilot & Native-Routing Cures (`Epic #10000`: `P0-RUC-1..4`, `#10029`, `#10037`, `#10032`, `#10026`):** Cured post-staging CPU spin in `upgrade --local-main` with dead-PID lock reaping & stage timeouts; cured `ci-unblock` flaky marker scan; added non-blocking async repo tick dispatch curing 240s autopilot hub stalls; emitted honest native cutover engine tags & live route receipts.
- **Cold-Wheel Crucible & Release-Parity Cures (`Epic #10014`: `#10041`, `#10035`, `#10040`):** Cured cold stripped-PATH pip debris timeout, checksum conflict, and canary 0/5 (`CRUC-1`); exposed wheel site-packages to `-S/-I` hooks on cold repos; taught `release-parity --local-parity` to discover all `ISO4` Pythons and match platform-qualified `SHA256SUMS.txt` entries.

## [5.21.84] - 2027-01-02

**ALL 3 Founder P0 Truth & Meta-Meta Epics 100% Merged (`#9946`, `#9959`, `#9966`), Singularity Cellular Wave (`SING-37`, `SING-38`) & Pure-Blood S0 (`SING-16A`)** (**40/40 consecutive published green micro-releases!**) shipping **14 merged commits** since `v5.21.83`!

### Fixed & Wired — ALL 3 Founder P0 Truth & Meta-Meta Epics (`#9946`, `#9959`, `#9966`)
- **Onboarding Truth Epic (`#9946` — `ONB-TRUTH-2/4/5`):** Fixed 5 cold-wheel onboarding CLI ergonomics failures (`#9973`), cured sub-second `lock.pip_debris` and downstream `live_probes` deadlocks (`#9985`), and guaranteed `*_cells` wheel inclusion with truthful `llms.txt` counts (`#9984`).
- **SmartScripts Real-ROI Epic (`#9959` — `SS-REAL-2/3`):** Hardened 5 daily-driver 3-gear fleet SmartScripts (`#9989`) and wired daily-driver SmartScripts into default PCP roles and sniper launch defaults (`#9980`).
- **Meta-Meta Anti-Slop Epic (`#9966` — `MM-1..4`):** Added executable docs & cold-wheel isolated end-user gate (`#9992`), zero-silent-zero AST gate curing 6 modules (`#9986`), SmartScript & CLI shelfware exorcism tool with 1-in-1-wired gate (`#9990`), and silent-stall watchdog + post-release local-parity gate (`#9988`).

### Accelerated & Refactored — Singularity Cellular Wave (`SING-37`, `SING-38`) & Pure-Blood S0 (`SING-16A`)
- **`<1ms` Cached Config & Strangler-Fig Decomposition (`SING-37`, `SING-38`):** Extracted `config_loader` into `config_cells` with `<1ms` mtime/size/env cache (`#9987`); decomposed `daemon_supervisor` into `supervisor_cells` (`#9991`), `dirty_install_healer` (`#9978`), and `speciation_engine` into `speciation_cells` (`#9976`).
- **Pure-Blood S0 (`SING-16A #9765` / `#9940`):** Added pure-Blood S0 `theater_guard_s0` crate.

## [5.21.83] - 2027-01-02

**P0 Local Auto-Upgrade Cure (`#9904`), Onboarding Truth (`ONB-TRUTH-1/3`), SmartScripts Real-ROI (`SS-REAL-1/4`), Compounding Hardening (`COMP-1..5`), & 4 Full Epics Closed (`SING-31/32/33/36`, `SING-20A`, `SING-38A/B`)** (**39/39 consecutive published green micro-releases!**) shipping **24 merged commits** since `v5.21.82` (and removing **8,510+ dead LOC**)!

### Fixed & Unblocked — P0 Upgrade Canary (`#9904`), Onboarding Truth (`ONB-TRUTH-1/3`) & CI Hygiene (`#9899`)
- **Stripped-`PATH` Hook Auto-Upgrade Cure (`#9904` / `#9956`):** Rewrote chained bare `PATH` commands to quoted absolute paths so staged plugin canaries and local auto-upgrades pass fail-closed under minimal/stripped `PATH`.
- **Onboarding Truth & Wheel-Safe 6-Harness Wiring (`ONB-TRUTH-1 #9975`, `ONB-TRUTH-3 #9979`):** Polished `README.md` copy-paste fence with accurate CLI/PEP 668 guidance and made 6-harness auto-wiring wheel-safe and idempotent.
- **Main CI Regression Cure (`#9899` / `#9953`):** Resolved 3 main pytest regressions.

### Added & Wired — SmartScripts Real-ROI (`SS-REAL-1/4`), Live Compounding (`COMP-1..5`) & Autonomous Worktree GC (`SING-32`)
- **SmartScripts Honesty & Reflex Auto-Graduation (`SS-REAL-1 #9981`, `SS-REAL-4 #9982`):** Removed vanity plumbing scoreboard, fixed `_infer_gear`, filtered noisy reflex drafts, and wired `reflex_drafts/` auto-graduation into the crystallizer.
- **Live Compounding Hardening (`COMP-1..5 #9941..#9945`):** Added composition DAG acyclicity & idempotent reconciliation, persisted honest `RoleOutcomeV1` rows on every retire, added idempotent `.ops/specialization` reconciler, OS-aware route budget & warm native cache with Loop 4 receipts, and wired `--force-while-active` into `fractalpus upgrade`.
- **Autonomous Worktree GC, Orphan Reaping & RAM Backpressure (`SING-32A #9957`, `SING-32B #9952`, `SING-32C #9954`):** Autonomous post-merge/post-retire sniper worktree & branch GC, host RAM backpressure + exact-PID orphan tree reaping, and single-pass orphan reap / stale lock healing / pool recycling.

### Accelerated & Exorcised — Singularity Wave (`SING-20A/31B/33A-C/36A-C/38A-B`)
- **O(1) Bus, Lazy CLI & Cached Doctor (`SING-36A #9960`, `SING-36B #9972`, `SING-36C #9977`):** O(1) config lookup with zero telemetry write storms, lazy `doctor_cells` exports & indexed `cli_cells` resolution, and cached `powershell_profile`, `worktree.stale_merged`, and `split_brain` checks.
- **Cellular Strangler-Fig & Dead-Script Exorcism (`SING-20A #9894`, `SING-31B #9917`, `SING-33A #9958`, `SING-33B #9965`, `SING-33C #9955`, `SING-38A #9967`, `SING-38B #9974`):** Removed 9 dead benchmark & crucible scripts (`-8,510` net LOC) and decomposed `hands_cmd`, `oracle_gate.py`, `ledger.py`, `self_host_dogfood`, `role_overlay`, and `proof_verifier` into clean cell packages.

## [5.21.82] - 2027-01-02

**5 Full Epics Closed (`FB-1..4 #9861`, `COMP-2 #9851`, `SING-27A/B #9817`, `SING-34A/B #9874`, `SING-35A/B #9878`), Continuous Micro-Release Cadence (`#9896`), & Singularity Strangler-Fig Wave (`SING-18C/30A-C/31A/31C/33D`)** (**38/38 consecutive published green micro-releases!**) shipping **20 merged commits** since `v5.21.81`!

### Fixed & Hardened — Fleet Bug Bash (`FB-1..4 #9861`) & Native Wire-Mesh (`SING-27A/B #9817`)
- **Upgrade, Bus & SmartScript Fleet Hardening (`FB-1 #9905`, `FB-2 #9907`, `FB-4 #9906`):** Preserved custom `shift_budgets` with `defer_on_active_shifts=True` default and hardened manifest/binary sync; cured closed-issue 300s cache, sniper pool claim, and `disk_floor_gate`; added `fleet_heal` circuit breaker, `<2s` capped handoffs, and `tablets_federated __init__`.
- **Native Autopilot & Wire-Mesh Fast Path (`SING-27A #9913`, `SING-27B #9908`):** Cut over `autopilot status`/`tick` CLI dispatch to the native fast-path cell and added a bounded-timeout native breaker with honest telemetry in `wire_mesh.py`.
- **Graveyard Hygiene & Memory Facade Parity (`SING-31C #9914`, `SING-18C #9919`):** Normalized ephemeral worktree scars, classified failure categories, and deduplicated scars on recall; preserved facade monkeypatch & subprocess parity in `memory_cone_cells`.

### Added & Verified — Compounding Loops (`COMP-2`, `SING-34A/B`), Fleet Radar (`SING-35A/B`), MCP Lazy Tools (`SING-31A`) & Auto-Release Rail (`#9903`)
- **Live Compounding Crucible & SmartScript Evolution (`COMP-2 #9892`, `SING-34A #9909`, `SING-34B #9911`):** Added unmocked `COMP-2` live compounding loop crucible, wired deterministic shadow-replay verification into the SmartScript crystallizer, and closed the SmartScript ROI-to-role evolution feedback loop.
- **Fleet Radar, Ghost Hands Checkpoints, Lazy MCP Tools & Continuous Release Rail (`SING-35A #9910`, `SING-35B #9912`, `SING-31A #9915`, `#9903`):** Added living fleet bottleneck, RAM/worktree & ROI radar to HUD/status; deterministic zero-delta retry escalation and atomic session checkpoints for Ghost Hands; lazy MCP tool-group dispatcher & structured remediation hints; and the continuous micro-release cadence rail.
- **Onboarding & Consent Clarity (`#9918`):** Clarified Fractalpus installation and consent process in `README.md`.

### Refactored — Cellular Strangler-Fig Decomposition (`SING-18C`, `SING-30A/B/C`, `SING-33D`)
- **Cell Extraction & Reachability (`SING-18C #9916 #9919`, `SING-30A #9897`, `SING-30B #9900`, `SING-30C #9902`, `SING-33D #9901`):** Strangled `memory_cone_injector.py`, `capability_discovery`, `compat_shim.py`, and `reflex_harvester` into focused cell packages and extended reachability tracing across 5 dynamic cellular registries.

## [5.21.81] - 2027-01-02

**Operation Singularity Wave 2 & 3 (`SING-4C/10B/11/12/15A/18B/19/20/24B/29`), Live Compounding Wiring (`WIRE-1..4 #9844`, `COMP-1`, `FB-3`), Consent-First Onboarding (`ONB-1..5 #9893`) & Podcast GPU Cure (`POD-GPU-1/2`)** (**37/37 consecutive published green micro-releases!**) shipping **34 merged commits** since `v5.21.80`!

### Added & Improved — Consent-First Onboarding (`ONB-1..5`) & Live Compounding (`WIRE-1..4`, `COMP-1`, `FB-3`)
- **Consent-First, Read-Only-First Onboarding (`ONB-1..5 #9840 #9841 #9843 #9846 #9868 #9893`):** Overhauled `README.md`, `llms.txt`, `AGENT-SETUP.md`, `FIRST-5-MINUTES.md`, `AGENT-ONBOARDING-INTERVIEW.md`, and `fractalpus start` / skills UX with 1-click consent-first, read-only-first agent onboarding and zero raw internal syntax leaks.
- **Live Compounding & Telemetry Wiring (`WIRE-1..4 #9845 #9847 #9848 #9849`, `COMP-1 #9852`, `FB-3 #9864`):** Repo-stack squad guard & live retire outcome hooks, live S0/S1/S2 SmartScript telemetry & baseline reconciliation, native routing `--model` cutover & overdrive floor + post-wave crystallization, private-repo cloud CI billing shield & local runner setup, live `COMPOUNDING_VITALITY` gate, and unstuck Thompson bandit + unified `models show`.
- **Podcast GPU & Grounded Context (`POD-GPU-1/2 #9784 #9785`):** Honest `None` `gpu_available` reporting with `deep_import=True`, automatic grounded repo context gathering, and `probe-tts --fast`.

### Accelerated & Exorcised — Operation Singularity Wave 2/3 (`SING-4C..29`)
- **Sub-5s Launch, 40ms Native Status & Fast Cold Imports (`SING-15A #9763`, `SING-19B/C #9810 #9811`, `SING-29A/B #9823 #9827`, `SING-12A/B/C #9778 #9781 #9782`):** Pure-Blood `shift_card_scan_s0` wired into `fractalpus-native status --json`, parallel cached `gh_binding` & concurrent finalize in `launch-one`, graveyard stat+TTL guard caching, zero eager I/O in `fractalpus/__init__.py`, and broken circular import chains via PEP 562 lazy facades.
- **Monolith Strangler-Fig & Dead-Code Exorcism (`SING-4C #9736`, `SING-11A/B #9768 #9771`, `SING-18B #9804`, `SING-20B/C #9806 #9809`, `scar_cells #9773`):** Strangled `ssdepot_client.py`, `fleet_ops.py`, `causal_replay.py`, and `scar_compiler.py` into clean cell packages; removed unreachable sovereign bridges, `incident_postmortem_synthesizer`, and 6 zero-caller `board_cells`/`bus_cells` orphans (`-5,554+` LOC).
- **Native Reliability & Hygiene (`SING-10B #9762 #9842`, `SING-24A/B #9796 #9797`, `doctor #9808`):** Preserved redacted stderr tail & `binary_sha256` on native fallback, wired `native-hygiene` into `pre-pr-verify`, fixed `depot verify` version resolution, and bounded `doctor` pip debris scanning with parallel dual-CLI probes.

## [5.21.80] - 2027-01-02

**P0 `AUTO-HANDOFF-CURE #9742` (4/4), Operation Singularity Wave 1 (`SING-2/3/4/5/6/7/10A/15B`), Real-RSI `5/6/7/8`, P0 Security `RSI-8A` & Pure-Blood `cards_index_s0` (`HYP-2`)** (**36/36 consecutive published green micro-releases!**) shipping **43 merged commits** since `v5.21.79` (removing **22,500+ dead LOC**)!

### Fixed — P0 `AUTO-HANDOFF-CURE #9742` (4/4) & P0 Security (`RSI-8A`)
- **`AHC-1` Staleness Union & Hard-Gate (`#9745`, `#9776`):** Active union triggers, compaction #1 hard-gate, unknown diagnostic & banner parity.
- **`AHC-2` Calibrated Shift Budgets (`#9746`, `#9756`):** Realistic watermarks across config, defaults & watchdog.
- **`AHC-3` `<10s` Fast Lossless Shift Handoff (`#9747`, `#9786`):** Bounded lossless shift handoff synthesis.
- **`AHC-4` Pure-Blood PreInvocation Staleness Parity (`#9749`, `#9755`):** Native Blood staleness guard parity wired into `fractalpus-native`.
- **`RSI-8A` P0 Security (`#9706`, `#9751`):** Fail-closed `fractalpus depot verify` on forged, tampered, or unsigned FIPS 205 packs.

### Added, Accelerated & Exorcised — Operation Singularity Wave 1 & Real-RSI `3..8`
- **Native Blood `cards_index_s0`, Build-SHA Stamp & Binary Store (`HYP-2 #9713`, `SING-7A/B #9737 #9753`, `SING-15B #9788`):** Pure-Blood `cards_index_s0` crate (`cards-index`/`retire-index`), single content-addressed binary store, native build-SHA version stamp & telemetry parity, and `status_reader`/`install_status_cell`/`org_bus` native bridge.
- **Massive Dead-Code Exorcism (`SING-4A/B #9752 #9754`, `RSI-3C #9687`, `RSI-5C #9779`, `RSI-6C #9710`):** Removed unreachable `crystallizer/**`, `tablets_federated/**`, legacy Stage-A proof/telemetry scripts, and dead benchmarks (`-22,500+` LOC).
- **10x–80x Speedups (`SING-2A/B/C #9772 #9739 #9780`, `SING-10A #9787`, `RSI-3A #9685`, `RSI-5A #9711`, `RSI-6B #9709`, `HYP #9686`):** `org_bus` cached dispatch index, `launch-one` `88.9s -> 4.8s`, `anti_theater_guard` 80x speedup, `autopilot_hub.pid` cold-boot race fix, and lazy CLI imports.
- **Shift-Left Quality, Canonical `write-done` & Real-RSI (`SING-3A/C #9774 #9775`, `SING-5B #9740`, `SING-6B/C #9769 #9743`, `RSI-4..8`):** Pre-PR `anti_theater_guard`, canonical schema v2.0 `write-done` & drainer, real bandit learning loop, pre-push CI bounce guards, `hygiene-scan` `python -I` fix (`RSI-8B #9750`), and `outcome_hooks` ImportError cure (`RSI-8C #9732`).

## [5.21.79] - 2027-01-02

**`wheel_subpackage_parity` Cure (`#9581`), Windows UTF-8 `status` Fix (`#9585`), `SendMessage` 404 Recovery (`BH-16A`), `BH-9` (3/3), `BH-12C`, `BH-16B` & `BH-17` (3/3)** (**35/35 consecutive published green micro-releases!**) shipping **10 merged commits** since `v5.21.78`!

### Fixed — Packaging, Windows UTF-8 Safety & Bus Reliability
- **`fractalpus/arena/__init__.py` (`#9578`, `#9581`):** Restored `wheel_subpackage_parity` (`PASS`) in `fractalpus census`.
- **Windows CP1252 `0x97` Em-Dash Fix (`#9584`, `#9585`):** Replaced non-ASCII em-dashes in `fractalpus/mission_control/tui.py` Health Verdict lines emitted by `fractalpus status` with plain ASCII `-`.
- **`BH-16A` `SendMessage` HTTP 404 Recovery (`#9569`, `#9582`):** Eliminated silent inbox drop on `SendMessage` HTTP 404 responses.

### Added & Accelerated — `BH-9` (3/3), `BH-12C`, `BH-16B` & `BH-17` (3/3)
- **`BH-9B` & `BH-9C` (`#9528` `#9567`, `#9529` `#9549`):** Fast atomic skills & command registry index cache and zero-copy per-launch `PreDispatchSnapshot` caching (completing **`BH-9` 3/3**).
- **`BH-12C` Strangler-Fig `peer_reviewer.py` (`#9542`, `#9562`):** Modular decomposition of `scripts/peer_reviewer.py`.
- **`BH-16B` Lazy MCP `http.server` (`#9570`, `#9576`):** Lazy-loaded `http.server` in `session_multiplexer` and `http_transport`.
- **`BH-17A`, `BH-17B` & `BH-17C` (`#9573` `#9579`, `#9574` `#9577`, `#9575` `#9580`):** Offline 30-second wow experience (`demo`/`start`), plain-English CLI error recovery hints, and offline `depot doctor` PQC readiness check (**Epic `BH-17` 3/3**).

## [5.21.78] - 2027-01-02

**Beyond Horizon Wave 1+2 Complete (`BH-1..BH-8`) + P0 Release Gate Cure (`#9505`) + P1 `CL2 #9394` `claude -p` Defect-Zero Cure** (**34/34 consecutive published green micro-releases!**) shipping **26 merged commits** since `v5.21.77`!

### Fixed — P0 Release Gate Unblock (`#9505`, `#9527`) & Windows Reliability (`BH-2B`, `BH-4`)
- **P0 `#9505` (`#9527`):** Re-exported `_seed_manifest_payload` from `fractalpus.smartscripts.fleet_ops` and eliminated cold-import lock contention causing isolated-venv `doctor` timeouts (`mcp_smartscripts.py`, `native_blood.py`, `doctor_cmd.py`).
- **`BH-2B` Universal BOM-Safe JSON & Atomic Config Writes (`#9477`, `#9499`):** `utf-8-sig` JSON reader and atomic non-wiping config writes.
- **`codex_astra` Windows `.cmd`/`.bat` Shim & UTF-8 Stdin Fix (`#9466`, `#9492`):** Wrapped Windows batch shims safely with UTF-8 stdin piping.

### Added & Accelerated — Beyond Horizon `BH-1..BH-8`
- **`BH-1` Native Cutover & 100x Bus Cold-Start (`#9465` `#9504`, `#9468` `#9519`, `#9470` `#9506`):** SHA-256 verified `.ops/native` cutover, lazy `org_bus` bootstrap (`3,414ms -> 33.9ms`), and deferred retire scans.
- **`BH-2A` Parallel Multi-Python Upgrade (`#9476`, `#9501`):** Parallel 4-Python upgrade with wheel SHA-256 skip and user-global lock.
- **`BH-3` 60-Second Onboarding & Living Roadmap (`#9480` `#9512`, `#9481` `#9509`, `#9482` `#9500`):** Single `fractalpus start` entrypoint, plain-English `status`/`wizard`, and guided GitHub living-roadmap onboarding.
- **`BH-4` Adversarial Arena & Depot CLI (`#9464` `#9498`, `#9469` `#9507`):** Cross-family adversarial arena engine and 1-command `depot list|run|verify` with canonical `ssdepot_client` & FIPS 205 `PackEnvelopeV2`.
- **`BH-5` Reachability Gate, Canon Law 1 Kernel & Multimodal Crucible (`#9472` `#9520`, `#9473` `#9497`, `#9474` `#9503`):** Fast `<2s` AST live-reachability hard-gate, single runtime Canon Law 1 policy kernel, and live desktop multimodal crucible -> signed `FourGearRunReceipt`.
- **`BH-6` Native `doctor --fast` & Cellular Decomposition (`#9491` `#9511`, `#9487` `#9515`, `#9489` `#9518`, `#9490` `#9510`):** Native S0 cutover for `doctor --fast`, cellular `mcp_server` & `cli_fastpath` decomposition, and per-layer prompt budget hygiene diagnostics.
- **`BH-7` Auto-Repair, Dual-CLI Diagnostics & Live HUD (`#9494` `#9514`, `#9495` `#9513`, `#9496` `#9517`):** Idempotent cross-OS repair helpers with SHA-384 receipts, offline dual-CLI (`claude + codex`) diagnostics, and plain-English live token/cost/latency HUD.
- **`BH-8` Memory Auto-Injection, SmartScripts `--explain` & Auto-Compactor (`#9486` `#9516`, `#9488` `#9508`, `#9478` `#9502`):** Live compiled-scar & memory cone auto-injection, SmartScripts `--explain` & SHA-384 catalog cache, and autonomous `.ops/` auto-compactor.
- **`IE-3` Strangler-Fig Helpers (`#9450`, `#9467`):** Extracted helpers from `slim_tablet_bon_solver` and `voi_planner`/`allocator`.

## [5.21.77] - 2027-01-02

**P1 `claude -p` Defect-Zero Cure (`CL2 #9394` 3/3) + `HR #9349`, `HS #9356`, `HV #9373`, `HW #9380`, `HZ #9404`, `GS-2/3` & `IA-1`** (**34/34 consecutive published green micro-releases!**) shipping **18 merged commits** since `v5.21.76`!

### Fixed — P1 Downstream `claude -p` Cure (`CL2 #9394` 3/3)
- **`CL2-1` Peer-Review Diff Hygiene & Unified Metadata (`#9423`):** Excluded `.ops`/`.git`/`*.lock` diffs, unified `claude_code` metadata, and always writes meta-JSON on failure.
- **`CL2-1b` Unified `claude_code` Status Key (`#9426`, `#9435`):** Unified `claude_code` status key and aligned `cl1`/`cl3` tests.
- **`CL2-2` Windows RAM Headroom, Aliases & Plain-English Explain (`#9398`, `#9425`):** Added Windows `GlobalMemoryStatusEx` RAM headroom detection, manifest `id`/`slot` aliases, and plain-English `explain` output.

### Added & Refactored — RSI (`HR`, `HV`, `HZ`), Ghost Hands Canon Law 1 (`HS`, `HW`, `IA-1`) & Scale Crucibles (`GS-2/3`)
- **`HR-2` & `HR-3` (`#9352` `#9366`, `#9354` `#9369`):** Friction-gate determinism verifier and causal-memory integrity & decay verifier (completing **`HR #9349` 3/3**).
- **`HS-2` DCC/DAW Hardware-Pack Canon Law 1 Verifier (`#9360`, `#9367`):** Completes **`HS #9356` 3/3**.
- **`HV-1`, `HV-2` & `HV-3` (`#9374` `#9400`, `#9376` `#9395`, `#9378` `#9397`):** Pareto-evolver dominance & non-regression verifier, harvest deduplication & SHA-384 evidence verifier, and retire safety & active-lease guard verifier (**Epic `HV #9373` 3/3**).
- **`HW-1`, `HW-2` & `HW-3` (`#9382` `#9399`, `#9383` `#9393`, `#9385` `#9415`):** Private-chrome CC0 Canon Law 1 verifier, Cycles workflow Canon Law 1 verifier, and `contradiction_detector` & `status_reader` strangler-fig helpers (**Epic `HW #9380` 3/3**).
- **`HZ-1`, `HZ-2` & `HZ-3` (`#9406` `#9427`, `#9408` `#9430`, `#9410` `#9434`):** Organism HUD telemetry freshness & no-ETA verifier, anomaly & synthesis determinism verifier, and board common path normalization & hygiene verifier (**Epic `HZ #9404` 3/3**).
- **`GS-2`, `GS-3` & `IA-1` (`#9200` `#9421`, `#9203` `#9424`, `#9413` `#9431`):** Multi-tenant GitHub quota fairness & 429/Retry-After crucible, 100K-message bus storm & SHA-384 soak crucible, and parallel Chrome CC0 installer Canon Law 1 verifier.

## [5.21.76] - 2027-01-02

**Pure-Blood `backpressure_s0` (`GG #9098`), Atomic UTF-8 BOM-Free `DONE.json` Guard (`HJ-1 #9370`), 100K-Node Upgrade Soak (`GO-3`), `HP #9343` (3/3), `HN #9318` (3/3), `HL-2/3`, `HO-3` & `HR-1`** (**33/33 consecutive published green micro-releases!**) shipping **12 merged commits** since `v5.21.75`!

### Added & Fixed — Pure-Blood `backpressure_s0` (`GG #9098`), BOM-Free `DONE.json` Guard (`HJ-1`) & Scale Soak (`GO-3`)
- **`GG-1` Pure-Blood `backpressure_s0` (`#9099`, `#9313`):** Native Blood S0 `429`/`Retry-After` pacing crate wired into `fractalpus-native` (completing **`GG #9098` 3/3**).
- **`HJ-1` Atomic UTF-8 BOM-Free `DONE.json` Auto-Stripper & Guard (`#9282`, `#9370`):** Eliminates PowerShell 5.1 UTF-8 BOM failures in `fractalpus census` (completing **`HJ #9279` 3/3**).
- **`GO-3` 100K-Node Fleet Upgrade Soak Crucible (`#9175`, `#9390`):** Large-scale fleet upgrade soak and convergence crucible.

### Added & Refactored — Provenance, WAL Failover, Release Bundle Parity (`HP #9343`), Board (`HN #9318`), Quota/Ledger (`HL`), Strangler (`HO-3`) & RSI (`HR-1`)
- **`HP-1`, `HP-2` & `HP-3` (`#9346` `#9364`, `#9348` `#9368`, `#9350` `#9371`):** PR-origin provenance & fork-boundary SHA-384 verifier, SQLite-WAL contention & writer-starvation failover verifier, and release asset bundle wheel/sdist & SHA-384 manifest parity verifier (**Epic `HP #9343` 3/3**).
- **`HN-1` & `HN-3` (`#9320` `#9347`, `#9322` `#9344`):** Roadmap track-layer transition & invariant verifier and native work-market portal claim & disjointness verifier (completing **`HN #9318` 3/3**).
- **`HL-2` & `HL-3` (`#9327` `#9340`, `#9328` `#9341`):** CNSA 2.0 tenant quota isolation SHA-384 verifier and SHA-384 convergence receipt-ledger chain verifier.
- **`HO-3` & `HR-1` (`#9331` `#9363`, `#9351` `#9365`):** `wire_protocol` & `jev_s1_adapter` strangler-fig helper decomposition and RSI experiment reproducibility & SHA-384 receipt verifier.

## [5.21.75] - 2027-01-01

**P0 `claude -p` Downstream Superpower (`CL #9296` 3/3) + `GZ`/`HC`/`HD`/`HF`/`GX`/`HG` Completions, `GG-2/3`, `HH-2`, `HJ-2/3` & `HB-2`** (**32/32 consecutive published green micro-releases!**) shipping **24 merged commits** since `v5.21.74`!

### Added — P0 Founder Priority `claude -p` Downstream Superpower (`CL #9296` 3/3)
- **`CL-1` Portable `claude -p` Runner & `peer_reviewer` Repair (`#9297`, `#9330`):** Added `scripts/invoke_claude_portable.py` and repaired cross-OS `peer_reviewer.py` execution.
- **`CL-2` Parallel `claude-pool`, S2 Provider & Unified MCP Parity (`#9298`, `#9319`):** Added `fractalpus claude-pool`, `s2_providers/claude_code.py`, and unified MCP `astra_sniper` `provider` parity.
- **`CL-3` Downstream Auto-Detection & What/How/Why Onboarding (`#9299`, `#9309`):** Added downstream `claude` CLI auto-detection, `(Recommended)` setup integration, What/How/Why onboarding, and `skills/claude-sniper/SKILL.md`.

### Added & Refactored — Security, Focus/Yield Bridges, Wave-Plan Integrity, Scale Crucibles & Strangler-Fig
- **`GZ` FIPS 204/205, Bus Session-Pool Failover & Drift Verifier (`#9230` `#9258`, `#9231` `#9263`):** FIPS 204/205 boundary & malformed-envelope verifier and bus directory session-pool failover & stale-endpoint eviction verifier (completing **`GZ #9229` 3/3** with `GZ-3 #9266`).
- **`HC` Focus/Yield Bridges & Strangler-Fig (`#9237` `#9280`, `#9239` `#9308`, `#9242` `#9278`):** Native focus-guard bridge parity & focus-theft fail-closed verifier, yield-gate bridge failover & human-interrupt latency verifier, and `live_probes` / MCP `ghost_hands` helper extraction (**Epic `HC #9234` 3/3**).
- **`HD` Egress Redaction, Glob Fencing & Downgrade Verifier (`#9253` `#9300`, `#9254` `#9302`, `#9257` `#9304`):** Bucket-A egress redaction completeness & SHA-384 attestation verifier, glob-reservation conflict & concurrent-claim fencing verifier, and monotonic version & epoch-replay downgrade verifier (**Epic `HD #9252` 3/3**).
- **`HF` Wave-Plan Disjointness, Glob Matrix & Lease Integrity (`#9259` `#9305`, `#9261` `#9303`, `#9264` `#9306`):** Wave-plan disjointness & dependency graph verifier, glob-overlap conflict matrix & normalization verifier, and relations & lease-expiry integrity verifier (**Epic `HF #9256` 3/3**).
- **`GX-1` PCP Directive Retention Verifier (`#9213`, `#9335`):** Hard-wall non-regression verifier (completing **`GX #9210` 3/3**).
- **`GG-2` & `GG-3` Scale Crucibles (`#9102` `#9255`, `#9105` `#9249`):** DLQ handoff replay 429/Retry-After stress crucible and 100K-event fleet lifecycle soak & SHA-384 integrity crucible.
- **`HG-1/2/3`, `HB-2`, `HH-2` & `HJ-2/3` (`#9314`, `#9315`, `#9307`, `#9277`, `#9312`, `#9317`, `#9316`):** Native HDesk lease-bridge Canon Law 1 verifier, zero-focus-steal proof hardware-isolation verifier (`#9272`), `upgrade_cmd` & `merge_batch_planner` strangler-fig helpers (**Epic `HG #9269` 3/3**), 7-section living-issue spec quality gate, CNSA 2.0 signed policy-pack integrity verifier, `subIssues` GraphQL sync verifier, and GraphQL fetch retry/backpressure verifier.

## [5.21.74] - 2027-01-01

**PQC CBOM / Quorum / Fleet Canary (`GV #9206`), Canon Law 1 Browser-Farm / Orchestrator / Strangler (`GY #9211`), Zero-Downtime Slot Cutover (`GR-3`), Hardware Telemetry (`GF-1`), Role-Isolation (`GX-2`), `anti_theater_guard` RSI (`GX-3`) & Roadmap Claim Reconciler (`HB-3`)** (**31/31 consecutive published green micro-releases!**) shipping **11 merged commits** since `v5.21.73`, completing **`GV #9206` (3/3)**, **`GY #9211` (3/3)**, and **`GR #9188` (3/3)**!

### Added & Refactored — PQC/Quorum/Canary (`GV #9206` 3/3), Canon Law 1 (`GY #9211` 3/3, `GF-1`), Zero-Downtime Cutover (`GR-3`) & Governance (`GX-2/3`, `HB-3`)
- **`GV-1`, `GV-2` & `GV-3` (`#9207` `#9245`, `#9208` `#9247`, `#9212` `#9269`):** PQC CNSA 2.0 CBOM compliance verifier, quorum backpressure breaker trip/recovery verifier, and multi-host enrolled fleet canary convergence & drift-heal verifier (**Epic `GV #9206` 3/3**).
- **`GY-1`, `GY-2` & `GY-3` (`#9214` `#9248`, `#9219` `#9250`, `#9224` `#9274`):** Canon Law 1 browser-farm hardware-only input verifier, orchestrator step-determinism & zero-bypass verifier, and compressor & compiler strangler-fig helpers (**Epic `GY #9211` 3/3**).
- **`GR-3` Zero-Downtime Slot-Store Cutover Crucible (`#9204`):** Atomic cutover & interrupted-upgrade healing crucible (**Epic `GR #9188` 3/3**).
- **`GF-1` Hardware Telemetry Integrity Verifier (`#9089`, `#9118`):** Canon Law 1 SHA-384 hardware telemetry integrity verifier.
- **`GX-2` & `GX-3` (`#9218` `#9251`, `#9265`):** Selective context role-isolation verifier and `anti_theater_guard` exact `path:line rule_id` diagnostics with SHA-256/384/512 hex length exemptions.
- **`HB-3` Roadmap Claim Reconciler (`#9241`, `#9275`):** Automated board/roadmap claim reconciler.

## [5.21.73] - 2027-01-01

**30/30 Milestone Release! Pure-Blood `budget_rollup_s0` (`GC #9081`), PQC Dual-Envelope & Split-Brain Fencing (`GN #9168`), Anchor/Tombstone/Wiring Gates (`GP #9158`), Multi-Seat Canon Law 1 & Strangler (`GQ #9159`) & Zero-Drift AST Import-Cycle Gate (`GT-3`)** (**30/30 consecutive published green micro-releases!**) shipping **13 merged commits** since `v5.21.72`, completing **4 full Epics**: **`GC #9081` (3/3)**, **`GN #9168` (3/3)**, **`GP #9158` (3/3)**, **`GQ #9159` (3/3)**, plus **`GT-3 #9209`**!

### Added — Pure-Blood `budget_rollup_s0`, Scale Crucibles (`GC #9081` 3/3) & Security/Bus/Canary (`GN #9168` 3/3)
- **`GC-1` Pure-Blood `budget_rollup_s0` (`#9082`, `#9181`):** Native Blood S0 `budget_rollup_s0` verifier crate wired into `fractalpus-native`.
- **`GC-2` Multi-Provider Backpressure Crucible (`#9083`, `#9166`):** Multi-provider `429`/`Retry-After` & OS-headroom backpressure crucible.
- **`GC-3` 100K-Tenant Scale Benchmark Crucible (`#9085`, `#9167`):** 100K-tenant SHA-384 scale benchmark crucible.
- **`GN-1` CNSA 2.0 Dual-Envelope Chain Attestation (`#9169`, `#9180`):** PQC dual-envelope chain attestation verifier.
- **`GN-2` Split-Brain & Stale-Lease Fencing Chaos Verifier (`#9170`, `#9178`):** Bus split-brain and stale-lease fencing chaos verifier.
- **`GN-3` Multi-Ring Canary Rollback & Monotonic Epoch Verifier (`#9171`, `#9179`):** Canary ring rollback and monotonic epoch verifier.

### Added & Refactored — Memory/Wiring Honesty (`GP #9158` 3/3), Multi-Seat Canon Law 1 (`GQ #9159` 3/3) & Import-Cycle Gate (`GT-3`)
- **`GP-1`, `GP-2` & `GP-3` (`#9160` `#9185`, `#9162` `#9186`, `#9164` `#9184`):** Cross-shift anchor-priority fidelity verifier, tombstone GC & active-graph integrity verifier, and call-site wiring honesty AST gate (**Epic `GP #9158` 3/3**).
- **`GQ-1`, `GQ-2` & `GQ-3` (`#9161` `#9183`, `#9163` `#9177`, `#9165` `#9187`):** Multi-seat Canon Law 1 hardware-isolation & collision verifier, live hardware-studio session determinism & zero-hollowing verifier, and `dag_executor` & `live_bus_fault_suite` strangler-fig helpers (**Epic `GQ #9159` 3/3**).
- **`GT-3` Zero-Drift AST Import-Cycle Regression Gate (`#9201`, `#9209`):** Permanent AST import-cycle regression gate in `fractalpus/vitals`.

## [5.21.72] - 2027-01-01

**Discussion `#9117` Cure (`GK #9122`), Mid-Upgrade Self-Heal & PQC Agility (`GH #9108`), Pure-Blood `policy_pack_s0` (`FX-1`), `GE`/`GL`/`GM` Completions & P0 Circular-Import Cure (`#9176`)** (**29/29 consecutive published green micro-releases!**) shipping **19 merged commits** since `v5.21.71`, completing **6 full Epics**: **`GK #9122` (3/3)**, **`GH #9108` (3/3)**, **`GA #9066` (3/3)**, **`GE #9084` (3/3)**, **`GL #9137` (3/3)**, **`GM #9135` (3/3)**, plus **`FX-1 #9132`**, **`FX-3 #9097`**, and **P0 fix `#9176`**!

### Fixed — Discussion `#9117` Cure (`GK #9122` 3/3), `INVENTED_CAP` Eradication (`GL-1`) & P0 Circular Import (`#9176`)
- **`GK-1` Friction/Tool/RSI Categorization & Rotation Journal Schema (`#9123`, `#9141`):** Cured `#9117` telemetry categorization and normalized the rotation journal schema.
- **`GK-2` Honesty Ladder `ImportError`, SmartScript Version-Bloat GC & `DONE.json` Validator (`#9125`, `#9140`):** Fixed `honesty_ladder` `ImportError`, added `.ops/smartscripts` version-bloat GC, and enforced `DONE.json` board validation.
- **`GK-3` `degraded_organs` Auto-Resolve, PATH-Shadow Warning & Spec-Fetch Retry (`#9126`, `#9136`):** Added live `degraded_organs` auto-resolver, PATH-shadow warning in doctor, and retry handling for `gh_issue_living_spec_fetch`.
- **P0 Circular-Import Cure (`#9176`):** Broke the circular import in `wave_verifier_live_dispatch` introduced by `#9149`.
- **`GL-1` Eradicate Production `INVENTED_CAP` Ceilings (`#9142`, `#9157`):** Removed production `INVENTED_CAP` ceilings and restored the `l2.md` parallelism invariant.

### Added & Refactored — Self-Heal, PQC Agility, Pure-Blood `policy_pack_s0`, Memory & Lifecycle (`GH`, `GA`, `FX`, `GE`, `GL`, `GM`)
- **`GH` Mid-Upgrade Self-Heal, PQC CNSA 2.0 Agility & Bus Fault-Injection (`#9111` `#9147`, `#9112` `#9133`, `#9114` `#9131`):** Mid-upgrade `degraded_organs.jsonl` self-heal verifier, PQC CNSA 2.0 algorithm-agility compliance matrix verifier, and deterministic bus fault-injection & route-recovery verifier (**Epic `GH #9108` 3/3**).
- **`FX-1` & `FX-3` Pure-Blood `policy_pack_s0` & PQC Handoff Crucible (`#9059` `#9132`, `#9062` `#9097`):** Native Blood S0 `policy_pack_s0` crate and shift-handoff PQC integrity & pheromone replay crucible.
- **`GA-3` Strangler-Fig Pure Helpers (`#9072`, `#9148`):** Extracted pure helpers from `openrouter_client` and `recorder` (**Epic `GA #9066` 3/3**).
- **`GE` Context Budget Packer, Tombstone Reconciler & False-Positive Guard (`#9087` `#9150`, `#9090` `#9151`, `#9093` `#9152`):** Role-scoped selective context budget packer, supersession & tombstone reconciler, and degraded-organ false-positive guard (**Epic `GE #9084` 3/3**).
- **`GL-2` & `GL-3` Upgrade Sentinel Lock & Lifecycle Audit (`#9144` `#9153`, `#9146` `#9156`):** Atomic upgrade-in-progress sentinel lock and call-site invocation edges, cached parallel scan, BOM-less `--json-out`, and `portfolio_rollup` wiring (**Epic `GL #9137` 3/3**).
- **`GM` Worktree Sweeper, Strangler-Fig & Live Verifier Wiring (`#9139` `#9154`, `#9143` `#9155`, `#9145` `#9149`):** Lease-aware stale & locked worktree sweeper in Autopilot, decomposed `compat_shim` and `daemon_supervisor` helpers, and live dispatch & wiring for Wave 18-19 verifiers (**Epic `GM #9135` 3/3**).

## [5.21.71] - 2027-01-01

**P0 Cross-OS Windows `hooks.json`, Shift-Staleness Watchdog, Pure-Blood `dag_topo_s0` & Wave-18/19/20 Release** (**28/28 consecutive published green micro-releases!**) shipping **19 merged commits** since `v5.21.70`, completing **P0 Founder Emergency `Epic GB #9078` (3/3)**, **Pure-Blood `dag_topo_s0` (`FT-1 #9063`)**, **`FW #9037` (3/3)**, **`FY #9052` (3/3)**, **`FZ #9065` (3/3)**, **`GD #9088` (3/3)**, **`GA-1/2`**, and **`FX-2 #9130`**!

### Fixed — P0 Cross-OS Hooks, Native PATH Parity & Shift-Staleness Watchdog (`GB #9078` 3/3)
- **`GB-1` Cross-OS `hooks.json` & Permanent CI Gate (`#9075`, `#9129`):** Replaced POSIX-only hook commands with cross-OS `cmd.exe` + `sh` compatible commands and locked in a permanent CI gate.
- **`GB-2` Live OS-Shell `hooks.json` Census Probe & Native PATH Parity Sync (`#9076`, `#9134`):** Added live OS-shell hook execution probing to `fractalpus census` and automatic native binary PATH parity syncing (incl. `miniconda3`).
- **`GB-3` Rich S0 Lossless Handoff Fallback & Shift-Staleness Watchdog (`#9077`, `#9116`):** Added rich S0 lossless handoff fallback and L0 shift-staleness watchdog alerting in Autopilot.

### Added & Refactored — Pure-Blood `dag_topo_s0` (`FT-1`), Evolution/Memory (`FW`), Crucibles/Security (`FY`, `FZ`, `GD`), Vitals (`GA`) & Scale (`FX-2`)
- **`FT-1` Pure-Blood `dag_topo_s0` (`#9023`, `#9063`):** Native Blood wave DAG cycle & glob-overlap verifier crate wired into `fractalpus-native` CLI.
- **`FW` Living-Issue Sync, Role Evolution Telemetry & Strangler-Fig (`#9039` `#9056`, `#9041` `#9058`, `#9043` `#9073`):** Living-issue sync verifier, cross-shift role evolution telemetry verifier, and pure-helper extraction from `dual_blade_scope_scorer` & `wave_compiler` (**Epic `FW #9037` 3/3**).
- **`FY` Strangler-Fig, Multi-Repo Upgrade Crucible & Honesty Ladder Auditor (`#9053` `#9074`, `#9054` `#9080`, `#9055` `#9079`):** `rsi/lineage.py` & `cognitive_profiler.py` helper extraction, multi-repo upgrade convergence & rollback crucible, and live Honesty Ladder SHA-384 receipt auditor (**Epic `FY #9052` 3/3**).
- **`FZ` SQLite-WAL Crucible, Focus/Human-Yield Gate & Asset Verifier (`#9067` `#9113`, `#9069` `#9115`, `#9071` `#9120`):** SQLite-WAL contention stress crucible, 3-OS window-focus & human-yield safety gate crucible, and cross-repo release asset SHA-384 + CycloneDX SBOM + Cosign bundle verifier (**Epic `FZ #9065` 3/3**).
- **`GD` PQC Rotation Window, Quorum Failover & Slot-Store GC (`#9091` `#9119`, `#9094` `#9121`, `#9096` `#9124`):** PQC CNSA 2.0 key-rotation grace-window & revocation verifier, quorum lease failover & split-brain recovery verifier, and SHA-384 slot-store integrity verifier & safe multi-slot GC (**Epic `GD #9088` 3/3**).
- **`GA-1`, `GA-2` & `FX-2` (`#9128`, `#9127`, `#9130`):** Live selective role-context economy crucible, live zero-dead-switch CLI reachability auditor, and multi-worktree disk-floor adaptive GC.

## [5.21.70] - 2027-01-01

**Wheel Parity Crucible, Canon Law 1 Latency Crucible, PQC Zero-Tolerance Verifier & Wave-16/17/18 Release** (**27/27 consecutive published green micro-releases!**) shipping **17 merged commits** since `v5.21.69`, completing **7 full Epics**: **`FO #8981` (3/3)**, **`FP #8993` (3/3)**, **`FQ #9000` (3/3)**, **`FR #9008` (3/3)**, **`FS #9007` (3/3)**, **`FU #9026` (3/3)**, and **`FV #9036` (3/3)**, plus **`FT-3 #9047`**!

### Added & Refactored — Crucibles & PQC (`FV`), Autopilot (`FR`), Board/Memory/Strangler-Fig (`FO`, `FS`, `FU`), Bus/Supervisor (`FP`) & Depot (`FQ`, `FT-3`)
- **`FV` Wheel Parity Crucible, Canon Law 1 Latency Crucible & PQC Zero-Tolerance Verifier (`#9038` `#9048`, `#9040` `#9050`, `#9042` `#9060`):** Wheel subpackage `__init__.py` parity crucible, 3-OS Canon Law 1 latency & read-only a11y crucible, and live PQC-first key-rotation & zero-tolerance verifier (**Epic `FV #9036` 3/3**).
- **`FR` DR SHA-384 Snapshot Verifier, RSS-Leak Watchdog & Ring Convergence Reporter (`#9012` `#9033`, `#9014` `#9029`, `#9016` `#9044`):** DR SHA-384 snapshot & point-in-time restore verifier, cross-OS adaptive daemon RSS-leak watchdog, and ring convergence reporter (**Epic `FR #9008` 3/3**).
- **`FS` Cross-Repo Collision Detector, Compression Fidelity Scorer & Strangler-Fig (`#9010` `#9032`, `#9013` `#9034`, `#9015` `#9035`):** Cross-repo duplicate-issue & scope-collision detector, compression fidelity scorer, and smartscripts CLI / speciation pure-helper extraction (**Epic `FS #9007` 3/3**).
- **`FU` 5-Harness Capability Auditor, ROI Attribution & Strangler-Fig (`#9030` `#9045`, `#9031` `#9046`, `#9028` `#9049`):** 5-harness capability & hook-parity auditor, fail-closed ROI attribution ledger verifier, and `reflex_harvester` / `prompt_retirement_auditor` pure-helper extraction (**Epic `FU #9026` 3/3**).
- **`FO-3`, `FP-1/3`, `FQ-3` & `FT-3` (`#9027`, `#9017`, `#9019`, `#9021`, `#9047`):** `proof_verifier` / `ci_local` strangler-fig extraction (**`FO #8981` 3/3**), directory lease consensus verifier & cross-OS exact-PID zombie reaper verifier (**`FP #8993` 3/3**), PQC-gated shadow-verify pack promotion orchestrator (**`FQ #9000` 3/3**), and cross-OS sandbox determinism / SHA-384 replay verifier.

## [5.21.69] - 2027-01-01

**Pure-Blood `merkle_proof_s0`, 500-Worktree Shard Manager, 10K-Ticket Chaos Crucible & Wave-15 Release** (**26/26 consecutive published green micro-releases!**) shipping **17 merged commits** since `v5.21.68`, completing **`FL #8965` (Pure-Blood `merkle_proof_s0`)**, **`FK #8958` (3/3)**, **`FM` (3/3)**, **`FN #8980` (3/3)**, **`FD #8913` (`FD-3`)**, **`ET-1`**, **`FO-1/2`**, and **`FQ-1/2`**!

### Added — Pure-Blood `merkle_proof_s0` & Native Parity (`FL #8965` 3/3)
- **`FL-1` Pure-Blood `merkle_proof_s0` (`#8966`, `#9005`):** Native Blood SHA-384 Merkle inclusion-proof verifier crate wired into `fractalpus-native` CLI.
- **`FL-2` & `FL-3` Native Parity & Provenance Auditor (`#8967` `#8982`, `#8968` `#8990`):** Cross-OS native CLI subcommand parity suite and binary build-provenance & SHA-384 manifest auditor.

### Added & Refactored — Crucibles (`FM`), PQC/Air-Gap (`FN`), Routing/Strangler-Fig (`FK`), Scale/Security (`ET-1`, `FD-3`), Board/Memory (`FO`) & Desktop/HUD (`FQ`)
- **`FM` Consent Auditor, 10K-Ticket Chaos & `<200ms` Rollback Crucible (`#8970` `#8989`, `#8971` `#8979`, `#8972` `#8991`):** Multi-repo consent receipt auditor, 10K-ticket board-sync chaos crucible, and cross-OS upgrade & atomic N-1 rollback recovery crucible (`<200ms`).
- **`FN` PQC Deprecation Auditor, Air-Gap Mirror Reconciler & Retention Compactor (`#8983` `#8997`, `#8985` `#9002`, `#8987` `#9006`):** Cross-repo PQC algorithm deprecation auditor, multi-workspace air-gap mirror receipt reconciler, and autopilot artifact/log retention compactor (**Epic `FN #8980` 3/3**).
- **`FK-1` & `FK-3` (`#8960` `#8977`, `#8964` `#8992`):** Cold-start prior calibrator and pure-helper extraction from `hands_cmd` & `proof_carrying_capsules` (**Epic `FK #8958` 3/3**).
- **`FD-3` & `ET-1` (`#8916` `#8942`, `#8842` `#8870`):** Enterprise secrets-boundary & Bucket-A redaction fuzz verifier and 500-worktree & git object-pool shard manager.
- **`FO-1/2` & `FQ-1/2` (`#8996`, `#8999`, `#9009`, `#9011`):** Portfolio rollup certifier, cross-shift selective context relevance scorer, cross-OS Canon Law 1 compliance auditor, and multi-wave bandit regret & cost-efficiency leaderboard.

## [5.21.68] - 2027-01-01

**Quarter-Century Streak (`25/25`!) — Multi-Python Parity, GitHub Quota Allocator, Zero-Trust Air-Gap Replay & Wave-13/14 Release** shipping **15 merged commits** since `v5.21.67`, completing **6 full Epics**: **`FF #8922`**, **`FG #8923`**, **`FE #8917`**, **`FH #8943`**, **`FI #8944`**, and **`FJ #8957`**, plus **`FD-1 #8933`** & **`FD-2 #8940`**!

### Added & Refactored — Scale Ops & Multi-Python Parity (`FJ`), Zero-Trust PQC/Air-Gap (`FH`, `FD`), Board/Memory Strangler-Fig (`FI`), Event-Bus & SmartScripts (`FF`, `FG`, `FE`)
- **`FJ` Multi-Python `-I` Parity, Worktree GC & GitHub Quota Allocator (`#8959` `#8974`, `#8961` `#8973`, `#8963` `#8976`):** Cross-OS multi-Python `site-packages` & isolated `-I` import parity verifier, safe merged-branch & stale-worktree leak GC, and live GitHub API quota allocator & secondary-throttle pacer (**Epic `FJ #8957` 3/3**).
- **`FH` PQC Key Lifecycle Auditor, Air-Gap Replay Harness & Retention Enforcer (`#8945` `#8951`, `#8947` `#8952`, `#8949` `#8954`):** FIPS 204/205 + SHA-384 key lifecycle auditor, zero-trust air-gap release bundle replay harness, and multi-workspace retention & Bucket-A redaction enforcer (**Epic `FH #8943` 3/3**).
- **`FI` Cross-Wave Glob Conflict Verifier, Spec-Drift Detector & Strangler-Fig (`#8946` `#8953`, `#8948` `#8955`, `#8950` `#8956`):** Cross-wave glob conflict & disjointness verifier, living-issue spec-to-code drift detector, and pure-helper extraction from `self_host_dogfood` & `adhoc_interceptor` (**Epic `FI #8944` 3/3**).
- **`FF-3`, `FG-2`, `FG-3` & `FE-1` (`#8941`, `#8937`, `#8936`, `#8931`):** Live event-bus latency & starvation monitor (**`FF #8922` 3/3**), receipt-backed SmartScript auto-deprecation & sunset GC, `rsi/cli.py` & `cli_fastpath.py` strangler-fig extraction (**`FG #8923` 3/3**), and cross-OS multi-seat work-stealing scheduler (**`FE #8917` 3/3**).
- **`FD-1` & `FD-2` (`#8914` `#8933`, `#8915` `#8940`):** PQC-signed (FIPS 204/205 + SHA-384) cross-shift handoff envelope and multi-org air-gap policy bundle / KRL sync coordinator.

## [5.21.67] - 2027-01-01

**Pure-Blood `pqc_sha384_s0`, Heartbeat Quorum, 10K-Tenant Fuzz Crucible & Wave-10/11/12 Release** (**24/24 consecutive published green micro-releases!**) shipping **23 merged commits** since `v5.21.66`, completing **7 full Epics**: **`EV #8851`**, **`EX #8864` (Pure-Blood `pqc_sha384_s0`)**, **`EY #8868`**, **`EZ #8879`**, **`FA #8880`**, **`FB #8899`**, and **`FC #8900`**, plus **`FE-2 #8932`** & **`FE-3 #8930`**!

### Added — Pure-Blood `pqc_sha384_s0` & Native Hot-Swap (`EX #8864` 3/3)
- **`EX-1` Pure-Blood `pqc_sha384_s0` (`#8865`, `#8907`):** Native Blood SHA-384/SHA-256 verifier crate wired into `fractalpus-native` CLI.
- **`EX-2` & `EX-3` Benchmark Crucible & SHA-384 Hot-Swap (`#8866` `#8888`, `#8867` `#8891`):** Native-vs-Python benchmark & parity crucible and atomic SHA-384 binary hot-swap & rollback guard.

### Added & Refactored — Security (`EV`), Crucibles (`EY`), Budget/Routing (`EZ`), SmartScripts (`FA`), Autopilot (`FB`), Memory (`FC`) & HUD/Telemetry (`FE`)
- **`EV` Offline PQC/SLSA/SBOM Verifier, Hook Sandbox & SPDX Gate (`#8853` `#8876`, `#8856` `#8889`, `#8857` `#8878`):** Offline PQC + SLSA L3 + CycloneDX 1.5 attestation verifier, cross-OS hook sandbox policy enforcer, and dependency drift & SPDX license compliance gate (**Epic `EV #8851` 3/3**).
- **`EY` 10K-Tenant Isolation, Release Certifier & Concurrency Governor (`#8872` `#8893`, `#8873` `#8887`, `#8874` `#8890`):** 10K-tenant isolation & Bucket-A privacy-wall fuzz crucible, release-to-upgrade certification crucible, and cross-OS resource-adaptive concurrency governor (**Epic `EY #8868` 3/3**).
- **`EZ` Decimal Cost Rollup, Pareto Gear Frontier & Runaway Breaker (`#8881` `#8895`, `#8883` `#8897`, `#8885` `#8896`):** Cross-workspace exact-Decimal cost rollup, Pareto gear cost-frontier calibrator, and runaway-loop circuit breaker (**Epic `EZ #8879` 3/3**).
- **`FA` Pipeline Dry-Run Validator, Effectiveness Drift & Strangler-Fig (`#8882` `#8894`, `#8884` `#8892`, `#8886` `#8898`):** Pipeline graph validator & dry-run simulator, cross-workspace effectiveness drift monitor, and pure-helper extraction from `compat_shim` & `auto_composer` (**Epic `FA #8880` 3/3**).
- **`FB` Heartbeat Quorum, Lock Telemetry & Degraded-Organ Self-Healer (`#8901` `#8909`, `#8903` `#8911`, `#8905` `#8908`):** Heartbeat quorum & split-brain prevention guard, lock contention telemetry with atomic JSONL compactor, and degraded-organ self-triage & safe recovery playbook runner (**Epic `FB #8899` 3/3**).
- **`FC` Prior-Art Deduplicator, TTL Enforcer & Strangler-Fig (`#8902` `#8910`, `#8904` `#8912`, `#8906` `#8921`):** Semantic prior-art & graveyard recall deduplicator, cross-shift Reason+Expiry TTL enforcer, and replay/harvester pure-helper extraction (**Epic `FC #8900` 3/3**).
- **`FE-2` & `FE-3` (`#8919` `#8932`, `#8920` `#8930`):** Fleet regression detector and Goose 1M-user scale readiness scorecard.

## [5.21.66] - 2027-01-01

**Wave-9/10 Pure-Blood S0 Native Indexing/Census, Canary Rings, PQC Standing Authority & Strangler-Fig Release** (**23/23 consecutive published green micro-releases!**) shipping **16 merged commits** since `v5.21.65`, completing **6 full Epics**: **`EK #8781` (Pure-Blood `ledger_indexer_s0` + `census_scanner_s0`)**, **`ER #8826` (3/3)**, **`ES #8827` (3/3)**, **`EQ #8811` (3/3)**, **`EU #8846` (3/3)**, and **`EW #8852` (3/3)**, plus **`ET-2 #8860`** & **`ET-3 #8863`**!

### Added — Pure-Blood S0 Native Cutover (`EK-1`, `EK-2`)
- **`EK-1` Pure-Blood `ledger_indexer_s0` (`#8783`, `#8804`):** Native Blood 100K-row JSONL ledger indexer wired into `fractalpus-native` CLI.
- **`EK-2` Pure-Blood `census_scanner_s0` (`#8784`, `#8806`):** Native Blood BOM/row-size census scanner wired into `fractalpus-native` CLI and `census_cmd.py`.

### Added & Refactored — Canary Rings (`ER`), Memory/PCP (`ES`), Security/Merkle (`EQ`), Onboarding/RSI (`EU`), Routing/Strangler-Fig (`EW`) & Scale Ops (`ET`)
- **`ER` Staged Canary Ring Rollout & Post-Upgrade Parity Gate (`#8828` `#8839`, `#8832` `#8850`):** Staged canary ring rollout controller and post-upgrade wheel subpackage parity, isolated multi-Python import, and SHA-384 manifest gate (completing **Epic `ER #8826` 3/3**).
- **`ES` PCP Fidelity Auditor & Memory Strangler-Fig (`#8831` `#8838`, `#8833` `#8843`):** Automated PCP directive & hard-wall fidelity auditor and strangler-fig extraction of `memory_cone_injector` & `federated_tablets` (completing **Epic `ES #8827` 3/3**).
- **`EQ` Merkle Audit Ledger & PQC Standing Authority Verifier (`#8812` `#8835`, `#8813` `#8825`):** SHA-384 Merkle-chained append-only org audit ledger and PQC-first standing authority & 5-hard-walls verifier (completing **Epic `EQ #8811` 3/3**).
- **`EU` Zero-Touch First-Run Auto-Repair, Postmortem Synthesizer & Goose Digest (`#8847` `#8859`, `#8848` `#8862`, `#8849` `#8861`):** Zero-touch cross-OS first-run doctor & auto-repair, Bucket-A scrubbed MAST postmortem synthesizer, and Goose plain-English release digest generator (**Epic `EU #8846` 3/3**).
- **`EW` IPS/DR Policy Evaluator, Compaction Calibrator & Strangler-Fig (`#8854` `#8871`, `#8855` `#8869`, `#8858` `#8875`):** Counterfactual IPS/SNIPS/DR offline policy evaluator, self-calibrating shift compaction & context-budget calibrator, and `strangler_cells` cellular extraction from `local_self_upgrade.py` & `capability_discovery.py` (**Epic `EW #8852` 3/3**).
- **`ET-2` & `ET-3` (`#8844` `#8860`, `#8845` `#8863`):** Bus dead-letter queue with idempotent handoff replay and global `429`/`Retry-After` adaptive backpressure broker.

## [5.21.65] - 2027-01-01

**Wave-8 Fleet Telemetry, SmartScripts Canary/Strangler-Fig & Multi-Seat Desktop-Pool Release** (**22/22 consecutive published green micro-releases!**) shipping **15 merged commits** since `v5.21.64`, completing **Wave-8 Epic `EN #8795` (3/3)**, **Epic `EO #8796` (3/3)**, **Epic `EP` (3/3)**, **wheel-parity fix `#8822`**, **`EL-1`/`EL-3`**, **`EQ-3`**, **`ER-2`**, and **CNSA 2.0 native self-test harness `#8805`**!

### Fixed — Wheel Packaging Parity (`#8822`)
- **Subpackage `__init__.py` Parity (`#8795`, `#8822`):** Added missing `__init__.py` markers for `fractalpus/memory_cells` and `fractalpus/telemetry_cells` so 100% of subpackages ship cleanly inside built wheels.

### Added & Refactored — Fleet Telemetry (`EN`), SmartScripts Rollout/Strangler-Fig (`EO`), Desktop Pool (`EP`), Autopilot & Security (`EL`, `EQ-3`, `ER-2`)
- **`EN` Fleet Metrics Exporter, SLO Burn-Rate Engine & Bucket-A Support Bundle (`#8797` `#8817`, `#8799` `#8818`, `#8801` `#8819`):** Pure-stdlib OTLP-JSON/NDJSON fleet metrics exporter, multi-window fleet SLO burn-rate engine, and zero-PII Bucket-A redacted diagnostic support bundle generator with SHA-384 manifest (**Epic `EN #8795` 3/3**).
- **`EO` Canary Promotion Gate, Offline PQC Pack Lockfile Resolver & Monolith Strangler-Fig (`#8798` `#8815`, `#8800` `#8816`, `#8802` `#8823`):** Receipt-driven canary promotion and auto-rollback gate, offline SHA-384/PQC pack lockfile pinning resolver, and pure-helper extraction from `dag_executor.py` & `fleet_ops.py` (**Epic `EO #8796` 3/3**).
- **`EP` Multi-Seat Health, Input Pacing & Replay Verifier (`#8808` `#8824`, `#8809` `#8820`, `#8810` `#8821`):** Cross-OS seat health and leak detector, hardware input latency & focus-contention profiler, and multi-seat SHA-384 session replay verifier (**Epic `EP` 3/3**).
- **`EL`, `EQ-3`, `ER-2` & Native Self-Test (`#8793`, `#8788`, `#8834`, `#8837`, `#8805`):** Vectorless BM25+metadata hybrid living-memory index (`<25ms` top-K), Thompson-bandit specialist promotion crucible, atomic config migration guard with SHA-384 rollback, cross-OS daemon lock healer watchdog, and cross-OS binary self-test / CNSA 2.0 SHA-384 harness.

## [5.21.64] - 2027-01-01

**Auto-Upgrade Poisoned-ETag Cure, Air-Gap Mirror Failover & 1K-Session Chaos Release** (**21/21 consecutive published green micro-releases!**) shipping **16 merged commits** since `v5.21.63`, completing **P0 Epic `EJ #8770` (3/3)**, **Epic `EM #8774` (3/3)**, **Epic `EH #8756` (3/3)**, **Epic `EG` (3/3)**, **Epic `EI` (3/3)**, and **`EL-2`**!

### Fixed — Poisoned ETag Auto-Upgrade, Python 3.10 Compatibility & Strict Store Hygiene (`EJ #8770` 3/3)
- **`EJ-1` Auto-Upgrade Poisoned-ETag Cure (`#8772`, `#8794`):** Preferred fresh on-disk version and cleared poisoned ETag headers during auto-upgrade checks.
- **`EJ-2` Python 3.10 `datetime.UTC` Purge & `overlay_id`/`exec_receipts` Propagation (`#8775`, `#8792`):** Replaced Python 3.11+ `datetime.UTC` imports for clean Python 3.10 support and wired `overlay_id` / verified `exec_receipts` propagation.
- **`EJ-3` `<200` `store_gc` Defaults & `<=4096B` `squads.jsonl` Writer/Compactor (`#8778`, `#8790`):** Tightened `store_gc` defaults `<200` files and enforced strict `<=4096B` UTF-8-byte `squads.jsonl` writes/compaction (**P0 Epic `EJ #8770` 3/3**).

### Added & Refactored — Air-Gap Failover, PQC Rollover Gate, 1K-Session Crucible & Strangler-Fig (`EM`, `EH`, `EG`, `EI`, `EL`)
- **`EM` Air-Gap Mirror Failover, PQC Rollover Gate & 1K-Session Crucible (`#8777` `#8791`, `#8780` `#8789`, `#8782` `#8787`):** Air-gapped release mirror failover & offline SHA-384/SLSA verifier, continuous PQC key-rollover & CBOM drift gate, and 1,000-session concurrent chaos recovery crucible (**Epic `EM #8774` 3/3**).
- **`EH` Strangler-Fig & AST Fast-Gate Test Selector (`#8757` `#8769`, `#8758` `#8765`, `#8759` `#8764`):** Extracted `fleet_dispatch_cell`, `ledger_rollup_cell`, `scar_pattern_cell`, and added cross-OS AST import-graph fast-gate test selector (**Epic `EH #8756` 3/3**).
- **`EG`, `EI` & `EL-2` (`#8761`, `#8762`, `#8763`, `#8766`, `#8767`, `#8768`, `#8786`):** Pure-Blood fast-path fallback guard, living-cache preflight & auto-invalidation, cross-org federated discovery sync (PQC+KRL), multi-tenant quota & external-spend guardrails, incident timeline exporter, and bounded token-budget selective context compressor.

## [5.21.63] - 2027-01-01

**P0 Finisher & 1M-DAU Zero-Intervention Certification Release** (**20/20 consecutive published green micro-releases!**) shipping **17 merged commits** since `v5.21.62`, completing **P0 Finisher Epic `EC #8718` (4/4)**, **Epic `EE #8730` (3/3)**, **Epic `ED #8726` (3/3)**, **Epic `EF` (3/3)**, and **Wave 4 (`DX`, `DY`, `DZ`, `EA`)**!

### Fixed — Final 4 Live-Audit Seams (`EC #8718` 4/4)
- **`EC-1` Wheel SHA-256 Verification in Default Runner & Home State Sync (`#8719`, `#8734`):** Verified wheel SHA-256 inside the default `upgrade_runner` and dual-synced `~/.fractalpus/auto_upgrade_state.json`.
- **`EC-2` & `EC-2b` Live `overlay_id` Propagation & Verified Telemetry Seam (`#8721` `#8735`, `#8739` `#8747`):** Wired `overlay_id` propagation across 4 live launch callers and closed the verified/effective telemetry seam.
- **`EC-3` Strict `<=4KB` `squads.jsonl` Compaction & `<200` SmartScripts GC (`#8723`, `#8740`):** Enforced strict UTF-8-byte `<=4KB` compaction on `squads.jsonl` and pruned SmartScripts stores `<200` files (**P0 Epic `EC #8718` 4/4**).

### Added & Refactored — 24-Shift Soak, PQC SLO Telemetry, Fleet SLA & Strangler-Fig (`EE`, `ED`, `EF`, `DZ`, `EA`, `DY`)
- **`EE` 24-Shift Lossless Soak, PQC SLO Exporter & 1M-DAU Certifier (`#8731` `#8746`, `#8732` `#8742`, `#8733` `#8741`):** 24-shift lossless rotation soak harness, CNSA 2.0 SLH-DSA + SHA-384 SLO telemetry bundle exporter, and Stage-3 1M-DAU zero-intervention certifier (**Epic `EE #8730` 3/3**).
- **`EF` Trust-Score Engine, Fleet SLA & Multi-Tenant Audit Stream (`#8722` `#8736`, `#8724` `#8738`, `#8725` `#8743`):** Trust-score engine & KRL revocation bus, cross-repo fleet SLA & error-budget aggregator, and multi-tenant SHA-384 tamper-evident SIEM audit stream.
- **`ED` Strangler-Fig Decomposition (`#8727` `#8745`, `#8728` `#8737`, `#8729` `#8744`):** `causal_trace_reducer.py`, `dogfood_receipt_evaluator.py`, and mtime-keyed `s0_fact_extractors`.
- **`DZ-2`, `EA-1`, `DY-3` (`#8699`, `#8714`, `#8715`, `#8717`):** `SSDepot v0.9.0` round-trip crucible, 3-OS Ghost Hands Canon Law 1 audit crucible, `cutover_resolver_cell.py`, and `path_shadow_healer_cell.py`.

## [5.21.62] - 2027-01-01

**P0 10/10 Live-Green Knockout Release** (**19/19 consecutive published green micro-releases**) shipping **9 merged commits** since `v5.21.61`, completing **P0 Knockout Epic `EB #8707` (3/3)** plus **`DX-1/2`** (PQC capsules & SHA-384), **`DZ-3`**, **`EA-2`**, and **`DY-1/2`**.

### Fixed — All 5 Remaining Live-Audit Failures (`EB #8707` 3/3)
- **`EB-1` 37-Asset Wheel SHA-256, Dual-Sync State & `hands capture` Exit 0 (`#8708`, `#8711`):** Verified 37-asset wheel SHA-256 manifests (fixing `wheel_sha256_unverified`), dual-synced auto-upgrade state, and exited `0` on successful `hands capture`.
- **`EB-2` Live `overlay_id` & Verified Receipts (`#8709`, `#8712`):** Propagated live `overlay_id` and stamped `exit_code`-verified receipts across `capability_ledger.jsonl` and `exec_receipts.jsonl`.
- **`EB-3` Autopilot Timeouts, `squads.jsonl <=4KB` & `<200` SmartScripts GC (`#8710`, `#8713`):** Cured watchdog/hub timeouts, compacted `squads.jsonl` rows `<=4KB`, and tightened SmartScripts GC `<200` files (**P0 Epic `EB #8707` 3/3**).

### Added & Refactored — PQC Capsules, Snapshot Cache, Strangler-Fig & Crucibles (`DX`, `DZ`, `EA`, `DY`)
- **`DX-1` & `DX-2` PQC Migration (`#8682` `#8704`, `#8685` `#8700`):** Migrated `proof_carrying_capsules` to SLH-DSA + SHA-384, `tablets_federated` signing to PQC quorum, and `organ_probes` SHA-1 -> SHA-384.
- **`DZ-3`, `EA-2`, `DY-1/2` (`#8702`, `#8701`, `#8705`, `#8706`):** Added role-evolution <-> Depot selective-context round-trip crucible, event-driven Mission Control snapshot cache, `supervisor_restart_cell`, and `cross_os_shim_cell` extractions.

## [5.21.61] - 2027-01-01

**Dynamic Blood Crate Parity, Offline Compliance Verifier & 10/10 Live-Green Release** (**18/18 consecutive published green micro-releases** — ships all 37 commits from `v5.21.60` plus **`#8697`** dynamic Blood crate-count derivation and **`#8696`** offline tamper-evident compliance bundle verifier!).

### Fixed & Added — Dynamic Release Smoke Parity & Compliance Verification (`release.yml`, `EA-3`)
- **Dynamic `expected_crates` in `release.yml` (`#8697`):** Derived `expected_crates` dynamically from `fractalpus-native/cli/package.blood` (`79` linked crates, zero hardcoded magic numbers), unblocking the unified Blood CLI release gate across all 3 OSes.
- **`EA-3` Offline Tamper-Evident Compliance Bundle Verifier (`#8692`, `#8696`):** Added offline tamper-evident verification for compliance proof bundles.

## [5.21.60] - 2027-01-01

**CNSA 2.0 PQC, SLSA L3 Attestation & 10/10 Live-Green Mega-Release** (**18/18 consecutive published green micro-releases**) shipping **37 merged commits** since `v5.21.59`, completing **P0 Epic `DW #8645` (3/3)**, **P0 Epic `DT #8660` (3/3)**, **Epic `DS #8656` (3/3)**, **Epic `DU` (3/3)**, **Epic `DV` (3/3)**, **Epic `DL #8572` (3/3)**, **P0 Epic `DN #8590` (3/3)**, **Epic `DM #8584` (3/3)**, **Epic `DP #8575` (3/3)**, and **Epic `CM #8337` (3/3)** plus **`PR #8653` (SLSA L3 `--repo` fix)**.

### Fixed — All 6 Live-Verification Cures & SLSA L3 Release Workflow (`DW`, `release.yml`)
- **`DW-1` Honest Exit Codes & BOM-Less `auto_upgrade_state` (`#8648`, `#8666`):** Honored `hands capture` / `census` exit codes and dual-wrote BOM-less UTF-8 `auto_upgrade_state.json`.
- **`DW-2` `thompson_state.json` & `overlay_id` Stamping (`#8651`, `#8664`):** Materialized `thompson_state.json` and stamped `overlay_id` across live routing records.
- **`DW-3` Verified/Effective Receipts & BOM/JSONL Compactor (`#8652`, `#8671`):** Wired verified/effective receipts and added `bom_and_jsonl_compactor.py` (**P0 Epic `DW #8645` 3/3**).
- **SLSA L3 Release Workflow Fix (`#8653`):** Passed `--repo "$GITHUB_REPOSITORY"` to checkout-free `gh release download` / `upload` calls in `attest-and-sign`.

### Added — CNSA 2.0 PQC End-to-End, Enterprise RBAC, Strangler-Fig Autopilot & Gen-4 Crucibles (`DS`, `DT`, `DU`, `DV`, `DB`, `DL`, `DI`, `DA`, `DP`, `DM`, `CM`)
- **`DS` CNSA 2.0 PQC Migration (`#8657` `#8675`, `#8658` `#8674`, `#8659` `#8678`):** Upgraded `signed_bundle_v21` & `depot_verifier` to SLH-DSA + SHA-384, migrated cartridge signing and bus dir hash to SHA-384, and added CNSA 2.0 E2E proof crucible.
- **`DT` Strangler-Fig Autopilot & 10K-Ticket Crucible (`#8661` `#8677`, `#8662` `#8676`, `#8663` `#8673`):** Decomposed `train_autopilot.py` and `merge_train_v2.py` into focused cells and added 100-agent / 10K-ticket SQLite-WAL scale crucible (**P0 Epic `DT #8660` 3/3**).
- **`DU`, `DV` & `DB` Live Crucibles & Enterprise Security (`#8665`, `#8667`, `#8668`, `#8669`, `#8670`, `#8672`, `#8639`, `#8655`):** Added selective memory, downstream role propagation, org-learning CLI, federated depot PQC + KRL, Goose cockpit E2E, cockpit air-gap crucibles, Mission Control RBAC token scopes, and PQC-signed enterprise policy pack.
- **`DL`, `DI-2`, `DA-3`, `DP-2/3`, `DM-3`, `CM-3`, `DN-1/3`, `DR-1/2`, `DK-3`, `DH-1`, `BY-2`:** SLH-DSA + SHA-384 release verifier, zero-network offline bundle installer, 3-OS SLO suite, `CBOM.json` scanner, CNSA 2.0 SOC2/ISO-27001 exporter, trusted-base diff guard, KRL gate, canary rollout, loopback multiplexer, `<10ms` P99 hook latency crucible, `commsPush` circuit breaker, `release_train.py` de-shadow, automated disk TTL GC, and cross-OS file-lock parity.

## [5.21.59] - 2027-01-01

**P0 Live Self-Ops, Post-Quantum Crypto & Multi-Tenant Isolation Release** (**17/17 consecutive published green micro-releases**) shipping **17 merged commits** since `v5.21.58`, completing **P0 Epic `DJ #8558` (3/3)** plus **`DI-1` (FIPS 204/205)**, **`DA-1/2` (SLSA L3 + CycloneDX 1.5 + cosign)**, **`DK-1/2`**, **`DM-1`**, **`DP-1`**, **`DQ-1/2`**, **`DO-1/2`**, and **`DN-2`**.

### Fixed — Autopilot `--python-hub` Default, Discussion Replies & Organ Reconciler (`DJ`, `DK`)
- **`DJ-1` Autopilot `--python-hub` Default & Parallel Hub Ticks (`#8561`, `#8604`):** Fixed `argparse` default so bare `fractalpus autopilot start` launches the unstarved Python hub with parallel per-repo ticks, native stop handling, and packaged `fractalpus.evolution`.
- **`DJ-2` Propagate Discussion Reply Failures (`#8562`, `#8603`):** Propagated `response.ok: false` failures cleanly to exit codes and allowed airlocked community replies (completing **P0 Epic `DJ #8558` 3/3**).
- **`DK-2` Post-Upgrade Degraded-Organ Alarm Reconciler (`#8570`, `#8614`):** Automatically reconciles stale `degraded_organs.jsonl` alarms after upgrade verification.

### Added — Post-Quantum Crypto, SLSA L3, Multi-Tenant Isolation & Cockpit (`DI`, `DA`, `DK`, `DM`, `DP`, `DQ`, `DO`, `DN`)
- **`DI-1` Pure-Stdlib NIST FIPS 205 SLH-DSA & FIPS 204 Core (`#8548`, `#8607`):** Crypto-agile post-quantum signature core with zero external dependencies.
- **`DA-1` & `DA-2` SLSA L3 Provenance, CycloneDX 1.5 SBOM & Cosign (`#8508` `#8606`, `#8460` `#8602`):** Provenance/SBOM generation, keyless cosign bundles, and fail-closed upgrade verifier.
- **`DK-1` SHA-384 Multi-Tenant `.ops/` Isolation (`#8569`, `#8622`):** Namespace isolation across tenants/repos.
- **`DM-1`, `DP-1`, `DN-2`, `DO-1/2`, `DQ-1/2`:** 5-harness hook & MCP contract parity crucible (`#8613`), multi-mirror failover & lockfile digest quorum resolver (`#8621`), adaptive SQLite WAL checkpoint compactor (`#8612`), selective role/task context router & downstream faculty sync (`#8617`, `#8615`), and Goose multi-repo cockpit cards & authenticated action dispatcher (`#8618`, `#8620`).
- **Performance & Architect Fixes (`#8608`, `#8609`, `#8619`):** Zero-import AST command manifest for lazy single-cell discovery, auditor directory pruning, and `cones` auto-discovery.

## [5.21.58] - 2027-01-01

**87-Commit Sovereign Swarm Mega-Release** (ships **all `v5.21.57` work** — held cleanly by the isolated-venv `hooks.stripped_path_canary` safety gate — plus **13 additional merged commits** including the **`#8600` stripped-PATH `hooks.json` fix** and **20+ completed Epics**!).

### Fixed — Stripped-PATH Hook Fallback & Safety Gates (`CM`, `CG`)
- **`hooks.json` Stripped-PATH Python Fallback (`#8340`, `#8600`):** Added POSIX stripped-PATH Python fallback for `fractalpus-native` in `hooks.json`, resolving the `v5.21.57` isolated-venv release gate failure (`0/5` -> clean fallback when `fractalpus-native` is not on `PATH`).
- **`CG` Unified Quality Gate & CI Guards (`#8361` `#8556`, `#8362` `#8557`, `#8364` `#8559`):** Unified quality gate CLI + Reason+Expiry `test_pyyaml_import` guard, locked PR diff-scoped `--include-tests` in `ci.yml`, and improved CLI help ergonomics (**Epic `CG #8359` 3/3**).

### Added — True 3-OS Ghost Hands, Pure-Blood IPC Daemon, Metabolic CLI & AgentDojo (`CX`, `CY`, `CN`, `CM`, `DC`, `DD`, `CW`, `DF`)
- **`CX` True 3-OS Native Ghost Hands Backends (`#8417` `#8535`, `#8426` `#8536`, `#8432` `#8538`):** Native macOS ScreenCaptureKit, Linux, and Windows Ghost Hands backends (**Epic `CX #8414` 3/3**).
- **`CY-3` Privacy Shield Integration (`#8451`, `#8553`):** Completed **Epic `CY #8435` (3/3)**.
- **`CN-3` & `CM-1` Pure-Blood Native Cutover (`#8345` `#8543`, `#8338` `#8540`):** Completed **Epic `CN #8339` (3/3)** and added Pure-Blood `ipc_daemon.blood`.
- **`DC-2` Epistemic Trace v1 (`#8465`, `#8539`):** Added `trace-validate` CLI subcommand, completing **Epic `DC #8449` (3/3)**.
- **`DD-2` AgentDojo Injection Corpus (`#8549`):** Completed **Epic `DD #8448` (3/3)**.
- **`CW-1` Federated Crystallizer (`#8544`):** Completed **Epic `CW #8423` (3/3)**.
- **`DF` Metabolic CLI & Exorcist Cloud Local Demo (`#8486`, `#8487`, `#8491`, `#8566`):** Added `metabolic_cmd.py`, bounty scout, ledger, triple-lock dossier gate, and local demo (**Epic `DF #8452` 3/3**).

## [5.21.57] - 2027-01-01

**63-Commit Sovereign Swarm Mega-Release** (**16/16 consecutive green micro-releases**) shipping **63 merged commits** since `v5.21.56` across **Pure-Blood AST IPC**, **Rust Ghost Hands Privacy Shield**, **Ed25519 Crypto-Agility**, **4-Way Native Binary Parity**, **Unified Capability Ledger**, and **12+ completed Epics** (`BQ`, `BR`, `BP`, `CF`, `CI`, `CK`, `CL`, `CO`, `CP`, `CR`, `CS`, `DE`).

### Added — Pure-Blood AST IPC, Ghost Hands Privacy Shield & Crypto-Agility (`CN`, `CY`, `CU`, `CO`, `DC`)
- **`CN-1` Pure-Blood AST Conflict-Cone IPC (`#8341`, `#8510`):** Strangler-Fig decomposition of `ast_conflict_cones.py` into modular extractors plus Pure-Blood `conflict_cone_ipc.blood`.
- **`CY-1` & `CY-2` Ghost Hands Privacy Shield & Tier-B Safety Walls (`#8439` `#8547`, `#8446` `#8552`):** Added Rust pixel-level privacy capture shield (`privacy_shield.rs`) and extracted cellular Tier-B safety wall policy evaluators.
- **`CU-1` RFC 8032 Ed25519 Verifier (`#8424`, `#8529`):** Zero-dependency crypto-agile Ed25519 signature verifier.
- **`CO` Native Hooks, Latency Report & SovereignKernelABI (`#8340` `#8411`, `#8346` `#8406`, `#8348` `#8482`):** Direct native `hooks.json` cutover, `<5ms` latency report generator, and `SovereignKernelABI` read-only C-ABI benchmark harness.
- **`DC-3` Blind Witness & `DE` Ouroboros Gauntlet (`#8467` `#8521`, `#8473` `#8519`, `#8475` `#8525`, `#8485` `#8528`):** Independent blind witness evaluator for `bus retire`, paired P0 vs P1 polyglot gauntlet, confirmatory `e>=20` receipt generator, and Ghost Studio Canon Law 1 league ledger.

### Fixed & Hardened — Parity, Ledgers, Bus Store, Backpressure & Packaging (`CE`, `CH`, `CI`, `CK`, `CP`, `CR`, `CS`, `DH`)
- **`CH-2` & `CH-3` 4-Way Native Binary Parity & Config Hygiene (`#8388` `#8459`, `#8390` `#8514`):** Added 4-way native binary parity, manifest version/size/SHA256 verification, Python skew checks, bin pruning, and obsolete config cleanup.
- **`CE-2` & `CE-3` Capability Ledger & `SKILL.md` Hygiene (`#8354` `#8511`, `#8355` `#8428`):** Unified `capability_ledger` schema with locked writes and `exec_receipt` `skill_id` guard; isolated pytest from prod `degraded_organs.jsonl` and fixed 63 `SKILL.md` lint violations.
- **`CI` Thin Bootstrappers (`#8395` `#8512`, `#8397` `#8488`):** Shrunk `install.sh` and `install.ps1` to thin native bootstrappers.
- **`CP` & `CR` SQLite WAL Bus Store & Resource Leases (`#8365` `#8419`, `#8368` `#8421`, `#8373` `#8470`, `#8374` `#8413`):** Pure-stdlib SQLite WAL bus state store, comms dead-endpoint circuit breaker, single-flight upgrade mutex, shared 429/OS headroom backpressure bus, and hardware/build resource leases.
- **`DH-3`, `CK`, `CS`, `CF`, `BQ`, `BR`, `BP`, `CZ-2`, `CJ-3`, `DD-3`:** Exorcised silent `except` blocks with AST ratchet gate (`#8533`), federated `depot://` resolver & `depot.lock.json` (`#8530`), unified `DepotProtocolV1Client` (`#8532`), Tier-0 glob cone compactor (`#8481`), yellow `handoff_prewarm` trigger (`#8415`), `staleness_guard.blood` `2/600/800` SSOT sync (`#8420`), Goose Mode Web/TUI cockpit (`#8520`, `#8531`), polyglot 8-stack profiler adapters (`#8527`), and clean-room cross-OS release upgrade crucible (`#8534`).

## [5.21.56] - 2027-01-01

**Wheel Packaging Parity, Dead-Switch Purge & Downstream Auto-Upgrade Cure** (**15/15 consecutive green micro-releases**) shipping **10+ merged commits** since `v5.21.55`, completing **Epic `CD #8314` (3/3)**, **Epic `CB #8303` (3/3)**, **Epic `BZ #8301` (3/3)**, **`CC-1 #8322` & `CC-2 #8325`**, and **`BY-1 #8290`**.

### Fixed — Wheel Packaging Parity, Dead-Switch Purge & Downstream Auto-Upgrade (`CC`, `BY`)
- **`BY-1` Autopilot Hub & Downstream Auto-Upgrade Cure (`#8290`, `#8324`):** Unstarved the autopilot hub and fixed live downstream auto-upgrade triggers.
- **`CC-1` 11 Dropped PEP-420 Wheel Subpackages (`#8322`, `#8330`):** Packaged 11 previously dropped PEP-420 subpackages in the wheel (`benchmarks`, `board`, `oracle_cells`, `pilots`, `quality`, etc.) and added `scripts/check_wheel_packaging.py` parity gate.
- **`CC-2` Dead-Switch Purge & `hooks.json` Guard (`#8325`, `#8331`):** Removed 4 `FRACTALPUS_ENABLE_*` dead-switches, enforced `hooks.json` empty-`{}` rejection, and purged `skills_mesh` stubs.

### Added & Fixed — Bloat GC, Wiring Gates, Role Integration & Discussion Auto-Reply (`CD`, `CB`, `BZ`)
- **`CD-1` SmartScript vN GC & `bus status` Cure (`#8315`, `#8335`):** Added SmartScript vN GC, `bus status` discovery/BOM/error handling, and JSONL quarantine.
- **`CD-2` `hands seats/spine` CLI & Reachability Gate (`#8316`, `#8332`):** Wired `seat_scheduler` & `multi_seat_spine` into `hands` CLI and added `scripts/check_organ_wiring.py` reachability gate.
- **`CD-3` Wave-2 Role Integration & `board close --sha` (`#8318`, `#8336`):** Wired Wave-2 self-evolving role integration, `board close --sha`, and `spec_quality_guard` cure.
- **`CB-1` Verified Routing Outcomes & Bandit Hydration (`#8305`, `#8310`):** Emitted complete verified routing outcomes and hydrated the specialization bandit on boot (completing **Epic `CB #8303` 3/3**).
- **`BZ-1` & `BZ-2` Discussion Auto-Reply Loop (`#8302` `#8311`, `#8304` `#8312`):** Added idempotent airlocked discussion reply guard & intake subsystem (completing **Epic `BZ #8301` 3/3**).

## [5.21.55] - 2027-01-01

**Self-Evolving Specialist Roles & Verified Ledger Micro-Release** (**14/14 consecutive green micro-releases**) shipping **6 merged commits** since `v5.21.54`, completing **P0 Epic `CA #8297` (3/3)** plus **`CB-2 #8307`**, **`CB-3 #8308`**, and **`BZ-3 #8306`**.

### Added — Self-Evolving Specialist Roles, Personas & Overlays (`CA`)
- **`CA-1` Repo-Local `RoleSpecV1` Registry & Overlay Cure (`#8298`, `#8327`):** Added repo-local `RoleSpecV1` registry/selector, 1200-char overlay cure, and live organ probe.
- **`CA-2` Role Outcome Attribution, Evolver & Autophagy (`#8299`, `#8313`):** Added closed-loop outcome attribution, shadow-verify evolver, and autophagy TTL GC.
- **`CA-3` `fractalpus roles` CLI & Bundled Pack (`#8300`, `#8323`):** Added auto-discovered `fractalpus roles` CLI cell and bundled `role-evolver` SmartScript pack.

### Added & Fixed — Constitution Evolution, Verified Ledger & Discussion Reply (`CB`, `BZ`)
- **`CB-2` Bounded Notices & Verified Ledger Receipts (`#8307`, `#8320`):** Bounded pending notices `<256KB`, advanced cursor monotonically, and recorded verified ledger receipts.
- **`CB-3` Constitution Kernel & Downstream Bootstrap (`#8308`, `#8319`):** Fixed `constitution_kernel` `PORTAL_URIS`, baseline manifest, immutable guard, and downstream bootstrap.
- **`BZ-3` `reply-discussion` CLI with Airlock Guard (`#8306`, `#8317`):** Added auto-discovered `reply-discussion` CLI with airlock guard and idempotency checks.

## [5.21.54] - 2027-01-01

**Living GitHub Memory Mega-Release** (**13/13 consecutive green micro-releases**) shipping **10 merged commits** since `v5.21.53`, completing **Epic `BV #8254` (3/3)**, **Epic `BT #8259` (3/3)**, **Epic `BU #8250`**, **Epic `BN #8188` (3/3 Pure-Blood S0)**, and **`BX-2 #8275`**.

### Added — Living GitHub Memory, Hollow-Spec Auditing & Zero-Subprocess Hooks (`BV`, `BT`, `BU`)
- **`BV-1` Shared Atomic Living Issue Mirror Cache (`#8256`, `#8281`):** Shared atomic living issue mirror cache & ETag/304 autopilot sync.
- **`BV-2` Zero-Subprocess SessionStart & Compaction Re-Hydration (`#8260`, `#8284`):** Zero-subprocess `SessionStart`, compaction re-hydration, `shifts/active/` fix & diff-only drift nudge.
- **`BV-3` 4-Tier Depot Auto-Import & Launch Hydration (`#8266`, `#8295`):** 4-tier depot auto-import & living issue launch hydration.
- **`BT-2` & `BT-3` Hollow-Spec Detector & Rich Living Plans (`#8265` `#8280`, `#8269` `#8287`):** Added `QUALITY_FINDING_KINDS` hollow-spec audit detector + `board enrich` CLI, and P0 `gh-portal` rich living plans & anti-stub fallback.
- **`BU` Living Memory Launch Gate & Closeout (`#8253` `#8279`, `#8257` `#8293`):** Added multi-level launch open-state & living-spec gate plus structured living memory closeout & `--auto-enrich-closeout`.

### Added — Pure-Blood S0 & Baseline-Relative Doctor Budgets (`BN`, `BX-2`)
- **Pure-Blood S0 (`BN-2/3`):** Added fast-tick pressure digest (`#8274`) and `freshness_decay_s0` half-life evaluator (`#8271`).
- **`BX-2` Doctor Timeout Cure (`#8275`, `#8296`):** Baseline-relative `powershell_profile` budget and atomic mtime-cached `compiled_code_guards`.

## [5.21.53] - 2027-01-01

Pure-Blood S0, Routing Arbitrage & Living Memory micro-release (**12/12 consecutive green micro-releases**) shipping **10 merged commits** since `v5.21.52`, completing **Epic `BF #8159` (3/3 Pure-Blood S0)**, **Epic `BG #8164` (4/4)**, **Epic `BO #8190` (4/4)**, **`BN-1/2`**, **`BW-1 #8278`**, and **`BT-1 #8282`**.

### Added — Pure-Blood S0 Modules, Routing Arbitrage, Airlock & Living Memory
- **Pure-Blood S0 (`BF #8159`, `BN-1`):** Added Pure-Blood S0 dirty-tile hash batch delta (`#8276`), diff-scope fast classifier (`#8224`), and lease-expiry & contention scorer (`#8245`).
- **Routing, Backpressure & Session Pool (`BG-3`, `BO-1/3`):** Added live Thompson/Pareto reward calibrator (`#8234`), live S2 floor cost/latency arbitrage verifier (`#8263`), and unbounded session-pool health & idle-reclamation broker (`#8249`).
- **Public Airlock, Living GitHub Memory & Stale-Seat Audit (`BT-1`, `BW-1`, `BN-2`):** Added fail-closed public airlock & 3-gear spec quality guard (`#8282`), Living GitHub Memory doctrine / PCP contracts / skill pointers (`#8278`), and stale-seat eviction audit ledger (`#8247`).

### Fixed — Linked Worktree Root Resolution (`BO-4`)
- **`BO-4` `plan_contract_gate` Worktree Root (`#8207`, `#8270`):** Resolve linked worktree root cleanly inside `plan_contract_gate`.

## [5.21.52] - 2027-01-01

Mega-Wave micro-release (**11/11 consecutive green micro-releases**) shipping **23 merged commits** since `v5.21.51`, completing **Epic `BE #8155` (3/3)**, **Epic `BI #8172` (3/3)**, **Epic `BJ #8176` (3/3)**, **Epic `BK #8180` (3/3)**, **Epic `BD` (3/3)**, **`BG-1/2`**, **`BH-1/3`**, **`BF-2`**, **`RSI-AY3`**, and Canon Law 1 / perceptual freshness calibrators.

### Added — World-Fabric, Ghost Hands, HUD, Self-Healing & Transactional Upgrade
- **World-Fabric & Desktop Pool (`BD`, `BE`, `#8189`, `#8192`):** Added z-order collision arbiter wired into `seat_fabric_supervisor` (`#8219`), cross-seat tile-diff streaming broker (`#8220`), DPI-aware multi-monitor viewport router (`#8239`), OS hardware trajectory smoothness & provenance verifier (`#8222`), pixel/UIA read-only cross-check arbiter (`#8233`), frame-delta confidence calibrator (`#8243`), adaptive perceptual freshness decay calibrator (`#8241`), and Canon Law 1 seat boundary & window-ownership verifier (`#8244`).
- **HUD, Timeline & Zero-Jargon Narration (`BI #8172`):** Added live multi-train velocity & OS headroom cockpit renderer (`#8228`), zero-jargon plain-English wave narrator (`#8237`), and interactive HTML/JSON swarm timeline exporter (`#8231`).
- **Epistemic Auto-Heal & RSI (`BJ #8176`):** Added live degraded-organ auto-heal probe (`#8226`), recurring scar-to-preflight-check synthesizer (`#8227`), and cross-shift memory-cone compression fidelity verifier (`#8238`).
- **Transactional Upgrade, Fuzzing & Smoke (`BK #8180`):** Added stage-verify-swap transactional upgrade integrity verifier (`#8229`), isolated wheel+plugin smoke probe cell (`#8242`), and adversarial consent & Bucket-A redaction fuzz suite (`#8235`).
- **Backpressure, Auto-Nudge, WAL Compiler & Signed Bundles (`BG-1/2`, `BH-1/3`, `BF-2`):** Added proactive stalled-child auto-nudge wired into `wake.py` (`#8225`), live OS RAM/CPU/429 backpressure wave governor (`#8223`), WAL motif compiler with shadow-verify receipt (`#8232`), `smartscript.v2.1` signed-bundle verifier wired into `depot_verifier` (`#8240`), and Pure-Blood S0 adaptive backoff jitter window (`#8230`).

### Fixed — Wiring Parity (`RSI-AY3`)
- **`RSI-AY3` Plural Rust Test Recognition (`#8168`, `#8221`):** Recognized `tests_*.rs` and `*_tests.rs` plural Rust test files in wiring gates.

## [5.21.51] - 2027-01-01

Mega-Release (**10/10 consecutive micro-releases**) shipping **7 merged commits** since `v5.21.50`, completing **P0 Epic `BC #8134` (3/3)**, **Epic `BA #8119` (3/3)**, **Epic `BB #8123` (3/3)**, and **`AY-3 #8103`** Rust `ghost-hands-cli`.

### Fixed — Zero `.lock.lock`, Multi-Location Native Sync & Ghost Hands Live Probe (`BC #8134`)
- **`BC-1` Pure-Blood Zero `.lock.lock` Cure (`#8135`, `#8148`):** Eliminated final 3 `.lock.lock` calls in Blood and hardened `try_inbox_lock`.
- **`BC-2` Live Status CLI Probe & Capture (`#8136`, `#8146`):** Added live status CLI probe and compatible capture invocation in Ghost Hands.
- **`BC-3` Multi-Location Native Binary Sync (`#8137`, `#8150`):** Added multi-location native binary sync and short-podcast grounding calibration.

### Added — Rust `ghost-hands-cli`, Shared Gate CLI & Pre-Redacted Studio Receipts (`AY-3`, `BA`, `BB-3`)
- **`AY-3` Rust `ghost-hands-cli` (`#8103`, `#8139`):** Added subcommand `--help`, `--action text`, and RAII `--modifiers`.
- **`BA-1` & `BA-3` Incremental CI & Shared Gate CLI (`#8120` `#8147`, `#8122` `#8149`):** Added shared `_gate_cli` argparse helper wired into `anti_theater_guard`, enabled `--include-tests` on changed tests in `ci.yml`, and optimized `blood-fastpath.yml` shallow fetch.
- **`BB-3` Pre-Redacted Studio Summary & Doc-Parity Verifier (`#8126`, `#8151`):** Added pre-redacted studio summary receipt and SmartScript doc-parity verifier.

## [5.21.50] - 2027-01-01

Landmark **v5.21.50** micro-release shipping **13 merged commits** since `v5.21.49`, completing **Epic `AZ #8094` (3/3 — Discussion `#8078`)**, **Epic `AX #8089` (3/3)**, **Epic `AW` (3/3)**, **Epic `AV #8083` (`AV-2 #8113`)**, **`BA-2 #8142`**, **`#8131`**, and **`#8132`**.

### Fixed — Daemon-Preserving Retire, MCP Inbox, Redactor & Version Skew (`AZ`, `AW`, `AV-2`)
- **`AZ-1` Repo-Scoped `recover-intent` & `exorcise` (`#8095`, `#8133`):** Added repo-scoped `recover-intent` and `exorcise` with partial-receipt timeouts.
- **`AZ-2` Push-Guaranteed Bus Contract (`#8097`, `#8128`):** Added push-guaranteed live/dry-run contract & recipient liveness check.
- **`AZ-3` Daemon-Preserving Retire & Junction Guard (`#8098`, `#8141`):** Daemon-preserving retire, feedback ledger normalization & NTFS junction guard.
- **`AW-1` Unmask `org_bus` ImportError & `parity.version_skew` (`#8088`, `#8129`):** Unmasked `org_bus` `ImportError` and added `parity.version_skew` doctor check.
- **`AW-2` Downstream Arrival Tablets Parity (`#8090`, `#8127`):** Downstream parity for arrival tablets & JSONL store.
- **`AW-3` Explicit Workspace & Spool Diagnostics (`#8092`, `#8130`):** Honored explicit workspace and diagnosed spool corruption in MCP `bus_inbox`.
- **`AV-2` Strict `repo_slug` Prose Slash-Pairs (`#8085`, `#8113`):** Preserved English prose slash-pairs in strict `repo_slug` redactor.

### Added — Lock Diagnostics, Override Ledger, Symbol Parity & Sub-Second Gate Scoping
- **Windows Lock Backoff & Override Ledger (`AX #8089`):** Added bounded Windows lock retry + holder-PID diagnostics & `utf-8-sig` BOM hardening (`#8117`), staleness config-hash & bidirectional zone recompute (`#8140`), and cross-shift pinned override ledger & compactor injection (`#8138`).
- **Fastpath Parity, Foreground TTL & Gate Scoping (`#8100`, `#8101`, `BA-2`):** Added `cli_fastpath` symbol parity contract + JSON error envelopes + `ghost_hands_cli_version` (`#8131`), short-TTL `--arm-foreground` CLI flag cited in `safety_walls` (`#8132`), and sub-second `--changed-files`/`--git-diff` scoping for gates (`#8142`).

## [5.21.49] - 2027-01-01

Autonomous Supervisor, World-Fabric & Multi-Seat micro-release shipping **13 merged commits** since `v5.21.48`, completing **Epic `AT #8072` (3/3)**, **Epic `AU #8079` (3/3)**, **Epic `AJ #7992` (3/3)**, **Epic `AQ #8047` (3/3)**, **`AV-1 #8115`**, **`AV-3 #8112`**, and Canon Law 1 lease/telemetry/occlusion modules.

### Fixed — SmartScripts Dispatch & CLI Hygiene (`AV-1`, `AV-3`)
- **`AV-1` Unified SmartScripts Run Dispatch (`#8084`, `#8115`):** Unified run dispatch for bundled packs and `ops_pack` plus non-JSON error details.
- **`AV-3` Public Hygiene `--repo-root` & Bus Help (`#8086`, `#8112`):** Added `--repo-root` alias to `check_public_hygiene` and filled missing `bus --help` summaries.

### Added — Stall Forensics, Operator HUD, Visual Anomaly, Backpressure & Occlusion
- **Autonomous Supervisor & HUD (`AT #8072`):** Added autonomous stall forensics engine (`#8107`), unified live plain-English operator status surfacer (`#8108`), and SmartScripts v2 live telemetry & ledger verifier (`#8110`).
- **World-Fabric, Economics & Checkpoints (`AU #8079`, `AQ-3`, `AJ-1`):** Added cross-seat visual anomaly detector (`#8111`), deterministic multi-seat session checkpoint ledger (`#8105`), adaptive backpressure telemetry dashboard (`#8114`), grounding cache warm-start & cold-boot amortization (`#8071`), and lock-free `PheromoneDigestCache` wired into router (`#8106`).
- **Canon Law 1 Arbitration, Occlusion & Hardware Action Ledger (`#8069`, `#8070`, `#8073`):** Added cross-seat occlusion invalidation bus (`#8104`), generic hardware action telemetry ledger (`#8109`), and multi-seat Canon Law 1 lease & focus-safety arbitrator (`#8102`).

## [5.21.48] - 2027-01-01

Landmark Pure-Blood Self-Ops & Ghost Hands v2 micro-release shipping **18 merged commits** since `v5.21.47`, completing **P0 Epic `AO #8032` (4/4)**, **Epic `AP #8037` (3/3)**, **`AR-1 #8052`**, **`AQ-1/2`**, **`AJ-2 #7994`**, **`AM-3 #8020`**, and downstream/audio/tile verifiers.

### Fixed — Pure-Blood `.lock.lock` Cure, `<1s` Upgrade Fastpath & Live Ghost Hands (`AO #8032`, `AP #8037`)
- **`AO-1` Pure-Blood `0/0` `.lock.lock` Cure (`#8033`, `#8057`):** Passed target path to `try_lock_path` to eliminate `.lock.lock` double-suffix creation across hooks and native Blood.
- **`AO-2` `<1s` `upgrade` Fastpath & Stage Timings (`#8034`, `#8058`):** Registered `upgrade` in `cli_fastpath` and emitted unbuffered per-stage timings.
- **`AO-3` `hooks.stripped_path_canary` Resilience (`#8035`, `#8060`):** Hardened `hooks.stripped_path_canary` against multi-agent load timeouts.
- **`AO-4` Organ Wiring AST Fallback (`#8036`, `#8061`):** Fall back to AST consumer check when `diff_gate` has partial facade-getter entries.
- **`AP-1` `hands status` Schema Parity (`#8038`, `#8056`):** Enriched `hands status` schema parity and browser discovery.
- **`AP-2` Live DXGI `capture_desktop_surface` (`#8039`, `#8059`):** Wired `capture_desktop_surface` to discovered `ghost-hands-cli(.exe)`.
- **`AP-3` Pure-Blood + Python L1 Brain Artifact Allowlist (`#8040`, `#8062`):** Allowed case-insensitive L1 writes to own brain artifact dir (`done.json` / `deliverable.md`) across Blood and Python.

### Added — Conflict Preflight, Multi-Seat Handoff, Canaries & Audio/Tile Auditors
- **Speculative Wave-Plan & Multi-Train (`AJ-2`, `AM-2/3`):** Added sub-10ms speculative wave-plan conflict-cone preflight (`#8027`), multi-train conflict auto-healer planner (`#8055`), and 75%/85% handoff stress verifier (`#8046`).
- **World-Fabric, Pacing & Audio (`AQ-1/2`, `TileDiffRoiAuditor`):** Added `SurfaceHandoffBroker` wired into `MultiSeatCoherenceBroker` (`#8063`), input pacing SLO watchdog (`#8065`), `TileDiffRoiAuditor` wired into `DirtyRegionHashCache` (`#8045`), and objective audio-waveform RMS/SNR & silence-ratio verifier (`#8043`).
- **Executive HUD, Fleet Self-Heal & Post-Cut Canary (`AR-1/2/3`):** Added end-to-end release post-cut canary (`#8064`), live multi-train executive swarm digest exporter (`#8067`), fleet self-healing verifier wired into `ops_pack` (`#8066`), and downstream 75/85 auto-migration & doctor-parity verifier (`#8044`).

## [5.21.47] - 2027-01-01

Honesty, Census & Persistent Grounding micro-release shipping **7 merged commits** since `v5.21.46`, completing **P0 Epic `AL #8001` (4/4)** and **Epic `AK #7995` (3/3)**.

### Fixed — P0 Epic `AL #8001` (Honesty, Census, Concurrency & Atomic Receipts)
- **`AL-1` Live-Verified Artifact Gate (`#8002`, `#8026`):** Require verified artifact before emitting `live_verified` crucible receipts.
- **`AL-2` Census & Worktree Walk Cure (`#8003`, `#8024`):** Prevent `site-packages` `.ops` writes and prune `.worktrees` top-down in census/auditors.
- **`AL-3` Zero Invented Worker Caps (`#8004`, `#8025`):** Removed invented `ThreadPool` worker caps across concurrency paths.
- **`AL-4` Atomic Broadcast Receipts (`#8005`, `#8028`):** Stopped swallowing broadcast errors in `desktop_pool` and switched receipt writes to atomic writes.

### Added — Persistent Grounding, Trajectory Drift & Seat Memory Governor (`AK #7995`)
- **`AK-1` Persistent Cross-Seat Grounding Index (`#7996`, `#8029`):** Added persistent cross-seat grounding index in `world_fabric`.
- **`AK-2` Trajectory Drift Verifier (`#7998`, `#8030`):** Added deterministic Canon Law 1 trajectory drift verifier & smoke P0 fixes.
- **`AK-3` Hardware-Pressure Seat Memory Governor (`#7999`, `#8015`):** Added hardware-pressure `SeatMemoryGovernor` in `desktop_pool`.

## [5.21.46] - 2027-01-01

Forensic Self-Ops Cure & Multi-Seat Soak micro-release shipping **12 merged commits** since `v5.21.45`, completing **Epic `AH #7967` (3/3 Forensic Self-Ops Cure)**, **P0 Epic `AG #7961` (3/3)**, **Epic `AD #7948` (3/3)**, **`AC-3 #7949`**, **`AE-1 #7954`**, and **`AE-3 #7957`**.

### Fixed — Forensic Self-Ops Cure (`AH #7967`) & P0 Ghost Hands (`AG #7961`)
- **`AH-1` Fast `--skip-wheel`/`--skip-native` Path & Stage Timings (`#7968`, `#8008`):** Honored `--skip-wheel`/`--skip-native` fast path in `upgrade --local-main` and emitted per-stage timings.
- **`AH-2` & `AH-3` Zero Double `.lock.lock` Cure (`#7969` `#8007`, `#7970` `#8009`):** Made `.lock` and sidecar lock path derivation idempotent across hooks, bus, ledger, coalescer, and comms.
- **`AG-1` Bootstrap & Browser-Farm Dispatch (`#7962`, `#8006`):** Repaired `_load_hands_bootstrap` and browser-farm CLI dispatch.
- **`AG-3` L1 Brain Artifact Guard (`#7964`, `#7989`):** Allowed L1 coordinators to write `DONE.json` & `deliverable.md` inside their own brain artifact dir.

### Added — Hardware Soaks, Speculative Merge Train, Pressure Governor & Staging
- **Multi-Seat Hardware & Focus Soaks (`AD #7948`):** Added multi-seat hardware-only action replay & latency soak (`#7984`), fail-closed visual/audio assertion receipt verifier (`#7985`), and HDESK zero-focus-steal & popup-immunity soak (`#7987`).
- **Cross-OS Staging, Governor & Speculative Merge (`AG-2`, `AE-1/3`, `AC-3`):** Added cross-OS `ghost-hands-cli(.exe)` discovery & staging (`#7988`), `AdaptivePressureGovernor` wired into `machine_pressure_broker` (`#7990`), zero-stall multi-train speculative merge coordinator (`#8000`), and code-generates-prose skill manifest renderer (`#7991`).

## [5.21.45] - 2027-01-01

Multi-seat lease, bounded upgrade & parity micro-release shipping **13 merged commits** since `v5.21.44`, completing **Epic `AB #7937` (3/3)**, **Epic `ZZ #7915` (3/3)**, **Epic `ZY #7912` (3/3)**, **`AA-2 #7935`**, **`AA-3 #7938`**, **`AA-1 #7933`** bounded top-down `os.walk` cure, and **`AC-1 #7946`** dual-blade AST auditor.

### Fixed — Upgrade Walk, Legacy Schema & Test Hygiene
- **`AA-1` Bounded Top-Down `os.walk` & Legacy Schema Keys (`#7933`, `#7966`):** Bounded top-down `os.walk` in upgrade/schema paths and declared legacy schema keys to eliminate post-lockfile `upgrade --local-main` hangs.
- **`ZZ-3` PCP Safety-Net Test Parity (`#7919`, `#7936`):** Aligned PCP safety-net test with push-first v2 contract.

### Added — Multi-Seat Lease Broker, Fleet Canaries, Packaging & Auditors
- **Multi-Seat Lease, Telemetry & Provenance (`AB #7937`):** Added deadlock-free `MultiSeatActionLeaseBroker` wired into `SeatPoolScheduler` (`#7971`), live frame-delta compression & cache-invalidation telemetry (`#7974`), and Canon Law 1 hardware input provenance auditor (`#7973`).
- **Consumer Convergence, Native CLI & Packaging Gates (`ZZ`, `ZY`, `AA`):** Added Pure-Blood native CLI board delegation hint & flag parity tests (`#7930`), clean-room wheel import parity & scripts leakage gate (`#7944`), enrolled-fleet dry-run convergence canary (`#7942`), consumer live convergence & dry-run diff gate (`#7965`), live read-only desktop fabric smoke runner (`#7943`), and `self-heal-and-verify` ops SmartScript pack (`#7934`).
- **Attribution & Anti-Monkey-Paw Auditing (`AA-3`, `AC-1`):** Added `exec_receipts` `skill_id` and savings attribution gate (`#7972`) and dual-blade anti-monkey-paw AST auditor (`#7976`).

## [5.21.44] - 2027-01-01

Self-Ops Cure & Live E2E Proof micro-release shipping **15 merged commits** since `v5.21.43`, completing **Epic `ZV #7891` (3/3 P0 Self-Ops Cure)**, **Epic `ZT #7876` (3/3)**, **Epic `ZS #7872` (3/3)**, **Epic `ZQ #7850` (3/3)**, **Epic `YI #7588` (3/3)**, **Epic `ZU #7880`**, and **`ZX-1 #7906`**.

### Fixed — P0 Self-Ops Cure (`ZV #7891`) & Federation Consent
- **`ZV-1` Bounded `local-main` Plugin Tree Walk (`#7892`, `#7922`):** Fixed `fractalpus upgrade --local-main` hang/748MB RAM walk by bounding the local-main plugin tree walk and pruning NTFS junctions.
- **`ZV-2` Double `.lock.lock` Elimination (`#7893`, `#7920`):** Eliminated double `.lock.lock` file creation and added safe stale lock auto-eviction.
- **`ZV-3` Squash-Merge Aware Worktree Pruner (`#7894`, `#7924`):** Added safe post-merge & squash-merge linked worktree pruning to keep linked worktrees clean and `<20`.
- **Federation Consent Bridge (`#7883`, `#7897`):** Pass verbatim consent receipts through bridge and airlock tests.

### Added — E2E Proofs, Pure-Blood Parity Bridges & Read-Only Fusion
- **End-to-End Crucibles & Proofs (`ZS`, `ZT`, `ZU-3`):** Added live concurrent bus-scale directory stress crucible (`#7910`), 4-stage shift-rotation E2E crucible (`#7921`), closed-loop SmartScript self-healing E2E crucible (`#7901`), multi-seat world-fabric E2E benchmark (`#7898`), focus-isolation & human-yield endurance E2E proof (`#7899`), `<50ms` zero-jargon Mission Control HUD E2E proof (`#7908`), and clean-room consumer upgrade & shadow-free doctor parity crucible (`#7911`).
- **Pure-Blood S0 & Parity Bridges (`YI-1`, `ZX-1`):** Added constant-time HMAC receipt tamper verifier in Pure-Blood S0 (`#7838`) and wired `YK-1 conflict_cone_s0` + `YK-2 scar_dedup_s0` parity bridges (`#7925`).
- **Desktop Pool & World-Fabric Fusion (`ZQ-1`, `ZQ-3`):** Added read-only UIA/AX + pixel-hash fusion matcher (`#7896`) and cross-seat clipboard/focus isolation guard (`#7887`).

## [5.21.43] - 2027-01-01

Major Gen-2 micro-release shipping **35 merged commits** since `v5.21.42`, including **7 full epics** (`ZE`, `ZD`, `YK`, `ZI`, `ZJ`, `ZO`, `ZN`), SmartScript self-healing (`ZM`), Test Hygiene (`ZL`), Pure-Blood `YI` modules, P0 shadow binary eviction (`ZR-4`), and Wave-5/6 foundation modules (`ZP-1/2`, `ZQ-2`, `ZR-1/2`).

### Added — World-State Fabric, HUD, Self-Healing SmartScripts & Studio Provenance
- **Gen-2 World-State Fabric & Endurance (`ZJ`, `ZN`, `ZP`, `ZQ`):** Added `shared_grounding_receipts.py` (`#7845`), Canon Law 1 `studio_hardware_verifier.py` (`#7831`), `production_endurance_crucible.py` (`#7830`), `cross_seat_grounding_router.py` (`#7867`), `speculative_tile_prefetcher.py` (`#7862`), deterministic `world_state_replay_debugger.py` (`#7868`), low-contention directory & shift-card snapshot cache (`#7886`), prewarm-to-rotation lossless hydration verifier (`#7885`), and `<16ms` human-input-yield & hardware motion verifier (`#7870`).
- **Zero-Jargon Mission Control HUD & Narrator (`ZI`, `ZR`):** Added Sidebar Tentacle HUD projection (`#7807`), plain-English multi-train mission control narrator (`#7888`), and atomic multi-repo convergence receipt ledger (`#7874`).
- **SmartScript Self-Healing & Hot-Swap (`ZM`):** Added drift detector wired into canary (`#7861`), shadow-verified self-healing recompiler (`#7846`), and rollback-safe SHA-256 sealed hot-swap cutover receipts (`#7864`).
- **Canon Law 1 Studio Provenance & Privacy (`ZO`):** Added generic audio/visual render provenance verifier (`#7865`), virtual-desktop focus-isolation telemetry (`#7860`), and local media privacy rail auditor (`#7866`).
- **Pure-Blood S0, Federation, Economics & Disjointness (`YK`, `YI`, `ZK-3`):** Added `seal_expiry_check` (`#7810`), `route_scorer.blood` (`#7839`), zero-copy bus envelope hygiene linter (`#7863`), nonzero token-savings attribution in `capability_savings_ledger` (`#7808`), fail-closed pre-launch disjointness verifier (`#7837`), intent drift receipt emitter (`#7835`), and cross-repo tenant isolation & redaction guard (`#7833`).

### Fixed — Shadow Binary Eviction, Fail-Closed Hardening & Test Hygiene
- **P0 Native Shadow Binary Eviction (`ZR-4 #7859`, `#7871`):** Detect and evict disguised native shadow binaries at `~/.local/bin/fractalpus(.exe)` that shadow the Python CLI shim.
- **Fail-Closed Hardening (`TN-2`, Federation, RSI):** Hardened `proof_receipt` and `scar_compiler` (`#7843`), federation airlock/consent boundaries (`#7842`), compounding and wave scorecards (`#7834`), and Merkle boolean seq exception + 500-entry root chain (`#7841`).
- **Test Hygiene, Worktrees & Onboarding (`ZL`, `polyglot_onboard`):** Restored `.ops/smartscripts` discovery (`#7832`), isolated `skills_count` discovery in feedback collector tests (`#7869`), reconciled disable-slash-command contract (`#7836`), added `resolve_canonical_db` kwarg (`#7840`), and skipped `.worktrees`/`worktrees` in `polyglot_onboard` (`#7844`).

## [5.21.42] - 2027-01-01

Quick-Strike & Gen-2 micro-release shipping **19 merged commits** since `v5.21.41`, completing ALL 3 Quick-Strike epics (**`ZF #7760`**, **`ZG #7764`**, **`ZH #7768`** — 9/9 PRs), **`Epic ZE #7746`**, **`Epic YL #7606`**, **`ZK-1 #7777`**, **`ZK-2 #7778`**, **`ZD-1 #7742`**, and **`YK-1 #7607`**.

### Fixed — Quick-Strike Epics (`ZF`, `ZG`, `ZH`)
- **`ZF-1` Handoff Prewarm Kwarg Parity (`#7761`, `#7779`):** Aligned `handoff_prewarm.py` `conversation_id` kwarg when calling `synthesize_lossless_shift_handoff`.
- **`ZF-2` SmartScripts Health & Attribution Parity (`#7762`, `#7801`):** Unified `health.json`/`active.json` fields, failure tails, and `skill_id` attribution across `blood-check`, `blood-test`, and `retire-and-prune`.
- **`ZF-3` Lockfile Sync & Upgrade Single-Flight Mutex (`#7763`, `#7797`):** Synced legacy `version`/`plugin_version` keys in `.ops/fractalpus.lock.json` during upgrade and added a `local_self_upgrade` single-flight mutex.
- **`ZG-1` Dead-Endpoint Circuit Breaker (`#7765`, `#7813`):** Added `WinError 10061` / `ECONNREFUSED` dead-endpoint circuit breaker in the `commsPush` router.
- **`ZG-2` Fail-Closed Root Checkout Guard (`#7766`, `#7793`):** Made `hooks/guards/root_checkout_guard.py` fail closed on empty caller level and removed the dead L1 exemption.
- **`ZG-3` Stack Profiler Worktree Exclusion (`#7767`, `#7785`):** Excluded orphan `.worktrees/` and `worktrees/` directories from the stack/repo profiler.
- **`ZH-1` Strict Redaction Prose-Slash Fix (`#7769`, `#7790`):** Reduced `repo_slug` prose-slash false positives in `feedback verify --redaction strict`.
- **`ZH-2` Feedback Collector Ledger & CLI/Skill Parity (`#7770`, `#7787`):** Fixed `tokens_saved_est` / rotated `.prev.jsonl` rollup plus `--swarm`/`--gearing` CLI and `SKILL.md` `--focus` parity.
- **`ZH-3` Degraded-Organ UTC Timestamp Reader & Test Isolation (`#7771`, `#7789`):** Fixed degraded-organ UTC timestamp reader mismatch and guarded pytest cwd writes from polluting production `.ops/degraded_organs.jsonl`.

### Added — World-State Fabric, Worktree Consolidation, Epistemic & S0 Modules
- **World-State Fabric (`ZE-1 #7747`, `ZE-2 #7748`, `ZE-3 #7749`, `ZD-1 #7742`):** Added cross-seat `surface_identity_tracker.py` (`#7794`), `dirty_region_hash_cache.py` (`#7791`), DPI-aware `viewport_bounds_normalizer.py` (`#7788`), and stateful `TileCoherenceValidator` with bridge wiring (`#7786`).
- **Worktree Hygiene (`ZK-1 #7777`, `ZK-2 #7778`):** Consolidated linked worktree root onto `.ops/worktrees/` (`#7811`) and added auto-pruning of merged local branches and stale release worktrees in `autopilot`/`doctor` (`#7812`).
- **Epistemic, Merkle, Immune & S0 (`YL #7606`, `YK-1 #7607`):** Added calibrated abstention policy (`#7795`), deterministic Merkle chain integrity auditor (`#7798`), Reason+Expiry antibody freshness gate (`#7799`), and `cone_overlap_matrix` S0 module with parity tests (`#7802`).

## [5.21.41] - 2027-01-01

Landmark release shipping **58 merged commits** since `v5.21.40`, covering ALL 8 Shift-41 epics (`YV`, `YW`, `YX`, `YY`, `YZ`, `ZA`, `ZB`, `ZC`) and ALL Shift-40 epics (`YN`-`YU`).

### Fixed - Windows Crash Cure, Context-First Budgets, Exorcism & Feedback
- **Windows `os.kill` Antigravity Crash Cure + AST CI Gate (`YR`, `YU-1 #7697`):** Guarded all remaining Windows `os.kill(pid, 0)` sites (including `blood_build_cache.py`) with Win32 PID probes and added an autonomic AST CI gate so Antigravity never crashes on stale/probed PIDs.
- **75%/85% Context-First Shift Budgets & Downstream Auto-Migration (`YX-1 #7733`, `YX-2 #7732`):** Unified `0.75/0.85` Context-First budgets (`context_first_when_tokens_present=true`, `yellow_turns=600`, `red_turns=800`, `max_pcp_chars=32768`, `implementation_plan.md` coordinator glob) across Python and freshly compiled Native Blood (`fractalpus-native.exe`), shipped downstream defaults in `fractalpus.config.json`, and added automatic migration of legacy `0.32/0.40` configs during `fractalpus upgrade` while preserving custom overrides.
- **19-Demon Sandbag Cap & Standing-Authority Skill Exorcism (`YY-2 #7734`, `YY-3 #7731`):** Raised artificial sandbagging caps, added Windows-safe timeouts, and purged outdated Demon #19 skill restrictions.
- **Live-Host Residuals, Feedback & Performance (`YN`, `YP`, `YR`, `YU-2 #7698`, `YU-3 #7696`, `ZC`):** Fixed `autopilot status` native hub PID detection, `smartscripts doctor` `capability_index.json` staleness, `anti_theater_guard` `--files` scoping, `merge-closeout` idempotency, `bus launch-one` dedup, `fast_spawn` `project_id` inheritance, `/feedback` swarm dispatch & telemetry E2E (`#7750`, `#7753`, `#7758`), plus **20x `PostToolUse` latency speedup (`204ms -> 10ms`)** and **23x preflight speedup (`1867ms -> 81ms`)**.

### Added - True Lossless 3-Gear Handoff Engine & Gen-2 Real-Computer Fabric
- **True Lossless 3-Gear Handoff Engine (`YX-3 #7728`, `YY-1 #7726`, `YY-2 #7734`):** Eliminated lossy handoff sabotages, added `fractalpus handoff prewarm` 75% YELLOW async pre-warm pipeline, hydration un-mangling, verbatim Founder-turn preservation, and handoff fidelity verification.
- **Gen-2 Multi-Seat Real-Computer Studio & World-State Fabric (`YO`, `YM`, `YQ`, `YS`, `YT`, `YV`, `YW`, `YZ`, `ZA`, `ZB`):** Added WGC/DXGI dirty-tile delta pipeline, read-only UIA perception cache, hosted `jev-1.16.0` visual grounding fanout cache, `MultiSeatCoherenceBroker`, `seat_freshness_reaper`, `MultiSeatPressureBalancer`, `multi_seat_lease_reaper`, `superlinear_roi_receipt`, Canon Law 1 bypass audit, Tier-B pause/resume journal proof, GPU Cycles readiness probe, Blender Cycles fight-scene workflow, REAPER orchestral score & WASAPI workflow, parallel private Chrome CC0 installer, and deliverable pixel/audio auto-verifier.

## [5.21.40] - 2027-01-01

Landmark release shipping **61 merged commits** since `v5.21.39`, including ALL 4 P0 `.39 -> .40` release gates (`YE-1` `#7602`, `YE-2` `#7605`, `YE-3` `#7629`, `YA-1` `#7586`) plus full Gen-2 waves `XV`, `XW`, `XX`, `XY`, `YA`, `YC`, `YD`, `YG`, and `YH`.

### Fixed — P0 Live-Host & Native Delegation Gates (`YE`, `YA`)
- **`YE-1` Live `autopilot status` PID Alignment (`#7602`):** Truthfully report live `native_blood` hub PID, `alive=True`, and prevent stale duplicate hub processes.
- **`YE-2` `smartscripts doctor` & `stats` Reconciliation (`#7605`):** Reconcile `capability_index.json` split-brain (`stale=false`) and fix `smartscripts stats` corrupt/empty JSON warning.
- **`YE-3` Wheel `scripts.config_loader` Imports (`#7629`):** Switch all 25 wheel-packaged `scripts.config_loader` imports to `fractalpus.config_loader` for zero `RuntimeWarning` on isolated installs.
- **`YA-1` Native `board` Delegation (`#7586`):** Delegate `fractalpus board` subcommands cleanly through the native `fractalpus` binary.

### Added — Gen-2 Waves (`XV`, `XW`, `XX`, `XY`, `YC`, `YD`, `YG`, `YH`)
- **Multi-Seat Live Spine, Scaling Harness & Cockpit (`XW`, `YD`):** Multi-seat scaling harness, live world-state cockpit, and runtime verification.
- **4-Gear Real-Computer Runner, Onboarding & Verification Pack (`XY`, `YG`, `YH`):** 4-Gear real-computer runner, onboarding/routes/narrator, and Canon Law 1 verification pack gates.
- **Pure-Blood Train/Shatter, Release/Handoff/Docs-Sync & RSI (`XX`, `YC`, `XV`):** Pure-Blood batch packer & shatter parity, release/handoff/docs-sync upgrades, and live RSI fixes.

## [5.21.39] - 2027-01-01

Supersedes unpublished `v5.21.38` (blocked by live isolated-venv gate catch on `#7473`). Ships **14 additional commits** on top of `v5.21.38` (**75+ total since `v5.21.36`**).

### Fixed — P0 CLI Release Blocker & Bus/Intent Hardening
- **Conflicting `script` Subparser (`#7473`, `#7497`):** Skip already-registered subparsers in `ops_rsi_cell.py` so `fractalpus` Python CLI cleanly coexists with `smartscripts_aliases_cell.py`.
- **`project_id` Inheritance & `recover-intent` (`#7428`/`#7462`, `#7398`/`#7450`):** Resolve `project_id` inheritance in `fast_spawn`/launch dispatch; extract/retry S2 JSON and fail closed under `--mode auto`.

### Added — Sovereign Leases, Speculative Pruner & Pure-Blood Fabric
- **Sovereign & Speculative (`XO-1 #7458`/`#7494`, `XO-3 #7460`/`#7490`):** Crash-safe ephemeral harness lease ledger and backpressure-aware speculative candidate pruner.
- **Ghost Hands & Pure-Blood S0 (`XH-3 #7396`/`#7451`, `#7391`–`#7393`, `#7407`, `#7410`, `#7442`, `#7381`, `#7304`):** Universal hardware-input choreographer, `tier_escalator.blood`, `hdesk_fence.blood`, `desktop_epoch_map`, `fanout_cursor`, `backpressure_ring`, hierarchical quadtree dirty-tile merge, `uia_cache_s0` concurrent invalidation stress parity, and `WT-3` Blood unit tests.

## [5.21.38] - 2027-01-01

> Supersedes unpublished `v5.21.37` tag (skipped after protected tag pointed at wrong pre-merge commit).

Landmark release shipping **61 merged commits** since `v5.21.36`, including all 3 P0 `XB #7351` live-host Blood fixes (`#7399`, `#7404`, `#7400`), all 6 SmartScripts 4-Tier & Exorcism Epics (`WP`, `WW`, `WX`, `WY`, `WZ`, `XA`), plus `WH`, `WM`, `WN`, `WO`, `WQ`, `WR`, `WS`, `WV`, `XC`, `XD`, `XE`, and `XF`.

### Fixed — P0 Live-Host Blood (`XB #7351`) & CI Fast-Path
- **Direct-Blood `Stop` Hook Protojson (`#7360`, `#7399`):** Emit protojson-compatible allow response from Blood `run_stop`, eliminating `Stop` hook unmarshal errors in `language_server.log`.
- **Native Blood `autopilot hub-run` PID-File Schema (`#7361`, `#7404`):** Align the Blood hub-run daemon PID-file schema with `fractalpus autopilot status` so live `native_blood` hubs report real PID and running status.
- **Blood Fast-Path CI (`#7362`, `#7400`):** Remove redundant 5x workspace Blood test re-run and add Phase 3 parity coverage.

### Added — SmartScripts 4-Tier, Exorcism & Depot Convergence (`WP`, `WW`, `WX`, `WY`, `WZ`, `XA`)
- **3-Gear & 4-Tier SmartScripts (`#7318`/`#7355`, `#7282`/`#7331`, `#7279`/`#7329`, `#7334`/`#7387`, `#7338`/`#7376`, `#7343`/`#7389`, `#7346`/`#7403`, `#7357`/`#7402`):** Upgraded built-in packs to 3-gear envelopes with honest depot tier receipts, added `depot_harness_bridge.py` (`s2_5_harness` adapter), `depot://` mtime-cached discovery, real subscription S2 routing & non-hollow `AntigravityHeadlessProvider`, 3-gear redirect gate & sequence crystallizer, and drop-in CLI alias consolidation.
- **Exorcism, Split-Brain & Circuit Breakers (`#7283`/`#7369`, `#7321`/`#7356`, `#7342`/`#7386`, `#7344`/`#7375`, `#7345`/`#7397`, `#7354`/`#7401`, `#7359`/`#7409`):** Decoupled core `smartscript_depot` imports from pruned v0.3.x namespaces and `frontier.distill`, reconciled health/index split-brain and stopped drift churn, added persistent circuit breaker & exponential backoff in `drift_recompiler`, shipped SmartScript adoption cockpit & myth-rip, anti-flattening CI gate, and `bus launch`/`fast-spawn` `--auto-role-layer` parity.

### Added — Upgrade Convergence, Mission Control, RSI & Pure-Blood Parity
- **Upgrade Cells & Hooks Self-Heal (`#7305`/`#7418`, `#7306`/`#7421`, `#7307`/`#7422`):** Zero-touch convergence cycle & 3-gear asset verifier hook, automatic `hooks.json` drift detection & self-heal to `native_direct`, monotonic version guard, chaos crucible & depot 3-gear hooks.
- **Mission Control, Canon Law 1 & QA (`#7372`/`#7417`, `#7373`/`#7420`, `#7374`/`#7419`, `#7383`/`#7425`, `#7384`/`#7429`, `#7385`/`#7424`, `#7260`–`#7262`, `#7284`, `#7286`, `#7287`):** Live world-state/multi-HDESK/hub runtime snapshots, zero-stale-cache headers & 3-gear provenance, Canon Law 1 proof bundle schema & CLI validator, blind-witness grading hardening, planner-council seal parity, and reopen-radar feedback hardening.
- **Pure-Blood S0 Suites & Parity (`WH`, `WK`, `WM`, `WN`, `WO`, `WR`, `WS`, `WT`, `XC`, `XE`):** Broadened pure-Blood behavioral tests and Python/Blood parity gates across core S0 crates, `wire_mesh`, `bus_s0`, `memory`, `smartscript_runner`, `octopus_brain`, `oracle_rsi`, and `world_ring_shm`.

## [5.21.36] - 2027-01-01

Major release shipping **24 merged PRs** since `v5.21.35`, including all **3 P0 live blockers** (`#7227`, `#7228`, `#7229`) unlocking the `<15 MB` Pure-Blood Autopilot Hub, auto direct-Blood `hooks.json` cutover, and L0 RED self-rotation, plus 4 full Frontier epics (`WE`, `WG`, `WI`, `WJ`) and `WD`/`WF`/`WK`/`WL` verification suites.

### Fixed — P0 Pure-Blood Hub, Auto `hooks.json` Cutover & L0 Self-Rotation
- **Pure-Blood Autopilot `hub-run --help` Exit-0 (`#7227`, `#7255`):** Handle `autopilot hub-run --help` and `-h` before entering the daemon loop, eliminating `probe_timeout` and unlocking the Pure-Blood `fractalpus-nativew.exe` Hub.
- **Auto Direct-Blood `hooks.json` Cutover (`#7228`, `#7256`):** Fix version probe mismatch (`0.1.0` crate ABI vs release version) and wire automatic direct-Blood `hooks.json` cutover into `install` and `upgrade`.
- **L0 Self-Rotation at RED Staleness (`#7229`, `#7278`):** Allow `fractalpus bus launch-one --level L0`, `--goal`, `--handoff-file`, `--handoff-from-cid`, and `--no-gh-issue` in the native Blood RED staleness guard.

### Added — Frontier Epics (`WE`, `WG`, `WI`, `WJ`) & Pure-Blood S0 Parity
- **Cost, Pareto & Subscription Telemetry (`WE #7204`, `#7206`–`#7208`, `#7235`, `#7245`, `#7248`):** Separate subscription vs API spend, fail-closed unpriced rollups, swarm ROI forensics, arbitrage receipts, blood conversion audit, and Pareto radar.
- **Multi-HDESK World-State Cache & Ghost Hands (`WG #7219`, `#7221`, `#7222`, `#7226`, `#7263`, `#7267`, `#7273`):** Hardened compounding cache invalidation, freshness decay, read-share telemetry, fabric sync rollback, readiness probe, and mosaic recorder.
- **Overdrive, Astra Telemetry & Verified Incumbent Ratchet (`WI #7230`, `#7233`, `#7234`, `#7236`, `#7249`, `#7250`, `#7270`, `#7272`, `#7292`, `#7294`, `#7297`):** Codex Astra raw token telemetry, clean LGTM early-exit, verified incumbent ratchet & clock-budget engine, Dual-Blade structured verdicts, and clean-room fresh-repo Overdrive acceptance gate.
- **Provenance, SmartScripts Opt-Out & Unattended Hygiene (`WJ #7231`, `#7238`–`#7240`, `#7280`, `#7281`, `#7285`):** Replayable hash-chained audit bundle exporter/verifier, SmartScripts auto-activation opt-out & honest savings telemetry, and exact-PID workstation teardown guards.
- **Pure-Blood S0 Parity Expansion (`WD`, `WF`, `WK` — `#7186`–`#7188`, `#7209`, `#7210`, `#7214`, `#7217`, `#7218`, `#7237`, `#7242`–`#7244`, `#7269`, `#7271`):** Expanded coverage across `receipt_hmac_s0`, `receipt_digest_s0`, `hook_policy`, `bus_compact`, `scar_cluster`, `epoch_stamp`, `seat_fabric_s0`, `conflict_cone_s0`, `dirty_hash_s0`, `backoff_window`, `memory_cone`, `train_queue`, `hwnd_bounds`, `contract_verify_s0`, `cutover_oracle_s0`, `prompt_scan_s0`, and `squad_spec_s0`.

## [5.21.35] - 2026-12-31

Landmark release shipping **13 merged PRs** since `v5.21.34` (completing `F6` 4/4 + `F7` 3/3 + `#7202` 256 KB Win32 GUI trampoline cap + `WA`/`WB`/`VX` parity & Canon Law 1 gates).

### Fixed — `F7` (3/3) & `#7202` Win32 GUI Trampoline Cap
- **`#7202` Win32 GUI Trampoline Cap (`#7203`):** Raise MinGW `fractalpus-nativew.exe` size ceiling from `100 KB` to `256 KB` (shrunk from `15.97 MB` down to ~`212 KB`, `-98.7%`).
- **`F7-1` Unified Config Lookup & `repos.json` Pruning (`#7175`, `#7197`):** Unify XDG/legacy config lookup for `downstream_auto_upgrade` and add stale `repos.json` prune helper.
- **`F7-2` Bounded O(active_cards) Heartbeat Sweep (`#7176`, `#7200`):** Bound Autopilot Hub heartbeat sweep to `O(active_cards)` with a strict time budget to prevent `895s` heartbeat timeouts.
- **`F7-3` `release_train` Untracked Worktrees & Ghost Retire 404 (`#7177`, `#7201`):** Exempt untracked `worktrees/` from `release_train` dirty-tree guard and handle `404` cleanly in ghost retire.

### Added — `WA`/`WB`/`VX` Parity & Canon Law 1 Verification
- **Multimodal QA & Canon Law 1 (`#7178`, `#7179`, `#7180`, `#7195`, `#7196`, `#7199`):** Harden visual frame-diff/audio-energy gates, enforce Canon Law 1 & Bucket-A hygiene in motif mining, and harden `modality_true_ux_judge` with trace & receipt checks.
- **Pure-Blood S0 Parity Suites (`#7077`, `#7078`, `#7147`, `#7148`, `#7149`, `#7189`, `#7190`, `#7192`, `#7193`, `#7194`, `#7198`):** Add parity suites for `stigmergy_s0`, `motif_hash_s0`, `lock_path_s0`, `git_lock_probe_s0`, `proc_hygiene_s0`, `shift_card_scan`, `stack_detect`, `release_verify`, `skill_lint`/`route`, `play_lint`, and `scar_dedup`.

## [5.21.34] - 2026-12-31

Release shipping **22 merged PRs** since `v5.21.33`, including all **4/4 `F6` live cutover fixes** (`#7169`, `#7170`, `#7171`, `#7172`) and **6 full Gen-2 epics** (`VS`, `VT`, `VV`, `VW`, `VY`, `VZ`).

### Fixed — `F6` Live Cutover Fixes (4/4)
- **`F6-1` Native Bin Sync & Hub Probe Timeout (`#7143`, `#7169`):** Sync user-config native `bin/<ver>/` and active pointer during upgrade, prefer newest native binary, and raise hub probe timeout to eliminate stale `5.21.24` fallback.
- **`F6-2` Auto Direct-Blood `hooks.json` Cutover (`#7144`, `#7171`):** Automatically rewrite `hooks.json` to direct Blood hooks during `install`/`upgrade`.
- **`F6-3` `<100 KB` Win32 GUI Trampoline in `release.yml` (`#7145`, `#7172`):** Wire the thin `<100 KB` Win32 GUI trampoline (`fractalpus-nativew-windows-x86_64.exe`) directly into `.github/workflows/release.yml`.
- **`F6-4` Wheel-Packaged `worktree gc` (`#7146`, `#7170`):** Route `fractalpus worktree gc` through packaged `fractalpus.worktree_ops` so it runs cleanly from any installed wheel outside the repo.

### Added — Gen-2 Epics (`VS`, `VT`, `VV`, `VW`, `VY`, `VZ`) & Perf
- **Memory, Routing & Telemetry (`#7073`, `#7074`, `#7075`, `#7157`, `#7163`, `#7166`):** Default-ON `memory_cone_s0` cutover with honest fallback ratio audit, O(1) incremental decision ledger/credit caches, and collapsed repeated Python recomputation in bandit, calibration, and S2 floor.
- **World-Fabric & Ghost Hands Scale (`#7058`, `#7059`, `#7060`, `#7062`, `#7064`, `#7066`, `#7135`, `#7150`, `#7152`, `#7155`, `#7156`, `#7158`, `#7161`, `#7162`):** 100+ seat `seat_fabric_s0`/`seat_sched_s0` and browser-farm pool lifecycle, hardened `hdesk_lease_s0`/`focus_guard_s0`/`yield_gate_s0`, VT-1/VT-2 UIA & tile-coherence parity, cross-seat semantic tile dedup with hosted `jev-1.16.0` receipts, and perceptual-delta action-trace binding.
- **RSI S0 Bridges, Blood Gate & Creative Proof (`#7067`, `#7069`, `#7071`, `#7136`, `#7137`, `#7138`, `#7139`, `#7140`, `#7151`, `#7153`, `#7154`, `#7159`, `#7160`, `#7164`, `#7165`, `#7168`):** Native Blood S0 bridges for friction/scar/autophagy/wisdom synthesizers, VY-2 audio/WASAPI/seat-pressure crucible, VY-3 creative artifact proof verifier, collapsed bus launch/retire disk lookups, non-canonical Blood test detection, and sniper L3/new-file/`.tmp.*` cleanup fixes.

## [5.21.33] - 2026-12-31

Landmark **Operation FOOM** release shipping **39 merged PRs** since `v5.21.32` — including `F1`–`F5` (direct-Blood `hooks.json` cutover, zero-stutter Pure-Blood Autopilot Hub, Blood-fronted CLI & native MCP, `<100 KB` Win32 GUI trampoline + fail-open strip + `.old.*` auto-purge, incremental `<1s` guards & leak-proof worktree reaper), `VQ #7041`, `VM #7009`, and P0 discussion cache reconciliation (`#7111` / `#7130`).

### Added — Operation FOOM `F1`–`F5` (Blood-Native Speed, Zero Stutter & Hygiene)
- **`F1` Direct-Blood `hooks.json` Cutover (`#7080`, `#7081`, `#7083`, `#7124`, `#7126`, `#7129`):** Rewrite all 5 `hooks.json` sections to invoke the direct native Blood binary; add zero-Python `hook-bench` audit and parity tests.
- **`F2` Zero-Stutter Pure-Blood Autopilot Hub (`#7086`, `#7087`, `#7088`, `#7115`, `#7121`, `#7125`):** Cut over `autopilot start` to native Blood `hub-run` daemon with `sys_ffi` background priority, adaptive idle backoff, game-detect auto-pause, and fixed `0.25s` interval clamp.
- **`F3` Blood-Fronted CLI & Native MCP (`#7090`, `#7092`, `#7093`, `#7116`, `#7120`, `#7128`):** Route `status`, `doctor`, `bus`, `board`, and `mcp` fast paths through the native Blood front-door CLI with fallback telemetry and native MCP server cutover.
- **`F4` Thin `<100 KB` Win32 GUI Trampoline & Auto-Purge (`#7095`, `#7096`, `#7097`, `#7117`, `#7122`, `#7127`):** Replace duplicate 15.95 MB `fractalpus-nativew.exe` with a thin `<100 KB` Win32 GUI trampoline, add fail-open strip + binary size telemetry + S0 stem audit, and auto-purge stale `.old.*` native binaries during upgrade.
- **`F5` Incremental `<1s` Guards & Leak-Proof Worktree Reaper (`#7046`, `#7102`, `#7112`, `#7118`, `#7119`, `#7123`):** Add `--changed-files` / `--git-diff` incremental guard modes, safe worktree reaper, ops tmp offload / worktree scan skip helpers, and sub-second `session-start` fast-path caches.

### Fixed — P0 Discussion Cache Reconciliation & Reliability
- **Discussion Intake Reconciliation (`#7111`, `#7130`):** Reconcile cached `.ops/feedback/intake/discussion_*.json` cards against closed GitHub state so `SessionStart` clears closed founder discussions.
- **Linked-Worktree `.git` Resolution, Zero-Stall Comms & Bus Retire (`#7045`, `#7047`, `#7051`, `#7104`, `#7105`, `#7106`):** Validate linked-worktree `.git` file resolution in PR gate, harden push transport with HTTP 404 fallback, and defer non-critical post-retire telemetry under 2s.
- **Merge Train Parallelization & Memoization (`#7049`, `#7052`, `#7107`, `#7110`):** Parallelize branch SHA resolution & bisect halves with `CREATE_NO_WINDOW` and memoize speculative merge-tree, gate inputs, and terminal CI status.

### Added — Ghost Hands, SmartScripts & Pure-Blood S0 Suites (`VM`, `VQ`, `VP`, `VU`)
- **World-Ring SHM, Input Lease Arbiter & Tier B Safety (`#6987`, `#6988`, `#7030`, `#7033`, `#7068`, `#7070`, `#7072`, `#7109`, `#7113`, `#7114`):** Zero-copy multi-reader fanout, human-input yield, crash-safe per-seat Tier B consent pause/resume, live visual QA, local-only mosaic privacy, and Canon Law 1 suite.
- **SmartScripts & Pure-Blood S0 Parity (`#6939`, `#6942`, `#7010`, `#7013`, `#7014`, `#7020`, `#7025`, `#7026`, `#7027`, `#7028`, `#7029`, `#7031`, `#7042`, `#7044`, `#7048`, `#7050`, `#7054`, `#7082`, `#7085`, `#7091`, `#7099`, `#7103`, `#7108`, `#7131`):** Expand parity coverage across `epoch_stamp_s0`, `budget_ledger_s0`, `hook_policy_s0`, `inject_filter_s0`, `train_queue_s0`, `pr_queue_rank_s0`, `bus_compact_s0`, `bus_envelope_lint_s0`, `surface_id_s0`, `tile_cohere_s0`, `headroom_s0`, `backoff_window_s0`, `airlock_hash_s0`, `meld_sync_s0`, `audio_route_s0`, and `wasapi_meter_s0`.

## [5.21.32] - 2026-12-31

Patch release shipping 21 merged PRs since `v5.21.31`, including P0 Shift 35 RSI cures (`VF #6966`, 3/3), `UZ-3` clean `PreToolUse` stdout (`#7006`), `VE`/`VH`/`VI` SmartScripts & Ghost Hands contracts, Pure-Blood S0 suites (`VG`, `VD`), and `VJ-3`/`VK-2`/`VK-3` world-state scaling.

### Fixed — P0 Shift 35 RSI Cures & PreToolUse Protojson Hygiene (`VF`, `UZ-3`)
- **Discussion Cache Pruning (`#6969`, `#7038`):** Prune closed and `RESOLVED` discussions from the local untriaged discussion cache so `SessionStart` stops emitting stale `[UNTRIAGED_FOUNDER_DISCUSSIONS]`.
- **Recursive `~*` Pip Debris Warning & Purge Tests (`#6970`, `#7036`):** Warn on locked `~*` pip debris during upgrade and add recursive purge regression tests.
- **Sniper Linked-Worktree Parity (`#6968`, `#7032`):** Add sniper L2 linked-worktree parity regression tests in hooks.
- **Clean Antigravity `PreToolUse` Stdout (`#6929`, `#7006`):** Strip non-protojson fields from Antigravity `PreToolUse` stdout responses.
- **SmartScripts Loop Breakers (`#6958`, `#6995`):** Add content-hash cooldown loop breakers and tail capture.
- **Lexicographic Tie-Breaking & `--base` Alias (`#6954`, `#6985`):** Break `match_command_blood_s0` ties lexicographically and add `--base` CLI alias.

### Added — Native CLI, SmartScripts & Ghost Hands (`VE`, `VH`, `VI`, `VJ-3`, `VK-2`, `VK-3`)
- **Native CLI `board close` Parity (`#6953`, `#6993`):** Add `board close` subcommand parity in native CLI.
- **Monotonic Epoch Gating & Superlinear Compounding (`#6989`, `#7015`):** Add monotonic epoch gating and superlinear compounding E2E in `ghost_hands`.
- **Multi-App Per-Seat Safety & Mosaic Control-Room (`#6994`, `#7022`, `#7021`):** Verify multi-app per-seat Tier B pause, Canon Law 1 isolation, readiness, mosaic privacy, and control-room stream E2E.
- **SmartScripts Determinism, Hygiene & Canon Law 1 (`#6975`, `#6977`, `#6978`, `#6980`, `#6981`, `#6982`, `#6999`, `#7003`, `#7007`, `#7008`, `#7011`, `#7012`):** Harden triad cost metadata, taste compiler determinism, autoroute gating, deterministic DAG ordering, Bucket-A host-path hygiene, runtime/subplaybook isolation, compounding/fleet healer contracts, desktop-pool backpressure, and Canon Law 1 packs.

### Added — Pure-Blood S0 Parity & Tamper Coverage (`VD`, `VG`)
- **Pure-Blood S0 Expansion (`#6955`, `#6971`, `#6972`, `#6973`, `#6990`, `#6997`, `#6998`, `#7004`, `#7005`, `#7035`):** Expand parity, tamper, fail-closed, scope, and latency coverage for `lease_broker_s0`, `conflict_cone_s0`, `sniper_scope_s0`, `disjoint_glob_s0`, `diff_scope_s0`, `worktree_diff_s0`, `plan_seal_s0`, and `doctrine_gate_s0`.

## [5.21.31] - 2026-12-31

Patch release shipping 18 merged PRs since `v5.21.30`, including the P0 `DiscussionCloseReason!` GraphQL fix (`#6964`), full Epics `VA` (`#6925`, 3/3) and `VB` (`#6934`, 3/3), `UZ-1`/`UZ-2`, `VC-2` (`#6963`), and `VE` (`#6976`).

### Fixed — P0 Discussion Close-Loop Mutation
- **`DiscussionCloseReason!` Enum Fix (`#6960`, `#6964`):** Fixed `fractalpus/feedback/discussion_sync.py` to use GitHub's GraphQL enum `DiscussionCloseReason!` (was `DiscussionClosedReason!`), resolving the live `graphql_error` inside `board close-discussion`.

### Added — Pure-Blood S0 Parity & Backpressure (`VA`, `VC-2`)
- **Pure-Blood S0 Expansion (`#6909`, `#6910`, `#6930`–`#6932`, `#6940`, `#6945`, `#6949`, `#6952`, `#6963`, `#6965`):** Expanded parity, contention, fairness, and latency coverage for `seat_fabric_s0`, `memory_cone_s0`, `uia_cache_s0`, `world_state_delta_s0`, `world_delta_index_s0`, `smartscript_match_s0`, `seat_pressure_s0`, and `lease_reap_s0`.

### Added — SmartScripts, World-Fabric & Ghost Hands Canon Law 1 (`VB`, `UZ-1`/`UZ-2`, `VE`)
- **Canon Law 1, DAG Checks & Replay (`#6906`, `#6907`, `#6927`, `#6933`, `#6937`, `#6938`, `#6946`, `#6947`, `#6961`, `#6962`):** Enforced Canon Law 1 hollowing guards & Tier B pauses on motor nodes and SmartScripts, added timeout/retry backpressure, structured receipts, and cross-app handoff/replay hardening.
- **World-Fabric & Multi-Seat E2E (`#6882`, `#6905`, `#6908`, `#6923`, `#6926`, `#6936`, `#6943`, `#6944`, `#6948`, `#6956`, `#6959`, `#6976`):** Added `browser_farm` & `seat_runtime` isolation E2E suite, superlinear read-share E2E suite (`N=10/50/100`), surface ID / share-hit / tile-cohere / freshness-decay bridge hardening, `focus_guard_s0` & `yield_gate_s0` preemption parity, and batched `DecisionEffectV1` emissions in `exorcist`.

## [5.21.30] - 2026-12-31

Patch release shipping 13 merged PRs since `v5.21.29`, completing P0 Discussion Close-Loop Epics `UV` (`#6894`) and `UW` (`#6895`) alongside Pure-Blood S0 World-Fabric/Seat-Scheduler organs (`UL`, `UN`, `UR`, `UT`).

### Fixed — P0 Epic `UV` (`#6894`): Zero-Spam Discussion Intake, Dedup & `RESOLVED` Auto-Close
- **Remote Dedup & Owner GraphQL Helpers (`#6896`, `#6921`):** Killed cross-repo discussion spam with remote dedup and owner-level GraphQL helpers (`delete_discussion_comment` / dedup).
- **Full Sole-Founder Body Preservation & Intake Dispatch (`#6898`, `#6920`):** Preserved full sole-founder feedback body and wired intake dispatch.
- **Progress/Fix Comments & `RESOLVED` Auto-Close (`#6899`, `#6912`):** Added automatic progress/fix discussion comments and `fractalpus board close-discussion` `RESOLVED` auto-close.

### Added — P0 Epic `UW` (`#6895`): Downstream Feedback Fixes (`#5758`, `#5999`, `#6005`)
- **CLI `--json` Parity & `wake --all-active` (`#6900`, `#6914`):** Uniform `--json` parity on `bus`/`feedback` commands and `wake --all-active` E2E verification.
- **Telemetry Blind Spots & Windows Fallback (`#6901`, `#6917`):** Fixed `#5999` telemetry blind spots, Windows `loadavg` fallback, and PS5.1 hygiene.
- **Scar-to-PR Proposer & Live-vs-Historical Split (`#6902`, `#6916`):** Auto-prioritized scar-to-PR proposer and live-vs-historical degraded status split.

### Added — Pure-Blood S0 Organs, World-Fabric & Desktop Pool (`UL`, `UN`, `UR`, `UT`)
- **Pure-Blood S0 Organs (`#6835`, `#6836`, `#6862`, `#6869`, `#6871`, `#6891`):** Added `read_share_metrics_s0` and `seat_sched_s0` crates + stdlib bridges, and hardened `disk_reap_s0` candidate scoring parity.
- **World-Fabric, Desktop Pool & Ghost Hands (`#6826`, `#6876`–`#6878`, `#6911`, `#6913`, `#6915`, `#6922`):** Hardened native bridge contracts, epoch rejection, fallback telemetry, HDESK lease isolation, scheduler backpressure/lease reap parity, and Python/Blood flag parity tests.

## [5.21.29] - 2026-12-31

Patch release shipping 27 merged PRs since `v5.21.28` across Epics `UJ`, `UK`, `UM`, `UO`, `UP`, `UQ`, and `US` (live `SessionStart` / `PreToolUse` / `doctor` parity fixes, Blood S0 organs, World-Fabric scaling receipts, and Ghost Hands Canon Law 1 hardening).

### Fixed — Hooks, Doctor & SessionStart Parity (`UM`, `UQ`)
- **PreToolUse Error Sanitization (`#6848`, `#6888`):** Sanitized all Antigravity `PreToolUse` `main()` error responses.
- **Doctor Version/Lock/Native Parity (`#6846`, `#6847`, `#6884`, `#6886`):** Normalized versions, checked `plugin_version` drift, added `--fix` remediation, matched platform target aliases, and preferred verified native binaries.
- **SessionStart Compass & Scope Matching (`#6829`, `#6854`):** Discovered CLI commands in compass and matched `owner/repo` `scope_repo`.
- **Bus Launch `--auto-role-layer` Parity (`#6814`, `#6850`, `#6863`):** Added `--auto-role-layer` to both Python CLI parser and Blood `lifecycle_launch.blood`.

### Added — Pure-Blood S0, World-Fabric & Ghost Hands Multi-Seat (`UO`, `UP`, `US`)
- **Blood S0 Organs (`#6834`, `#6859`, `#6860`, `#6868`, `#6890`, `#6893`):** Added `freshness_decay_s0` crate + bridge, hardened `smartscript_dag_s0` with parity/latency benchmark, and fail-closed `bus_router_s0` envelope validation.
- **World-Fabric Scaling & Grounding (`#6837`, `#6870`, `#6875`, `#6881`):** SHA-256-sealed scaling tier receipts (`1->16->64+`), duplicate-frame digest dedup, freshness-bounded grounding cache, and cross-agent packed UIA/Jev Vision broadcast.
- **Ghost Hands Multi-Seat & Canon Law 1 (`#6839`, `#6844`, `#6845`, `#6855`, `#6864`, `#6865`, `#6872`, `#6883`, `#6885`, `#6887`, `#6889`, `#6892`):** Parallel multi-seat orchestration with per-seat Tier B isolation, isolated `user-data-dir`, guaranteed lease release, Canon Law 1 target gate & anti-hollowing contract tests, readiness probe / mosaic recorder tests, and audio route bounds hardening.

### Fixed — Fail-Closed Hardening & Performance (`UJ`, `UK`)
- **Exorcist Parallel AST Scanning (`#6813`, `#6857`):** Parallel batched AST scanning and stage overlap.
- **Module Hardening (`#6659`, `#6662`, `#6809`–`#6811`, `#6815`, `#6827`, `#6828`, `#6831`, `#6840`, `#6849`, `#6851`, `#6852`, `#6856`, `#6866`, `#6867`):** Fail-closed edge hardening across `doctor_repair`, `merkle-provenance`, `intel`, `stack_profiler`, `pack-hud`, `jev_tuner`, `mission_control`, and `desktop_pool`.

## [5.21.28] - 2026-12-31

Patch release shipping 7 merged PRs since `v5.21.27`, completing Pure-Blood Wave 12 (`#6202`), Epic `UH` (`#6790`), and Epic `UI` (`#6794`).

### Added — Pure-Blood Wave 12 (`#6202`)
- **`airlock_hash_s0` (`#6208`, `#6760`):** Added pure-Blood S0 crate and bridge for capsule airlock hashing.

### Fixed — Epic `UH` (`#6790`) & Epic `UI` (`#6794`): Fail-Closed Validation & Bus Retire Parity
- **Skill Prefs & Onboarding (`#6791`, `#6820`):** Fail-closed validation in `emergent_interview` and `preference_learner`.
- **Planner Council Ballots & Graph (`#6792`, `#6818`):** Fail-closed validation on empty ballots and malformed graph edges.
- **Skills Mesh & Bitemporal Pyramid (`#6793`, `#6816`):** Fail-closed edge hardening for `handoff_auditor` and `bitemporal_pyramid`.
- **Bus Retire Parity (`#6795`, `#6819`):** Added `--no-worktree-cleanup` parity tests and removed unused `noqa`.
- **Cascade & Telemetry (`#6797`, `#6817`):** Fail-closed edge hardening for `s2_floor_router` and `telemetry`.
- **BoN/MaV Race & Verifier (`#6796`, `#6821`):** Fail-closed edge hardening for `tot_evalue_coding_race` and `verifier`.

## [5.21.27] - 2026-12-31

Patch release shipping 17 merged PRs since `v5.21.26`, completing P0 Epic `UG` (`#6779`), Epics `TV`, `UD`, and `UE`, and Pure-Blood S0 `plan_seal_s0` & `meld_sync_s0`.

### Fixed — P0 Epic `UG` (`#6779`): Hook Protojson Hygiene, cp1252 UTF-8 Safety & Atomic Native Sync
- **Strict Empty Antigravity `PostToolUse` (`#6780`, `#6798`):** Emit strictly `{}` on Antigravity `PostToolUse` and buffer advisories out-of-band.
- **UTF-8 / ASCII-Safe Hook Stdout (`#6781`, `#6799`):** Enforce UTF-8/ASCII-safe hook stdout under Windows `cp1252`.
- **Atomic 3-Target Native & `SHA256SUMS.txt` Sync (`#6783`, `#6800`):** Sync native binaries and `SHA256SUMS.txt` atomically across all 3 install targets.

### Added — Pure-Blood S0 Organs (`#6206`, `#6207`)
- **`plan_seal_s0` (`#6206`, `#6754`):** Added pure-Blood S0 crate and bridge for planner-council sealing.
- **`meld_sync_s0` (`#6207`, `#6756`):** Added pure-Blood S0 crate and bridge for federation meld sync.

### Fixed — Telemetry Outcome Integrity (`TV`), Upgrade/CI/Exorcist (`UD`) & Fail-Closed Hardening (`UE`)
- **Clean-Allow `noop` Outcome Integrity (`#6704`–`#6706`, `#6773`, `#6778`, `#6787`):** Emit `outcome=noop` on clean-allow/healthy pass-throughs across `native_cutover`, `oss_shield`, `anti_sandbag_auditor`, `title_guard`, and board lifecycle checks.
- **Auto-Triage Sniper Routing & Stale `.egg-info` Eviction (`#6764`, `#6766`, `#6782`, `#6784`):** Route auto-triage snipers to Mode A L3 and auto-evict stale untracked `*.egg-info` directories on upgrade.
- **Exorcist Performance (`#6765`, `#6788`):** Single-pass AST, inverted import index, and fast git archaeology.
- **SmartScripts & Onboarding Fail-Closed Hardening (`#6746`–`#6748`, `#6767`–`#6769`, `#6770`–`#6772`, `#6785`, `#6786`, `#6789`):** Fail-closed validation across `preflight`, profile activation, `auto_consent_flow`, `capability_playbook_generator`, `nl_composer_v2`, `graduation_pipeline`, `port_graph`, compounding/federation sync, and `dag_executor`.

## [5.21.26] - 2026-12-31

Patch release shipping 9 merged P0 PRs across Epics `TZ` (`#6730`), `UB` (`#6740`), and `UA` (`#6731`).

### Fixed — Epic `TZ` (`#6730`): Exorcise Artificial Freezes, Invented Caps & File-Count Rot
- **Immediate On-Demand RSI Proof (`#6732`, `#6749`):** Defaulted RSI proof evaluation to immediate on-demand (`0.0s` window), removing the artificial 60-minute freeze.
- **Invented Caps Removed & Fast Exorcise (`#6734`, `#6752`):** Removed invented concurrency/batch/cadence defaults and switched `exorcist` harvesting to fast `git ls-files`.
- **No File-Count Sniper Blocks (`#6733`, `#6753`):** Removed `sniper_max_files` hard blocks and file-count cutoffs from topology guards.

### Fixed — Epic `UB` (`#6740`): Antigravity Protojson, Native Cutover SHA Sync & Lock-Free Endpoint Store
- **Antigravity Protojson Contract (`#6741`, `#6751`):** Enforced valid protojson stdout schema for `PostToolUse` and `Stop` hooks.
- **Atomic Native Cutover SHA-256 Sync (`#6742`, `#6758`):** Synced `SHA256SUMS.txt` atomically on native cutover with rate-limited stderr diagnostics.
- **Lock-Free `_cs_endpoint_store` (`#6743`, `#6750`):** Converted `_cs_endpoint_store` publishing to lock-free atomic writes.

### Added — Epic `UA` (`#6731`): Fractalpus-Native Skills, PS5.1 Quote-Proof CLI & `$0` Ops SmartScripts
- **All 47 `SKILL.md` Overhaul (`#6736`, `#6755`):** Updated all 47 skills to Fractalpus-native delegate-by-level + SmartScript-first contracts.
- **PowerShell 5.1 Quote-Proof JSON CLI (`#6735`, `#6757`):** Added resilient JSON arg parsing (`--set`, `--json-file`, `--json-b64`, stripped-JSON recovery).
- **`$0` Skill Ops SmartScripts & L0 Guard (`#6739`, `#6759`):** Added 4 fast `$0` skill ops SmartScripts (`setup`/`update`/`exorcise`/`feedback`) and the L0 anti-ad-hoc guard.

## [5.21.25] - 2026-12-31

Patch release shipping 34 merged commits since `v5.21.24`, delivering the P0 Downstream Lifecycle Epic `TX` (`#6712`: `#6727`, `#6726`, `#6738`), the P1 Downstream Fidelity Epic `TY` (`#6722`–`#6724`: `#6725`, `#6728`, `#6729`), P0 anti-stall & upgrade hang fixes (`#6696`, `#6699`, `#6701`), Pure-Blood S0 World-Fabric organs (`tile_coherence_s0`, `uia_cache_s0`, `share_hit_s0`), and broad fail-closed hardening.

### Fixed — P0 Downstream Lifecycle (`TX` `#6712`) & Fidelity (`TY` `#6722`–`#6724`)
- **Hard-Kill Timers & Archived Send Guard (`#6713`, `#6727`):** Blocked one-shot wait timers and `send_message` calls to archived/retired children.
- **Saturation Nudge & Active Shifts Scan (`#6714`, `#6726`):** Added ultra-aggro saturation nudge, `shifts/active` scan, and banned passive waiting phrasing in hooks/PCP.
- **Orphan Reaper Cascade, Retire & Tidy (`#6715`, `#6738`):** Hardened orphan reaper cascade, retire, and tidy flows across `bus` and `autopilot`.
- **Feedback Collector Fidelity (`#6722`, `#6725`):** Fixed 4 downstream metadata inaccuracies in `collector.py`.
- **Multi-Python Parity Check (`#6723`, `#6729`):** Added multi-Python version parity check to `doctor` and `--owned-glob` regression test.
- **DONE.json Auto-Population & E2E Test (`#6724`, `#6728`):** Hardened `DONE.json` auto-population and added installed downstream E2E coverage.

### Fixed — P0 Anti-Stall, Upgrade Hang & Autopilot Resilience
- **Upgrade Post-Commit Hang Fix (`#6679`, `#6696`):** Pruned stale worktrees from walks and added post-commit cleanup timeouts.
- **O(active) Worktree Scan & Deadline (`#6680`, `#6699`):** Short-circuited worktree scans, memoized merge-base, and enforced fail-closed deadlines.
- **CoS Liveness Check (`#6681`, `#6701`):** Verified CoS liveness before `yielded_to_cos` and aligned PCP safety-net cadence.

### Added — Pure-Blood S0 World-Fabric Organs
- **`tile_coherence_s0` (`#6223`, `#6257`), `uia_cache_s0` (`#6224`, `#6249`), and `share_hit_s0`:** Added pure-Blood S0 crates, Python bridges, and tests.

## [5.21.24] - 2026-12-31

Patch release shipping 81 merged commits since `v5.21.23`, delivering the P0 `#5570` C5 ledger/telemetry fixes (`#6641`, `#6652`), Pure-Blood S0 Waves 9 & 13 (`headroom_s0`, `surface_id_s0`, `motif_hash_s0`, `focus_guard_s0`, `hwnd_bounds_s0`, `wasapi_meter_s0`), and broad fail-closed hardening across Autopilot, Bus, Comms, Ghost Hands, RSI, and SmartScripts.

### Fixed — P0 `#5570` C5 Ledger & Telemetry Invariants (`#6619`, `#6620`)
- **`ledger_bridge.py` (`#6619`, `#6641`):** Enforced symmetric `fractalpus.comms.envelope` redact coalescing, composite `(cap_id, ex_id)` / `(cap_id, rc_id)` deduplication, and `.prev.jsonl` log rotation stitching so `effective <= invoked` holds across live rotated ledgers.
- **Clean No-Op Telemetry (`#6620`, `#6652`):** Updated `auto_push.py` and `resilience.py` to emit `outcome="noop"` for clean no-op checks instead of inflating failure/effective metrics.

### Added — Pure-Blood S0 Organs (`#6210`, `#6211`, Wave 9 & Wave 13)
- **Wave 9 & Wave 13 Pure-Blood S0 Crates & Bridges:** Shipped `wasapi_meter_s0` (`#6210`, `#6246`), `hwnd_bounds_s0` (`#6211`, `#6240`), `focus_guard_s0`, `headroom_s0`, `surface_id_s0`, and `motif_hash_s0` into the unified native Blood binary.

### Fixed — Fail-Closed Hardening Across Autopilot, Bus, Comms, Ghost Hands & SmartScripts
- **Autopilot (`#6604`, `#6653`, `#6605`, `#6644`):** Hardened `adaptive_scheduler`, `ci_triage_v2`, disk/worktree, and fast-boot watchdogs.
- **Ghost Hands (`#6600`, `#6639`, `#6593`, `#6616`, `#6592`, `#6615`):** Hardened `mosaic_recorder`, `readiness_probe`, `orchestrator`, `safety_walls`, `perception`, and `world_state`.
- **SmartScripts, Bus & Comms (`#6601`, `#6640`, `#6603`, `#6638`, `#6602`, `#6633`, `#6594`, `#6617`, `#6596`, `#6614`, `#6595`, `#6613`):** Hardened `breakers`, `canary`, `handoff_verifier`, `fleet_resurrection`, `auto_composer`, `capability_index`, `coalescer`, `envelope`, agentic engine path safety, `router`, and `auto_push`.

## [5.21.23] - 2026-12-31

Patch release shipping 50 merged commits since `v5.21.22` (`c27f8c67..df042ad9`), bringing five Pure-Blood S0 organs live alongside broad fail-closed hardening across RSI, Bus, SmartScripts, Release-Train, Merge-Train, Autopilot, and wheel-smoke CI (`#6449`).

### Added — Pure-Blood S0 Organs (`#6133`, `#6136`, `#6116`, `#6114`, `#6212`)
- **Pure-Blood S0 `epoch_stamp_s0` (`#6133`, `#6186`):** Added validator crate and Python bridge.
- **Pure-Blood S0 `scar_cluster_s0` (`#6136`, `#6177`):** Added scar clustering crate and bridge.
- **Pure-Blood S0 `wal_dedup_s0` (`#6116`, `#6164`):** Added WAL deduplication crate, bridge, and tests.
- **Pure-Blood S0 `lock_path_s0` (`#6114`, `#6166`):** Added lock path validator crate, bridge, and tests.
- **Pure-Blood S0 `focus_guard_s0` (`#6212`, `#6247`):** Added zero-focus-steal & lease conflict checker.

### Fixed — Wheel-Smoke CI, RSI, Bus, SmartScripts, Release-Train, Merge-Train & Autopilot
- **Wheel-Smoke Import Guard (`#6444`, `#6449`):** Guarded `scripts.config_loader` import in `fractalpus/smartscripts/taste_sauce_compiler.py` with `try/except ModuleNotFoundError` falling back to `fractalpus.config_loader` so isolated wheel smoke imports cleanly.
- **Blood CI Diagnostics (`#6343`, `#6354`):** Preserved Blood lint/test diagnostics on non-zero exit under `set -e`.
- **RSI Fail-Closed Hardening (`#6427`, `#6416`, `#6403`, `#6412`, `#6408`, `#6394`, `#6390`, `#6364`, `#6360`, `#6345`, `#6340`, `#6327`, `#6335`):** Hardened anomaly synthesis, experiment runner, lineage/proof-receipt NaN/forgery checks, causal lineage integrity & deterministic Pareto frontier, compounding scorecard, harvest validation, reflective mutator, friction gate synthesizer, atomic loop-state CAS, and scar compiler.
- **Bus Fail-Closed Hardening (`#6415`, `#6411`, `#6402`, `#6398`, `#6393`, `#6407`, `#6389`, `#6378`, `#6373`):** Hardened handoff verifier, `rotate_shift`, `_ledger_lock` stale-lock reclaim & token-verified release, pressure broker, wake/tidy idempotency, fleet resurrection double-spawn prevention, AST-disjoint shatter, fast-spawn/reap-orphans exact-PID safety, directory alias atomicity, and SessionPool claim hygiene.
- **SmartScripts Hardening (`#6414`, `#6406`, `#6410`, `#6392`, `#6401`, `#6388`, `#6377`, `#6372`, `#6365`, `#6361`, `#6346`, `#6342`, `#6337`, `#6329`):** Hardened `federation_sync`, `store_gc`, auto-composer, cerebellum compiler, `adhoc_interceptor`, canary & deopt auto-healer, runtime/fleet_ops, hybrid workflow validation, capability index, substrate manifest, composer DAG, constitution kernel, and `index.lock` guard.
- **Release-Train, Merge-Train & Autopilot Hardening (`#6379`, `#6366`, `#6362`, `#6374`, `#6347`, `#6341`, `#6336`, `#6328`):** Hardened sim manifest & git history determinism, CI gate & policy validation, changelog/Bucket-A validation, convergence proof & cross-OS cleanroom validation, AST drift/crosscheck determinism, subset-eval gates, immortality state recovery, Win32 Tier-3 no-window flag, exact-PID validation, and boot watchdog.

## [5.21.22] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 `#6304` C4 fixes (`#6312`, `#6315`, `#6319`), P0 `#6295` sniper cold-start card & discussion-sync fixes (`#6298`, `#6317`), P0 `#6266` deterministic Blood registry auto-reconciler (`#6287`), P0 `#6283` root-checkout branch isolation guard (`#6301`), Pure-Blood S0 crates (`#6163`, `#6191`, `#6217`, `#6234`), fail-closed release-train/merge-train hardening (`#6289`, `#6299`, `#6314`, `#6318`, `#6324`), autopilot/scheduler/hub-routing hardening (`#6272`, `#6300`, `#6302`, `#6303`), SmartScripts healer/canary/compiler/ROI/GC hardening (`#6259`, `#6265`, `#6288`, `#6297`, `#6316`), security firewall/consent/federation hardening (`#6277`, `#6281`), bus lease/handoff/pressure-broker hardening (`#6270`, `#6271`, `#6282`), RSI numeric/scar/causal-memory hardening (`#6278`, `#6279`), and Ghost Hands read-only readiness/frame validation (`#6280`) (33 merged commits since `v5.21.21`, `2b2ac2a8..7a9f0e13`).

### Added — Pure-Blood S0 Organs, Blood Reconciler, Root-Checkout Guard, SmartScripts & Ghost Hands (`#6175`, `#6115`, `#6267`, `#6284`, `#6286`, `#6269`, `#6264`, `#6263`, `#6159`, `#6172`)
- **Pure-Blood S0 `hdesk_lease_s0` (`#6175`, `#6234`):** Added virtual desktop lease validator crate.
- **Pure-Blood S0 `seat_pressure_s0` (`#6115`, `#6163`):** Added standalone `seat_pressure_s0` Blood S0 crate and bridge.
- **Pure-Blood S0 `play_lint_s0` (`#6159`, `#6191`):** Added pure-Blood S0 playbook linter and bridge.
- **Pure-Blood S0 `dirty_hash_s0` (`#6172`, `#6217`):** Added pure-Blood S0 `dirty_hash_s0` crate and Python bridge.
- **Deterministic Blood Registry Auto-Reconciler (`#6267`, `#6287`):** Added deterministic Blood registry auto-reconciler in merge-train (P0 `#6266`).
- **Root-Checkout Branch Isolation Guard (`#6284`, `#6301`):** Added RC-1 root-checkout branch isolation guard in `bus` (P0 `#6283`).
- **SmartScripts Canary Pass-Gate & Compiler Determinism (`#6286`, `#6297`, `#6269`, `#6288`):** Added fail-closed canary pass-gate, graduation promotion checks, and hardened compiler/miner determinism.
- **Bus Resource Lease Audit & Worktree Pool Telemetry (`#6264`, `#6282`):** Added fail-closed resource lease audit and worktree pool hygiene telemetry.
- **Ghost Hands Read-Only Readiness & Frame Validation (`#6263`, `#6280`):** Added read-only readiness and frame validation.

### Fixed — C4 Suite, Release Train, Merge Train, Autopilot, Bus, Security, RSI & SmartScripts (`#6311`, `#6306`, `#6296`, `#6292`, `#6293`, `#6307`, `#6291`, `#6305`, `#6275`, `#6285`, `#6274`, `#6276`, `#6294`, `#6268`, `#6244`, `#6261`, `#6262`, `#6256`, `#6255`, `#6254`, `#6243`, `#6242`, `#6238`, `#6237`)
- **Release-Train Clean-Room & Precut Hard Gates (`#6311`, `#6324`):** Hardened clean-room and precut hard gates to fail closed.
- **Parallel Warm Python Parity Batch Checks (`#6306`, `#6319`):** Parallelized warm Python parity batch checks in canaries (P0 `#6304`).
- **Bus Cold-Start Shift Card Fields (`#6296`, `#6317`):** Accepted `sniper`, `owned_globs`, and extra fields in `_write_cold_start_shift_card` (P0 `#6295`).
- **Discussion-Sync Repo Auto-Resolution (`#6294`, `#6298`):** Auto-resolved `repo_slug` when `--repo` is omitted (P0 `#6295`).
- **Planner Council Timeout Forwarding (`#6307`, `#6315`):** Passed `timeout_seconds` to `OpenRouterClient` (P0 `#6304`).
- **RSI C4 Generation ID Checks (`#6305`, `#6312`):** Used `_non_empty_id` for C4 generation checks (P0 `#6304`).
- **Release-Train & Merge-Train Hardening (`#6292`, `#6318`, `#6291`, `#6314`, `#6276`, `#6299`, `#6268`, `#6289`):** Hardened behavioral delta gate, packaging parity auditor, semantic AST automerger, speculative merge-tree, canary scorer numeric integrity, deterministic bisector, monotonic ratchet gate, and rollback planner.
- **Autopilot Hardening (`#6275`, `#6303`, `#6285`, `#6302`, `#6274`, `#6300`, `#6244`, `#6272`):** Hardened PR lease validation, clock-skew-safe stuck detector, CI triage v2, merge train v2, multi-repo hub routing, playbook isolation, scheduler, and tick-latency guard.
- **SmartScripts Healer, ROI & GC Hardening (`#6293`, `#6316`, `#6238`, `#6265`, `#6237`, `#6259`):** Hardened fail-closed healer, deopt auto-healer, compounding ROI/ledger numeric integrity, and drift_recompiler/store_gc path traversal & symlink guards.
- **Security, Bus & RSI Hardening (`#6261`, `#6262`, `#6281`, `#6254`, `#6277`, `#6243`, `#6270`, `#6242`, `#6271`, `#6256`, `#6279`, `#6255`, `#6278`):** Hardened SmartScript consent lock, federation sync, prompt injection firewall, PR origin gate, machine pressure broker, lease expiry, handoff verifier, `rotate_shift`, `pareto_evolver`, `wave_scorecard`, `scar_compiler`, and `causal_memory`.

## [5.21.21] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 Epic `#6182` Autonomic GitHub Discussion Close-Loop Engine 3/3 (`#6214`, `#6239`, `#6248`), P0 `#6195` `install --mode copy --force` `~*` orphan elimination (`#6215`), P0 `#6201` `plan-council seal` bounded lock/subprocess/LLM timeout fix (`#6233`), Pure-Blood S0 organs (`#6117`, `#6119`, `#6121`, `#6199`, `#6200`), world-fabric bounds & coherence (`#6250`), CI bottleneck sensor & deterministic incremental CI graph (`#6226`), capsules airlock/attestation fail-closed guards (`#6232`), federation-meld consent-lock tests (`#6231`), Ghost Hands action descriptor walls & seat lease cleanup (`#6219`), world-state/probe guards (`#6218`), autopilot reviver/scheduler/latency hardening (`#6216`, `#6181`, `#6170`), recovery/disk reparse & stat checks (`#6213`), fleet/RSI/consolidation hardening (`#6194`, `#6193`, `#6190`, `#6180`, `#6171`), sniper cold-start metadata persistence (`#6174`), and desktop-pool/hardware behavioral tests (`#6167`) (27 merged commits since `v5.21.20`, `400b99ac..d4811229`).

### Added — Discussion Close-Loop, Pure-Blood S0 Organs, World Fabric, RSI & Consolidation (`#6183`, `#6184`, `#6185`, `#6156`, `#6158`, `#5966`, `#5967`, `#5968`, `#6228`, `#6160`, `#6161`, `#6143`, `#6144`, `#6145`, `#6128`, `#6204`)
- **Autonomic GitHub Discussion Close-Loop Engine (`#6183`, `#6184`, `#6185`, `#6214`, `#6239`, `#6248`):** Added autonomic discussion sync and Bucket-A receipt commenter, wired close-loop into CLI, lifecycle, and autopilot tick, and added behavioral security/wiring tests (P0 Epic `#6182` 3/3).
- **Pure-Blood S0 `tile_cohere_s0` Organ (`#6156`, `#6200`):** Added Pure-Blood S0 `tile_cohere_s0` world-fabric organ.
- **Pure-Blood S0 `yield_gate_s0` Gate (`#6158`, `#6199`):** Added Pure-Blood S0 Canon Law 1 human-yield safety gate.
- **Pure-Blood S0 `pr_queue_rank_s0` & Bridge (`#5968`, `#6121`):** Added Pure-Blood S0 `pr_queue_rank_s0` merge-train organ and stdlib bridge.
- **Pure-Blood S0 `diff_scope_s0` (`#5966`, `#6117`):** Added PB6-1 Pure-Blood S0 `diff_scope_s0`.
- **Pure-Blood S0 `receipt_hmac_s0` & Bridge (`#5967`, `#6119`):** Added Pure-Blood S0 `receipt_hmac_s0` and bridge.
- **World Fabric Bounds, Epoch Regression & Decay Coherence (`#6228`, `#6250`):** Added fail-closed bounds, epoch regression, and decay coherence checks.
- **RSI `pareto_evolver` & Lineage Provenance Hardening (`#6160`, `#6161`, `#6190`, `#6193`):** Added fail-closed finite float/budget validation for `pareto_evolver` and hardened lineage provenance and ephemeral promoter rollback.
- **Consolidation Belief-DAG & Finite Guards (`#6143`, `#6144`, `#6171`, `#6180`):** Hardened belief-DAG tx and safe retraction (BT-1) and added fail-closed finite guards with Shapley/supersession tests.
- **Autopilot Multi-Repo Playbooks & Adaptive Scheduler (`#6145`, `#6181`):** Hardened multi-repo playbooks and adaptive scheduler.
- **Federation-Meld & Desktop Pool / Hardware Tests (`#6204`, `#6128`, `#6231`, `#6167`):** Added behavioral/consent-lock tests for federation-meld and behavioral tests for fabric sync bridge and headroom broker.

### Fixed — Install, Planner Council, CI, Capsules, Ghost Hands, Autopilot, Recovery, Fleet & Bus (`#6196`, `#6203`, `#6179`, `#6205`, `#6197`, `#6198`, `#6178`, `#6176`, `#6162`, `#6126`, `#6130`)
- **`install` Stale `~*` Temp Dir Sweep (`#6196`, `#6215`):** Swept stale `~*` temp dirs in all 3 WinError 32 fallbacks (P0 `#6195`).
- **`planner-council` Bounded Timeouts & Fail-Closed Seal (`#6203`, `#6233`):** Bounded lock/subprocess/LLM timeouts and failed closed on timeout (P0 `#6201`).
- **CI Bottleneck Sensor & Deterministic Incremental CI Graph (`#6179`, `#6226`):** Added fail-closed bottleneck sensor and deterministic incremental CI graph.
- **Capsules Airlock & Attestation Digest Guards (`#6205`, `#6232`):** Failed closed on missing or malformed airlock and attestation digests.
- **Ghost Hands Action Descriptor Walls & Seat Lease Cleanup (`#6197`, `#6219`):** Added fail-closed action descriptor walls and seat lease cleanup.
- **World-State & Probe Validation (`#6198`, `#6218`):** Added fail-closed epoch validation and non-finite probe guards.
- **Autopilot Reviver Spool & Tick-Latency Guards (`#6178`, `#6130`, `#6216`, `#6170`):** Added fail-closed reviver inbox spool parsing, watchdog timeout resilience, tick-latency guard, and stuck-swarm detector precision.
- **Recovery & Disk Reparse/Stat Checks (`#6176`, `#6213`):** Added fail-closed reparse/stat checks and disk probe error handling.
- **Fleet State Loading & Convergence Parity (`#6162`, `#6194`):** Added fail-closed state loading and convergence parity checks.
- **Bus Sniper Metadata Persistence (`#6126`, `#6174`):** Persisted sniper metadata in `cold_start_card` for L2 edit exemption.

## [5.21.20] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 ASI-1..3 (`#6093`, `#6095`, `#6097`), P0 canary CPU-load-aware timeout & `timeout_seconds` alias (`#6138`), Mission Control heartbeat lag & tilde-path stripping (`#6102`), duplicate trajectory WAL fix (`#6148`), onboarding consent/preflight fail-closed hardening (`#6147`, `#6146`), intent-archaeology & prompt vault hardening (`#6135`, `#6134`), VOI planner & arena-v2 hardening (`#6132`, `#6124`), graveyard & calibration hardening (`#6129`, `#6127`), Ghost Hands Windows readiness probe & desktop pool telemetry lock (`#6092`, `#6100`), Merkle replay protection (`#6101`), federation consent guards (`#6099`), and scale-ops hygiene & tests (`#6098`, `#6096`) (20 merged commits since `v5.21.19`, `848b91c5..945ead10`).

### Added — ASI-1..3, Mission Control, Ghost Hands, Intent Archaeology, Prompts, VOI, Graveyard & Merkle (`#6075`, `#6076`, `#6066`, `#6056`, `#6089`, `#6090`, `#6087`, `#6091`, `#6067`)
- **Live Activation Receipt Metadata & MCP Refresh Generation (`#6075`, `#6093`):** Added live activation receipt metadata, MCP `refresh_generation`, and tilde ignore (ASI-1).
- **RSI `record-chain` CLI & Causal Chains Status (`#6076`, `#6095`):** Wired `record-chain` CLI and `causal_chains` status count (ASI-2).
- **Mission Control Heartbeat Lag & Repo Guard (`#6066`, `#6102`):** Surfaced heartbeat lag, guarded unreachable repos, and stripped tilde paths (MC-1).
- **Ghost Hands Pure-Stdlib Windows Readiness Probe (`#6056`, `#6092`):** Added pure-stdlib Windows readiness probe.
- **Intent Archaeology Airgap & `plan_compiler` Hardening (`#6089`, `#6135`):** Hardened airgap and `plan_compiler` fail-closed checks.
- **Prompt Vault Integrity & Auto-Invoke Slug Resolution (`#6090`, `#6134`):** Hardened vault integrity and auto-invoke slug resolution (IA-2).
- **VOI Planner Allocator Fail-Closed Validation (`#6087`, `#6132`):** Added fail-closed validation in allocator and multi-horizon VOI tests (AV-3).
- **Graveyard `scar_store` & Antibody Compiler Hardening (`#6091`, `#6129`):** Hardened `scar_store` and antibody compiler.
- **Merkle Fail-Closed Replay Protection (`#6067`, `#6101`):** Added fail-closed replay protection and Bucket-A path hygiene.

### Fixed — Hooks, Onboarding, Crucibles, RSI, Arena-V2, Calibration, Desktop Pool, Federation & Scale-Ops (`#6105`, `#6109`, `#6108`, `#6111`, `#6077`, `#6086`, `#6085`, `#6064`, `#6068`, `#6065`, `#6061`, `#6063`)
- **Duplicate `trajectory_wal.jsonl` Writes (`#6105`, `#6148`):** Eliminated duplicate dual-schema `trajectory_wal.jsonl` writes in hooks.
- **Onboarding Consent State & Stack Adapter Hardening (`#6109`, `#6147`):** Hardened fail-closed consent state and stack adapter checks.
- **Onboarding Greenfield Preflight & Profile Activation (`#6108`, `#6146`):** Hardened greenfield preflight and profile activation fail-closed checks.
- **CPU-Load-Aware Canary Timeout & `timeout_seconds` Alias (`#6111`, `#6138`):** Added CPU-load-aware canary timeout and `timeout_seconds` alias in crucibles.
- **RSI Real Measured Deltas in `ledger_bridge` & Proof Crucible (`#6077`, `#6097`):** Emitted real measured latency, cost, and effectiveness deltas (ASI-3).
- **Arena-V2 E-Value Gate & Signed Leaderboard Integrity (`#6086`, `#6124`):** Hardened e-value gate and signed leaderboard integrity (AV-1).
- **Calibration Conformal PID v2 & e-BH FDR Tests (`#6085`, `#6127`):** Added behavioral hardening tests for Conformal PID v2 and e-BH FDR.
- **Desktop Pool Telemetry Counter Lock (`#6064`, `#6100`):** Snapshotted telemetry counters under lock and added behavioral tests.
- **Federation V2 Outbound Consent Lock Guards (`#6068`, `#6099`):** Hardened outbound consent lock bypass guards and added sanitizer tests.
- **Scale-Ops Silent Subprocess Kwargs (`#6065`, `#6061`, `#6098`):** Used silent subprocess kwargs in `lockfile_autorebase` and `btw_inbox` tests.
- **Scale-Ops `git_lock_healer` & `provider_backoff` Tests (`#6063`, `#6096`):** Added behavioral tests for `git_lock_healer` and `provider_backoff`.

## [5.21.19] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering Stop pheromone spam filtering (`#6084`), compact `status --fleet` cockpit & HUD organ audit fix (`#6082`), adaptive width-1 right-sizing (`#6081`), Blood-conversion audit & compounding scorecard determinism (`#6078`), `s2-floor` router banned-model fail-closed & monotonic telemetry (`#6074`), ROI forensics NaN/Inf/negative spend rejection (`#6072`), fail-closed exorcist classifier & safe compost manifest (`#6071`), contract schema pin validation (`#6070`), and grader quarantine & blind-witness independence (`#6069`) (9 merged commits since `v5.21.18`, `7f01a306..06d37caf`).

### Added — Fleet Status, Adaptive Topology, Cascade Router, Exorcist & Eval (`#6055`, `#6060`, `#6009`, `#6016`, `#6014`)
- **Compact `status --fleet` Cockpit & HUD Organ Audit Fix (`#6055`, `#6082`):** Added compact `status --fleet` cockpit and fixed vacuous HUD organ audit.
- **Adaptive Width-1 Right-Sizing (`#6060`, `#6081`):** Collapsed hollow 1:1 `L2 -> L3` wrappers with adaptive width-1 right-sizing.
- **`s2-floor` Router Hardening (`#6009`, `#6074`):** Hardened banned-model fail-closed enforcement and monotonic telemetry in `s2-floor` router.
- **Exorcist Classifier & Safe Compost Manifest (`#6016`, `#6071`):** Added fail-closed exorcist classifier and safe compost manifest (FC-3).
- **Grader Quarantine & Blind-Witness Independence (`#6014`, `#6069`):** Hardened grader quarantine and blind-witness independence in eval.

### Fixed — Stop Hooks, Blood-Conversion Telemetry, Cost ROI & Contract Schemas (`#6057`, `#6010`, `#6008`, `#6013`)
- **Stop Pheromone Spam Filtering & Fresh `valid_from_utc` (`#6057`, `#6084`):** Filtered zero-delta Stop pheromone spam and used fresh `valid_from_utc`.
- **Blood-Conversion Audit & Compounding Scorecard Determinism (`#6010`, `#6078`):** Hardened Blood-conversion audit and compounding scorecard determinism (EC-3).
- **ROI Forensics Fail-Closed Spend Rejection (`#6008`, `#6072`):** Rejected NaN, Inf, and negative spend values in ROI forensics.
- **Contract Schema Pin Validation (`#6013`, `#6070`):** Hardened schema pin validation and added behavioral tests.

## [5.21.18] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the Founder P0 batch: MCP slash-menu prompt suppression (`#6045`), wheel organ import parity registry & CI smoke test (`#6050`), Windows `~*` upgrade debris hygiene & atomic lockfile (`#6049`), live push `ops_dir` forwarding & live-ancestor routing (`#6042`), unified idempotent `lock_path_for()` & Windows `os.replace()` retry (`#6041`), async budget lease binding to `conversation_id` (`#6047`), bus C1 sidebar & lifecycle hardening (`#6048`), Windows NTFS ReparsePoint-safe worktree unlink (`#6044`), feedback collector/redactor alignment (`#6043`), crystallizer differential oracle & strangler deleter hardening (`#6039`), and `reopen_radar` fail-closed trigger precision & Bucket-A path hygiene (`#6037`) (11 merged commits since `v5.21.17`, `6acd9136..d66ada48`).

### Added — Wheel Parity, MCP, Locks, Bus & Worktrees (`#6024`, `#6023`, `#6027`, `#6030`, `#6031`)
- **Wheel Organ Import Parity Registry & CI Smoke Test (`#6024`, `#6050`):** Added organ import parity registry, real `last_seen` timestamps, and CI smoke test.
- **MCP Slash-Menu Prompt Suppression (`#6023`, `#6045`):** Stopped advertising slash-menu prompts by default in MCP.
- **Unified `lock_path_for()` & Windows `os.replace()` Retry (`#6027`, `#6041`):** Unified idempotent `lock_path_for()` and added Windows `os.replace()` retry.
- **Bus C1 Sidebar & Lifecycle (`#6030`, `#6048`):** Added rebind ENOENT/staleness handling, `retire --json`, tidy isolation, and wake support.
- **Windows NTFS ReparsePoint-Safe Worktree Unlink (`#6031`, `#6044`):** Added NTFS ReparsePoint-safe unlink and shift-card binding.

### Fixed — Upgrade, Comms, Budget, Feedback, Crystallizer & Reopen Radar (`#6025`, `#6026`, `#6028`, `#6033`, `#5987`, `#5988`)
- **Upgrade `~*` Debris Hygiene & Native PATH Shadow Check (`#6025`, `#6049`):** Prevented Windows `~*` debris, enforced `<240s` sync timeout, added atomic lockfile, and native PATH shadow check.
- **Live Push Comms Forwarding & Routing (`#6026`, `#6042`):** Fixed live push `ops_dir` forwarding, delivery receipts, and live-ancestor routing.
- **Budget Async Lease Binding (`#6028`, `#6047`):** Bound async leases to `conversation_id` and shared the canonical DB.
- **Feedback Collector & Redactor Alignment (`#6033`, `#6043`):** Fixed collector metadata, redactor slug filter, and `emergent_interview` alignment.
- **Crystallizer Differential Oracle & Strangler Deleter (`#5987`, `#6039`):** Hardened differential oracle and strangler deleter.
- **Reopen Radar Trigger Precision & Hygiene (`#5988`, `#6037`):** Hardened fail-closed trigger precision, expiry filtering, and Bucket-A path hygiene.

## [5.21.17] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering octopus-mesh fail-closed routing validation & wire-mesh peer hardening (`#6029`), docs-sync S0 offline facts & zero-drift pipeline hardening (`#6003`), SmartScripts fail-closed drift recompiler & constitution kernel hardening (`#6018`), epistemic calibration CRC & Brier bounds hardening (`#6017`), consolidation contradiction_detector tie-breaking & fail-closed guards (`#6015`), Pure-Blood S0 `bus_envelope_lint_s0` validator (`#5939`), fleet handoff schema fail-closed field checks (`#6012`), and world_fabric dirty_tile_index & freshness_decay fail-closed validation (`#6011`) (8 merged commits since `v5.21.16`, `5d79a4a6..62f9b40f`).

### Added — Pure-Blood S0 & Docs Sync (`#5909`, `#5977`)
- **Pure-Blood S0 `bus_envelope_lint_s0` (`#5909`, `#5939`):** Added PB5-1 `bus_envelope_lint_s0` pure-Blood S0 validator.
- **Docs-Sync S0 Offline Facts & Zero-Drift Pipeline (`#5977`, `#6003`):** Hardened S0 offline facts and zero-drift living-docs pipeline.

### Fixed — Routing, SmartScripts, Epistemic, Consolidation, Fleet & World Fabric (`#5993`, `#5997`, `#5996`, `#5995`, `#5994`, `#5992`)
- **Octopus-Mesh Routing Validation & Wire-Mesh Peer Hardening (`#5993`, `#6029`):** Added fail-closed routing validation and wire-mesh peer hardening.
- **SmartScripts Drift Recompiler & Constitution Kernel (`#5997`, `#6018`):** Hardened fail-closed drift recompiler and constitution kernel.
- **Epistemic Calibration CRC & Brier Bounds (`#5996`, `#6017`):** Hardened CRC and Brier bounds with fail-closed validation.
- **Consolidation Contradiction Detector (`#5995`, `#6015`):** Hardened `contradiction_detector` tie-breaking and fail-closed guards.
- **Fleet Handoff Schema Validation (`#5994`, `#6012`):** Added fail-closed blank/invalid field check in handoff schema and tests.
- **World Fabric Index & Decay Validation (`#5992`, `#6011`):** Added fail-closed validation for `dirty_tile_index` and `freshness_decay`.

## [5.21.16] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering local+depot recombiner, anti-slop quality gate & consent-gated PR packager (`#5963`), periodic read-only inbound depot auto-refresh (`#5972`), specialization firewall/negative-ledger/BAI/overlay/receipt hardening (`#5982`, `#5983`, `#5984`), release-train bisector bounds check (`#5998`), supervisor liveness/stall watchdog clock-skew hardening (`#5991`), sovereign harness telemetry & mission handoff hardening (`#5981`), quality noul verdict hardening (`#5980`), speculative tournament judge determinism & lesson harvester containment (`#5978`), and metacognition gravity well/impulse sensor fail-closed validation (`#5979`) (11 merged commits since `v5.21.15`, `e21d01ce..da5d4733`).

### Added — Depot Recombiner & Auto-Refresh (`#5951`, `#5950`)
- **Local+Depot Recombiner & Consent-Gated PR Packager (`#5951`, `#5963`):** Added local+depot recombiner, anti-slop quality gate, and consent-gated PR packager.
- **Periodic Read-Only Inbound Depot Auto-Refresh (`#5950`, `#5972`):** Added periodic read-only inbound auto-refresh for SmartScript Depot.

### Fixed — Specialization, Release Train, Supervisor & Sovereign (`#5936`, `#5935`, `#5934`, `#5969`, `#5971`, `#5965`, `#5930`)
- **Specialization Firewall & Negative Ledger Containment (`#5936`, `#5984`):** Hardened firewall and negative ledger containment.
- **Specialization BAI Reward & Hyperparam Validation (`#5934`, `#5983`):** Added fail-closed BAI reward and hyperparameter validation.
- **Specialization Overlay/Receipt & Bucket-A Hygiene (`#5935`, `#5982`):** Added fail-closed overlay/receipt validation and Bucket-A path hygiene.
- **Release-Train Bisector Bounds Check (`#5969`, `#5998`):** Added fail-closed bounds check in bisector and behavioral tests.
- **Supervisor Liveness & Stall Watchdog (`#5971`, `#5965`, `#5991`):** Hardened liveness and stall watchdog against clock skew and non-finite timestamps.
- **Sovereign Harness Telemetry & Mission Handoffs (`#5930`, `#5981`):** Hardened harness telemetry and fail-closed mission handoffs.

### Fixed — Quality, Speculative & Metacognition (`#5929`, `#5921`, `#5928`)
- **Quality Noul Verdict Hardening (`#5929`, `#5980`):** Hardened fail-closed noul verdict evaluation and behavioral gate tests.
- **Speculative Tournament Judge & Lesson Harvester (`#5921`, `#5978`):** Hardened tournament judge determinism and lesson harvester containment.
- **Metacognition Gravity Well & Impulse Sensor (`#5928`, `#5979`):** Added fail-closed validation for gravity well and impulse sensor.

## [5.21.15] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 Founder Security Law outbound federation & SmartScript share consent gates (`#5957`, `#5959`, `#5960`), consent-gated `depot-contribute` skill (`#5961`), bus IDLE child sweep on parent retire (`#5962`), Pure-Blood S0 `receipt_digest_s0` & `git_lock_probe_s0` crates (`#5916`, `#5915`), PB5-4 root-checkout protection guard hook (`#5943`), SmartScripts shadow-vs-baseline canary & deopt quarantine (`#5954`), squads speciation/chemistry fail-closed validation (`#5953`), and speculative uncertainty gate & zero-leak worktree cleanup (`#5956`) (11 merged commits since `v5.21.14`, `c2c788e2..9e1b87b9`).

### Fixed — P0 Security & Consent Gates (`#5945`, `#5947`, `#5944`)
- **Outbound SmartScript Federation Lock (`#5945`, `#5957`):** P0 locked outbound SmartScript federation, compounding, and crystallizer paths.
- **MCP `federation_publish` & CLI Depot Consent Gate (`#5947`, `#5959`):** Hard-blocked MCP `federation_publish` and CLI depot/federation-hub actions without verbatim consent.
- **Canonical Verbatim Repo-Name Share Consent Gate (`#5944`, `#5960`):** Enforced canonical verbatim repo-name consent gate for SmartScript sharing.

### Added — Pure-Blood S0, Skills, Hooks, SmartScripts, Squads & Speculative (`#5886`, `#5885`, `#5952`, `#5943`, `#5902`, `#5919`, `#5920`)
- **Pure-Blood S0 `receipt_digest_s0` & Bridge (`#5886`, `#5916`):** Added Pure-Blood S0 `receipt_digest_s0` crate and stdlib bridge for Merkle receipts.
- **Pure-Blood S0 `git_lock_probe_s0` & Bridge (`#5885`, `#5915`):** Added Pure-Blood S0 `git_lock_probe_s0` crate, bridge, and tests for scale-ops.
- **Consent-Gated `depot-contribute` Skill (`#5952`, `#5961`):** Added consent-gated `depot-contribute` skill.
- **PB5-4 Root-Checkout Protection Guard (`#5943`):** Added PB5-4 root-checkout protection guard hook cell.
- **SmartScripts Canary & Deopt Quarantine (`#5902`, `#5954`):** Hardened shadow-vs-baseline canary and fail-closed deopt quarantine.
- **Squads Speciation/Chemistry Validation (`#5919`, `#5953`):** Added fail-closed validation and deterministic tie-breaking for speciation/chemistry.
- **Speculative Uncertainty Gate & Worktree Cleanup (`#5920`, `#5956`):** Added fail-closed uncertainty gate and zero-leak worktree cleanup.

### Fixed — Bus Lifecycle (`#5955`)
- **Bus IDLE Child Sweep on Retire (`#5955`, `#5962`):** Swept IDLE L3/L2 children under a retired parent while keeping L0 rotation non-recursive.

## [5.21.14] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering Pure-Blood S0 `backoff_window_s0` & `inject_filter_s0` (`#5887`, `#5786`), mobile-first emergent skills & stale-skill pruning CI gates (`#5772`, `#5773`), AgentDojo sole-founder spoofing & hidden-injection red-team probes (`#5833`), autopilot tick fault isolation & anomaly telemetry (`#5891`, `#5892`), consolidation auto-retraction receipt validation (`#5895`), immune root-cause fingerprint normalization (`#5893`), desktop-pool FIFO/aging lease fairness & dead-PID reclamation (`#5890`), world-fabric delta compression (`#5881`), epistemic zero-consensus quorum & monotone CRC (`#5859`), budgeted multi-horizon VOI (`#5860`), TierHysteresisController (`#5862`), seeded Thompson routing determinism (`#5863`), architect/planner disjointness gates (`#5839`, `#5817`), Arena v2 digest/Pareto & eval firewall hardening (`#5847`, `#5848`), Federation v2 Bucket-A redaction (`#5818`), Depot v0.5.0 pack federation hardening (`#5883`), streaming O(log N) Merkle verifier (`#5816`), podcast voice previews & RSS hygiene (`#5836`, `#5838`), humanizer anti-slop prose gate (`#5811`), recover-intent drift scoring (`#5810`), reopen-radar dedup & staleness decay (`#5809`), model-gearing `\-plan` preset (`#5815`), calibration/hardware/stigmergic/cost/hooks/MCP/anti-theater/upgrade hardening (`#5857`, `#5858`, `#5882`, `#5894`, `#5884`, `#5853`, `#5856`, `#5845`, `#5830`, `#5831`, `#5835`) (39 merged commits since `v5.21.13`, `4c669eac..095a8c02`).

### Added — Pure-Blood S0, Security, Chaos & Federation (`#5887`, `#5786`, `#5833`, `#5818`, `#5883`, `#5816`)
- **Pure-Blood S0 `backoff_window_s0` & Bridge (`#5887`, `#5913`):** Added native `backoff_window_s0` engine and Python bridge for scale-ops.
- **Native `inject_filter_s0` Scanner, Bridge & Probe (`#5786`, `#5821`):** Added native `inject_filter_s0` scanner, Python bridge, and probe.
- **AgentDojo Red-Team Probes (`#5833`, `#5869`):** Added HG-3 AgentDojo sole-founder spoofing and hidden-injection red-team probes.
- **Federation v2 Bucket-A Redaction (`#5818`, `#5870`):** Hardened Bucket-A `/root` path and inline token redaction in `federation_v2`.
- **Depot v0.5.0 Pack Federation Hardening (`#5883`, `#5914`):** Hardened fail-closed SHA-256, signatures, and Bucket-A regex in Depot pack federation.
- **Streaming Incremental Merkle Verifier (`#5816`, `#5864`):** Added streaming O(log N) tamper-proof incremental Merkle verifier.

### Added — Skills, Podcast, Humanizer & Model Gearing (`#5772`, `#5773`, `#5836`, `#5838`, `#5811`, `#5815`)
- **14 Mobile-First Emergent Skills (`#5772`, `#5812`):** Shipped 14 personality-preserving mobile-first emergent skills.
- **Stale-Skill Pruning & Mobile-First CI Gates (`#5773`, `#5938`):** Added stale-skill pruning on upgrade and permanent mobile-first CI gates.
- **Podcast Voice Previews, Glossary & RSS Hygiene (`#5836`, `#5876`; `#5838`, `#5878`):** Added offline voice preview metadata, wave-wrap summaries, glossary normalization, and RSS feed server hygiene.
- **Humanizer Anti-Slop Prose Gate (`#5811`, `#5851`):** Added mobile-scannable anti-slop prose gate and profile UX.
- **Model-Gearing Canonical Preset (`#5815`, `#5850`):** Added canonical `\-plan` `(Recommended)` preset and quote.

### Added — Autopilot, Immune, Consolidation, Desktop Pool & World Fabric (`#5891`, `#5892`, `#5895`, `#5893`, `#5890`, `#5881`)
- **Autopilot Fault Isolation & Anomaly Telemetry (`#5891`, `#5922`; `#5892`, `#5923`):** Isolated repo tick faults/timeouts with monotonic progress checks and added deterministic tick anomaly telemetry with CAS/mtime PR lease eviction.
- **Consolidation Auto-Retraction Validation (`#5895`, `#5931`):** Added fail-closed auto-retraction receipt validation and invariant dedup.
- **Immune Fingerprint Normalization (`#5893`, `#5927`):** Normalized root-cause fingerprints and enforced fail-closed antibody expiry.
- **Desktop Pool FIFO/Aging Lease Fairness (`#5890`, `#5924`):** Added FIFO/aging lease fairness and zero-leak dead-PID reclamation.
- **World-Fabric Delta Compression (`#5881`, `#5906`):** Added O(changed-tiles) delta compression, clean freshness import, and bytes-saved telemetry.

### Added — Architect, Planner, Epistemic, VOI, Routing & Telemetry (`#5839`, `#5817`, `#5859`, `#5860`, `#5862`, `#5863`, `#5848`, `#5810`, `#5809`)
- **Architect & Planner Disjointness Gates (`#5839`, `#5874`; `#5817`, `#5867`):** Added fail-closed file disjointness/hotspot ranking in architect and directory-prefix disjoint ownership gate in `planner_council`.
- **Epistemic Quorum & Monotone CRC (`#5859`, `#5900`):** Added fail-closed zero-consensus quorum and monotone CRC mode.
- **Budgeted Multi-Horizon VOI (`#5860`, `#5898`):** Hardened budgeted multi-horizon VOI and token accounting bounds.
- **Tier Hysteresis Controller (`#5862`, `#5899`):** Added `TierHysteresisController` and bounded zero-subprocess snapshot.
- **Seeded Thompson Routing (`#5863`, `#5896`):** Enforced seeded Thompson determinism and fail-closed ban policy.
- **Arena v2 Digest & Pareto Ranking (`#5848`, `#5873`):** Hardened fail-closed digest verification and deterministic Pareto ranking.
- **Recover-Intent & Reopen-Radar (`#5810`, `#5861`; `#5809`, `#5852`):** Added deterministic intent-drift scoring with MCP parity, live trigger fingerprint dedup, and fail-closed staleness decay.

### Fixed — Calibration, Hardware, Stigmergic, Cost, Hooks, MCP & Upgrade (`#5857`, `#5858`, `#5882`, `#5894`, `#5884`, `#5847`, `#5853`, `#5856`, `#5845`, `#5830`, `#5831`, `#5835`)
- **Calibration Bounds & FDR (`#5857`, `#5907`; `#5858`, `#5897`):** Hardened Brier tracker, Conformal PID v2 bounds, e-BH wave FDR, and three-outcome bands determinism.
- **Hardware RAM Exhaustion Fail-Closed (`#5882`, `#5905`):** Failed closed on RAM exhaustion/critical pressure and added zero-cap tests.
- **Stigmergic Board Decay & Retention (`#5894`, `#5925`):** Hardened fail-closed decay bounds and replay retention.
- **Cost Config Loader Fallback (`#5884`, `#5917`):** Fell back to `fractalpus.config_loader` when `scripts` is absent.
- **Arena v2 Eval Firewall (`#5847`, `#5872`):** Hardened fail-closed eval firewall and e-value gate.
- **Hooks Schema, Sniper Scoping & Guards (`#5853`, `#5877`; `#5830`, `#5868`; `#5831`, `#5865`):** Enforced `PreInvocationHookResult` protojson schema parity, scoped L2 sniper exemption to `sniper_files`/`owned_globs`, and hardened `contract_lock` and `schedule_guard`.
- **Anti-Theater Autogen Exemption (`#5856`, `#5875`):** Exempted `FRACTALPUS:AUTOGEN` blocks from diff `ssot_shadow_literal`.
- **MCP SmartScript Runtime Call (`#5845`, `#5871`):** Passed `inputs=` instead of `params=` to `SmartScriptRuntime.run`.
- **Windows Silent Subprocess Call (`#5835`, `#5866`):** Passed `windows_silent_subprocess_kwargs` in `shadow_eviction` `ps` call.

## [5.21.13] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering Ghost Hands UIA normalization & `serve-http` seat RPC (`#5509`, `#5510`, `#5512`), Memory Cone Compactor & Pheromone Decay Pruner (`#5763`), live generation activation receipts & Tier-1 canary resilience (`#5800`), doctor plugin shadow backup / wheel parity audit & dry-run-first auto-remediation (`#5762`, `#5761`), RSI scar->PR->merge causal chain collector (`#5801`), zero-TTY greenfield & brownfield onboarding preflight (`#5760`), telemetry compounding velocity & Blood S0 conversion digest (`#5806`), budget settlement rollup Strangler-Fig cell (`#5804`), cost shift-burn rates & counterfactual ROI (`#5805`), native Blood S0 `disk_reap_s0` scratch classifier (`#5787`), and bus retire/ledger truncation fixes (`#5799`) (13 merged commits since `v5.21.12`, `5ffbe3e2..3369c3ef`).

### Added — Doctor, Onboarding & Live-State Resilience (`#5761`, `#5762`, `#5760`, `#5800`)
- **Safe Dry-Run-First Auto-Remediation (`#5761`, `#5820`):** Added dry-run-first auto-remediation planner and executor to `fractalpus doctor`.
- **Plugin Shadow Backup & Wheel Parity Audit (`#5762`, `#5840`):** Added plugin shadow backup and multi-python wheel parity audit cell to `fractalpus doctor`.
- **Zero-TTY Onboarding Preflight (`#5760`, `#5837`):** Added zero-TTY greenfield and brownfield preflight cell for onboarding.
- **Live Generation Activation Receipts & Tier-1 Canary Resilience (`#5800`, `#5843`):** Wired live generation activation receipts and Tier-1 canary resilience across live-state, autopilot, and canary.

### Added — Memory, Telemetry, Budget, Cost & RSI (`#5763`, `#5801`, `#5806`, `#5804`, `#5805`)
- **Memory Cone Compactor & Pheromone Decay Pruner (`#5763`, `#5841`):** Added deterministic Memory Cone Compactor and Pheromone Decay Pruner.
- **RSI Scar->PR->Merge Causal Chain Collector (`#5801`, `#5826`):** Wired real scar->PR->merge causal chain collector into the 60m proof crucible.
- **Compounding Velocity & Blood S0 Conversion Digest (`#5806`, `#5834`):** Added compounding velocity and Blood S0 conversion digest to telemetry.
- **Budget Settlement Rollup Cell (`#5804`, `#5832`):** Added settlement rollup Strangler-Fig cell for budget tracking.
- **Cost Shift-Burn Rates & Counterfactual ROI (`#5805`, `#5827`):** Added shift-burn rates, S0+S1 vs S2 counterfactual ROI, and waste anomalies.

### Added — Ghost Hands Seat RPC & Native Blood S0 Disk Reap (`#5512`, `#5787`)
- **Ghost Hands `serve-http` Seat RPC (`#5512`, `#5825`):** Added `serve-http` seat RPC and wired live telemetry.
- **Native Blood S0 `disk_reap_s0` (`#5787`, `#5822`):** Added native Blood S0 scratch classifier, Python bridge, and `disk_hygiene` seam.

### Fixed — Ghost Hands UIA & Bus Retire/Ledger (`#5509`, `#5510`, `#5799`)
- **Ghost Hands Surface 2 UIA Normalization (`#5509`, `#5510`, `#5842`):** Normalized Surface 2 UIA `nodes->children` and scoped `fg_before`.
- **Bus Retire & Ledger Truncation (`#5799`, `#5823`):** Eliminated spurious `bus_retire` failure receipts and the 256KB ledger truncation cliff.

## [5.21.12] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering S0 security firewalls (`#5767`, `#5770`), actionable S0 deny hints & canary timeout retry resilience (`#5768`), rich `--depth deep` feedback report synthesis (`#5769`), Pure-Blood S0 engines for shift-card scanning (`shift_card_scan_s0`), prompt/slash-command scanning (`prompt_scan_s0`), and scar deduplication & anti-pendulum (`scar_dedup_s0`, `#5730`), epistemic shift-handoff fidelity verification & scar-to-gate proposal synthesis (`#5764`, `#5765`), Multi-Repo Swarm Cockpit Aggregator (`#5755`), 1-command atomic `fractalpus bus finish` closeout helper (`#5753`), dogfooding & Win32 breakaway launcher improvements (`#5752`), plugin-recovery jittered backoff & stale-lock reclamation (`#5750`), and Ghost Seat `xdotool` Xvfb deadlock fix (`#5509`) (14 merged commits since `v5.21.11`, `eb567b48..d42e8c6f`).

### Added — Security Firewalls, Guards & Feedback (`#5767`, `#5770`, `#5768`, `#5769`)
- **S0 Prompt-Injection Firewall & Discussions Ingestor (`#5767`, `#5802`):** Added S0 prompt-injection firewall and cursor-tracked Discussions ingestor.
- **FL4 PR Origin & Fork Firewall (`#5770`, `#5798`):** Added S0 PR origin & fork firewall and wired `MergeTrainDaemonV2`.
- **Actionable S0 Deny Hints & Canary Retry Resilience (`#5768`, `#5796`):** Added actionable S0 deny hints and `stripped_path` timeout retry resilience.
- **Rich Deep Feedback Report Synthesizer (`#5769`, `#5795`):** Added `--depth deep` feedback report synthesizer.

### Added — Pure-Blood S0 Engines (`#5783`, `#5779`, `#5730`)
- **Shift-Card & `DONE.json` Scanner (`#5783`):** Added native BOM-tolerant `shift_card_scan_s0` engine.
- **Prompt & Slash-Command Scanner (`#5779`):** Added native Pure-Blood S0 `@prompt` & dual-surface slash-command scanner (`prompt_scan_s0`, PB2-3).
- **Scar Deduplication & Anti-Pendulum Engine (`#5730`, `#5794`):** Added Pure-Blood S0 `scar_dedup_s0` engine (PB2-1).

### Added — Epistemic Verification, Mission Control & Bus Ergonomics (`#5764`, `#5765`, `#5755`, `#5753`, `#5752`)
- **Lossless Shift-Handoff Fidelity Verifier (`#5764`, `#5791`):** Added epistemic verifier for lossless shift-handoff fidelity.
- **Automated Scar-to-Gate Proposal Synthesizer (`#5765`, `#5790`):** Added epistemic synthesizer proposing gates from recurring scars.
- **Multi-Repo Swarm Cockpit Aggregator (`#5755`, `#5777`):** Added Multi-Repo Swarm Cockpit Aggregator to mission control.
- **Atomic `fractalpus bus finish` Closeout Helper (`#5753`, `#5780`):** Added 1-command atomic `fractalpus bus finish` closeout helper.
- **Dogfooding & Win32 Breakaway Launcher (`#5752`, `#5785`):** Added bundled smartscripts discovery, single-file feedback `--output`, and Win32 breakaway launcher.

### Fixed — Ghost Seat & Plugin Recovery (`#5509`, `#5750`)
- **Ghost Seat Xvfb Deadlock (`#5509`, `#5793`):** Removed `xdotool mousemove --sync` deadlock on Xvfb and accepted `text_type`.
- **Plugin Recovery Stale-Lock Reclamation (`#5750`, `#5792`):** Added jittered backoff and safe dead-PID stale-lock reclamation.

## [5.21.11] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering live `degraded_organs` drilldown & 1-command remediation (`#5754`), Ghost Hands StageA-Hardening-2 live-Jev & concurrent Docker multi-seat superlinear benchmark with HD mosaic (`#5512`), `/model-gearing` DE-2 ergonomics RSI fixes (`#5751`), RSI Cockpit cross-project pressure broker telemetry aggregator & live 60-min autonomous RSI proof observer (`#5735`, `#5734`), multi-repo `smartscript.v2.1` pack-sync with SHA-256 provenance (`#5733`), and detached-worktree post-merge regression bisector (`#5725`) (7 merged commits since `v5.21.10`, `9972011f..501123d8`).

### Added — Vitals, Ghost Hands StageA-Hardening-2 & RSI Cockpit (`#5754`, `#5512`, `#5734`, `#5735`)
- **Live `degraded_organs` Drilldown & Remediation (`#5754`, `#5782`):** Added live `degraded_organs` drilldown and 1-command remediation in vitals.
- **Ghost Hands StageA-Hardening-2 (`#5512`, `#5746`):** Added live-Jev + concurrent Docker multi-seat superlinear benchmark and HD mosaic verification.
- **RSI Cockpit Telemetry & Proof Observer (`#5735`, `#5778`; `#5734`, `#5775`):** Added cross-project pressure broker telemetry aggregator and live 60-min autonomous RSI proof observer.

### Added — SmartScript Depot Pack-Sync & Release Bisector (`#5733`, `#5725`)
- **Multi-Repo `smartscript.v2.1` Pack-Sync (`#5733`, `#5776`):** Added multi-repo `smartscript.v2.1` pack-sync with SHA-256 provenance.
- **Detached-Worktree Regression Bisector (`#5725`, `#5756`):** Added detached-worktree post-merge regression bisector to the release train.

### Fixed — `/model-gearing` Ergonomics (`#5751`)
- **DE-2 Ergonomics RSI Catches (`#5751`, `#5781`):** Cured DE-2 ergonomics RSI catches in `/model-gearing`.

## [5.21.10] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the Desktop Pool Gen-3 organs & watchable mosaic telemetry (`#5697`, `#5698`, `#5699`), World-Fabric adaptive freshness decay & multi-agent read-share coherency (`#5658`, `#5659`), Skills Mesh dynamic skill-graph validator & cross-harness Dual-Surface/`*maxx` handoff auditor (`#5720`, `#5721`), zero-leak prompt vault & `/pcp` compounding telemetry (`#5722`), post-release live canary scorer (`#5723`), and RSI DP-3 native bin test isolation & wheel install timeout retries (`#5715`) (10 merged commits since `v5.21.9`, `c5c0923a..d498c6d3`).

### Added — Desktop Pool Gen-3 Organs & World-Fabric Coherency (`#5697`, `#5698`, `#5699`, `#5658`, `#5659`)
- **DP-1 Disjoint Seat-Pool Scheduler (`#5697`, `#5741`):** Added disjoint seat-pool scheduler and Gen-3 organ for multi-seat desktop pool orchestration.
- **World-Fabric Multi-Seat Cache Bridge (`#5698`, `#5739`):** Added World-Fabric multi-seat cache bridge and Gen-3 organ.
- **Watchable Mosaic Pool Telemetry & Desktop-1 Guard (`#5699`, `#5740`):** Added watchable mosaic pool telemetry and Desktop-1 isolation guard.
- **World-Fabric Freshness & Coherency (`#5658`, `#5724`; `#5659`, `#5727`):** Added adaptive freshness decay & Jev-box confidence scorer (WF-2) and multi-agent read-share telemetry with coherency witness.

### Added — Skills Mesh, Prompt Vault Telemetry & Release Canary (`#5720`, `#5721`, `#5722`, `#5723`)
- **Skills Mesh Topology & Handoff Auditing (`#5720`, `#5737`; `#5721`, `#5738`):** Added dynamic skill-graph & handoff topology validator and cross-harness Dual-Surface & `*maxx` handoff auditor.
- **Zero-Leak Prompt Vault & `/pcp` Telemetry (`#5722`, `#5743`):** Added zero-leak vault usage and `/pcp` compounding telemetry.
- **Post-Release Live Canary Scorer (`#5723`, `#5742`):** Added post-release live canary scorer to the release train.

### Fixed — RSI Native Bin Tests & Wheel Install Resilience (`#5715`)
- **RSI DP-3 Isolation & Retries (`#5715`, `#5736`):** Isolated DP-3 native bin tests, honored hook-helper markers, and added retries for wheel install timeouts.

## [5.21.9] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the emergent `/model-gearing` configurator, completing all 3/3 Portable Packs & Cartridges (`#5656`) and 3/3 Cross-Repo RSI Transfer Proof (`#5609`) milestones, and fixing the P0 autopilot isolated worker `SyntaxError`, native `wire_mesh` auto-repair & `*w` targets, and Ghost Hands reflex precision (8 merged commits since `v5.21.8`, `1aa00bc4..80a6b4cd`).

### Added — Emergent `/model-gearing` & Portable Cartridges (`#5687`, `#5656`, `#5609`)
- **Emergent `/model-gearing` Configurator (`#5687`, `#5710`):** Interactive `/model-gearing` slash command & emergent configurator for model tiers, effort gearing, and user preferences.
- **Portable Packs & Cartridges (`#5656` — 3/3 Complete):** Universal multi-browser & workspace triage SmartScripts v2 packs (`#5660`, `#5704`), portable project cartridge packager with fail-closed hygiene & atomic import (`#5661`, `#5705`), and clean-room cartridge verifier & cross-harness compatibility checker (`#5662`, `#5707`).
- **Cross-Repo RSI Transfer Proof (`#5609` — 3/3 Complete):** Clean-room cross-repo autonomous RSI transfer proof (ASI-F3 `#5613`, `#5703`).

### Fixed — Autopilot Worker, Native `wire_mesh` & Ghost Hands Reflex Precision
- **P0 Autopilot Isolated Worker SyntaxError (`#5708`, `#5714`):** Fixed `SyntaxError` in `_ISOLATED_SUBSYSTEM_WORKER_CODE` across all enrolled hub repos.
- **Native `wire_mesh` Auto-Repair & `*w` Targets (`#5695`, `#5709`):** Auto-repair stale dual sums, recover circuit breaker, and support windowless `*w` native targets.
- **Ghost Hands Reflex Precision (`#5696`, `#5706`):** Context-aware & word-boundary precision for reflex cell and pre-invocation hooks.

## [5.21.8] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, completing all 3/3 Pure-Blood S0 Engines (`#5646`), Cross-Repo SmartScripts Federation (ASI-F1), Control Room drift auto-recompiler & cross-project headroom broker, speculative pre-merge cumulative integration gate, Swarm Observability SO-2/SO-3, downstream hardening & precision fixes, and Ghost Hands StageA-1 real Win32 `PrintWindow` capture (13 merged commits since `v5.21.7`, `4037d9b0..7dd22d5c`).

### Added — Pure-Blood S0 Engines (`#5646` — 3/3 Complete)
- **PB-1 (`#5648`, `#5690`):** Pure-Blood S0 multi-hundred-agent disjoint lease broker (`lease_broker_s0`).
- **PB-2 (`#5684`):** Pure-Blood S0 event-bus coalescer (`bus_compact_s0`).
- **PB-3 (`#5691`):** Pure-Blood S0 SmartScript v2 SHA-256 verifier (`smartscript_verify_s0`).

### Added — Control Room, Headroom & Frontier Unlocks
- **Cross-Repo SmartScripts Federation (`#5611`, `#5673`):** Signed zero-secret cross-repo federation sync (ASI-F1).
- **Control Room & Headroom (`#5647`):** CR-2 closed-loop SmartScripts drift auto-recompiler (`#5652`, `#5689`) & CR-3 Cross-Project Live OS Headroom Broker (`#5653`, `#5682`).
- **Frontier Unlocks (`#5634`):** FU-3 speculative pre-merge cumulative integration gate (`git merge-tree --write-tree`, `#5637`, `#5688`).
- **Swarm Observability (`#5641`):** SO-2 CI Failure & Flake Root-Cause Synthesizer (`#5643`, `#5674`) & SO-3 multi-repo workspace health snapshot (`projects health`, `#5644`, `#5686`).

### Fixed — Downstream Hardening, Precision & Ghost Hands
- **Downstream Hardening (`#5624`):** DH-1 degraded-organ import storm & bare `scripts.*` wheel imports cure (`#5625`, `#5668`); DH-2 `manifest_sha256` auto-migration (`doctor --fix`) & hard-ban `.ops` NTFS junctions (`#5626`, `#5676`).
- **Downstream Precision (`#5630`):** DP-3 BOM-tolerant Blood status, `*.staleness` filter & atomic `SHA256SUMS`/manifest parity (`#5633`, `#5680`).
- **Ghost Hands StageA-1 (`#5510`, `#5683`):** Real Win32 HDESK `PrintWindow` capture for StageA-1 live proof.

## [5.21.7] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering clean-wheel & Windows host hardening, PreInvocation hook + Blood `prompt_vault.blood` fixes, routing economy & exit-code telemetry calibration, Phase 1 real-target feasibility probe gate, lossless shift ergonomics, and Swarm-ASI W3-1 completing 9/9 Epic `#5570` milestones (8 merged commits since `v5.21.6`, `1d2888fd..53159697`).

### Fixed — Clean-Wheel, Routing Telemetry & Windows Host Hardening
- **Clean-Wheel `scripts.config_loader` Guard (`#5654`, `#5672`):** Guarded top-level `scripts.config_loader` imports in `fractalpus/ghost_hands/{closed_loop_agent,perception}.py` with `HOSTED_JEV_MODEL_ID` fallback (4/4 CI + 3-OS Live Smoke green).
- **Windows Atomic Replace & Upgrade Hygiene (`#5627`, `#5669`):** WinError 5 atomic-replace/lock backoff, `~*` & `.lock.lock` `doctor` debris hygiene, polyglot HUD `release_version`, and downstream dirty-tree upgrade sync.
- **PreInvocation Hook Polish & Blood `prompt_vault.blood` (`#5623`, `#5665`):** Cured 3 live `PreInvocation` hook noise bugs across Python + `fractalpus-native/hooks/prompt_vault.blood` (triggers fresh Blood native binaries).
- **Plan Contract & Pre-Boilerplate Ghost Hands Intent (`#5631`, `#5670`):** Honored `plan_contract_gate` config and stripped pre-boilerplate Ghost Hands intent.
- **Routing Economy & Exit-Code Telemetry (`#5632`, `#5675`):** Calibrated routing economy and propagated real outcome & exit-code telemetry.

### Added — Swarm-ASI 9/9 Complete, Feasibility Probe Gate & Lossless Shift Ergonomics
- **Swarm-ASI W3-1 (`#5590`, `#5667`):** Closed-loop Autopilot RSI flywheel, hub deadlock cure, self-re-exec, and SmartScripts hub sync (completing 9/9 Epic `#5570` milestones).
- **Phase 1 Real-Target Feasibility Probe Gate (`#5635`, `#5666`):** Added Phase 1 real-target feasibility probe gate for research planning.
- **Lossless Shift Rotate & Rebind (`#5628`, `#5664`):** Lossless `shift rotate`/hygiene, `rebind` depth discovery, `status` split-brain cure, and UTF-8 BOM `DONE.json` handling.

## [5.21.6] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 UX & feedback reliability cures, Ghost Hands Wave 2 Phase B consolidation & Stage A live proofs, and Swarm-ASI W1-2 / W2-1 / W2-2 / W3-2 & CI fixes (12 merged commits since `v5.21.5`, `1eae534b..8628b291`).

### Fixed — P0 UX & Feedback Reliability
- **README Box A+Z Auto-Invoke Syntax (`#5622`, `#5638`):** Enforced Box A+Z auto-invoke syntax inside prompt boxes, and replaced `--interactive` with 3-question non-interactive init in README Step 1 (`#5606`).
- **`/fractalpus-feedback` 5-Layer Cure (`#5618`, `#5639`):** Wired CLI `interview`/`draft`/`list` subcommands, `SKILL.md` flags, SmartScript pack, v5.21 `.ops/` signals, and strict `repo_slug` redactor.
- **Downstream Ergonomics & Vitals (`#5619`, `#5629`):** Fixed `/pp` auto-invoke discovery, `org_vitals` `gh_check` kwarg, and `auto_upgrade_cmd` lazy import.

### Added & Changed — Ghost Hands Wave 2 & Stage A
- **Wave 2 Phase B Consolidation (`#5511`, `#5605`):** Consolidated `safety_walls`, `orchestrator`, and `__init__` while exorcising legacy sprawl to `<10` core modules.
- **Stage A Live Proofs (`#5510`, `#5620`; `#5512`, `#5617`):** Added StageA-1 cold unseen-app live execution proof and StageA-2 superlinear telemetry benchmark & making-of mosaic pack.

### Added & Fixed — Swarm-ASI & CI
- **Swarm-ASI W1-2 (`#5584`, `#5603`):** Direct Mode-A L3 sniper fast-lane, null-safe topology guard, and timeout write-cone fencing.
- **Swarm-ASI W2-1 (`#5588`, `#5621`):** Autonomous closed-loop RSI state machine, live Jev triage, anti-pendulum, and scar non-resurrection.
- **Swarm-ASI W2-2 (`#5589`, `#5607`):** Atomic live hot-swap, serving-process epoch ack, `plugin_lock` recovery, and canary rollback.
- **Swarm-ASI W3-2 (`#5591`, `#5640`):** Unattended 60m autonomous RSI proof crucible and honesty ladder receipt.
- **CI (`#5608`, `#5616`):** Disabled `setup-python` pip cache on docs-only PRs.

## [5.21.5] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, completing the UX Overhaul (`#5573` — 5/5) and Ghost Hands Wave 2 Phase A (`#5505` — 3/3) alongside 4/5 landed Swarm-ASI Wave 1 (`#5570`) milestones (12 merged commits since `v5.21.4`, `e007f672..4986ba2a`).

### Added — UX Overhaul (`#5573` — 5/5 Complete)
- **UX-1 (`#5574`, `#5596`):** GitHub README Day-0 UX & Dual-Surface Slash Command Gate.
- **UX-2 (`#5575`, `#5597`):** Frictionless org setup, repo-aware emergent interview & bulletproof init.
- **UX-3 (`#5576`, `#5592`):** Polished human-facing skills, `/status`, and `/guide` output.
- **UX-4 (`#5577`, `#5598`):** Agent-native ergonomics & clean-room dogfood crucible.
- **UX-5 (`#5578`, `#5594`):** `/pp` & `/pcp` Antigravity auto-invoke normalizer & `prompt save --file/--stdin` UX.

### Added — Ghost Hands Wave 2 Phase A (`#5505` — 3/3 Complete)
- **W2-1 (`#5506`, `#5581`):** Unified dual-surface `seat_runtime`, real pixel-delta perception & generic GPU `ghost_seat` Dockerfile.
- **W2-2 (`#5507`, `#5595`):** Pure-Blood S0 `world_state` & 3-Gear `closed_loop_agent`.
- **W2-3 (`#5508`, `#5582`):** Consolidated private hardware `browser_farm` & split-screen `mosaic_recorder`.

### Added & Fixed — Swarm-ASI Wave 1 (`#5570` — 4/5 Landed)
- **W1-1 (`#5583`, `#5601`):** Atomic dual-manifest co-commit, self-healing breaker, and honest `wire_mesh` attribution.
- **W1-3 (`#5585`, `#5599`):** Canonical effectiveness join, bus stub cure & live directory tidy guard.
- **W1-4 (`#5586`, `#5602`):** Tier 1/2 live contract & Win32 0-popup canaries and probe/guard theater cure.
- **W1-5 (`#5587`, `#5600`):** Unified WAL motif mining, store lock & fail-closed airlock.

## [5.21.4] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering native `@prompt:<Name>` expansion & MCP autocomplete parity, zero-rollback host upgrades across PEP 668 / `uv`-managed Pythons, Ghost Hands Wave 1 anti-app-overfit & zero-CUL drift CI gates, and upgraded README Start Here & dynamic slash command syntax gates (4 merged commits since `v5.21.3`, `a14f2958..2f30254a`).

### Added — Prompts, Ghost Hands CI & Docs
- **Native `@prompt:<Name>` Expansion & MCP Autocomplete (`#5567`, `#5580`):** Python + Native Blood PreInvocation `@prompt:<Name>` auto-expansion and MCP autocomplete parity.
- **Ghost Hands Wave 1 (`W1-3`, `#5504`, `#5518`):** Permanent anti-app-overfit and zero-CUL drift CI gates.
- **README Start Here & Dynamic Slash Command Gate (`#5568`, `#5571`):** Upgraded README Start Here prompts & Slash Commands catalog + dynamic `slash_command_syntax_gate`.

### Fixed — Local Upgrade
- **Zero-Rollback Host Upgrade (`#5572`, `#5579`):** Skip PEP 668 `EXTERNALLY-MANAGED` and `uv`-managed base Pythons in `fractalpus upgrade --local-main` so default live hot-swap succeeds cleanly across all host Pythons.

## [5.21.3] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 zero-popup autopilot workers, default live hot-swap upgrades with `WinError 32` neutralization, Ghost Hands Wave 1 legacy CUL naming purge, and CI facade parity & README slash syntax updates (4 merged commits since `v5.21.2`, `d3ec88d5..b61ec387`).

### Fixed — P0 Autopilot Workers & Local Upgrade
- **P0 Zero-Popup Autopilot Workers (`#5565`, `#5566`):** Installed silent `CREATE_NO_WINDOW` `Popen` guard in `daemon_supervisor.py` `-c` isolated subsystem workers, `fractalpus/__init__.py` windowless `pythonw.exe` import guard, and `release_train.py` `CREATE_NO_WINDOW` + AST gate.
- **Default Live Hot-Swap Upgrade (`#5560`, `#5563`):** `fractalpus upgrade --local-main` now hot-swaps live by default without deferring behind active shifts, neutralizes `WinError 32` shadow locks, and discovers all host Pythons including `Python313`.

### Changed — Ghost Hands & CI / Docs
- **Ghost Hands Wave 1 (`W1-2`, `#5530`):** 100% legacy CUL naming purge & `runtime.py` stub cleanup.
- **CI Facade Parity & README Slash Syntax (`#5562`, `#5564`):** Replaced 400-LOC cement checks with facade parity verification and updated README feedback slash syntax.

## [5.21.2] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the P0 Zero-Popup Windows Native Cure for Blood `fractalpus-nativew.exe` (1 merged commit since `v5.21.1`, `1a3d5b31..77d48146`).

### Fixed — P0 Windows Native Zero-Popup Cure
- **P0 Zero-Popup Windows Native Cure (`#5547`, `#5558`):** Replaced `cmd.exe` shell execution in Blood native `fractalpus-nativew.exe` with Win32 `fp_sys_run_silent` (`CreateProcessW` + `CREATE_NO_WINDOW`), eliminating Windows Terminal / console focus-steal popups from Autopilot Hub.

## [5.21.1] - 2026-12-31

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering L3/Sniper lifecycle & orphan zombie hygiene, commit-SHA-fresh local upgrade & wheel parity verification, faster release CI artifact uploads, native Antigravity auto-invoke docs, and 10 upgraded emergent human-facing skills (5 merged commits since `v5.21.0`, `683bdc34..727b56a1`).

### Fixed — Lifecycle, Local Upgrade & Release CI
- **Lifecycle & Zombie Hygiene (`#5550`, `#5554`):** Guaranteed L3/Sniper auto-archive and added retired orphan zombie sweeper.
- **Local Upgrade & Wheel Parity (`#5551`, `#5555`):** Forced commit-SHA-fresh wheel reinstall and fail-closed `site-packages` verification in `fractalpus upgrade --local-main`.
- **Fast Release CI (`#5553`, `#5556`):** Added 3-minute artifact upload timeouts and exact unified-CLI reuse diff in `.github/workflows/release.yml`.

### Added — Emergent Skills & Auto-Invoke Docs
- **Emergent Skills & Auto-Invoke Docs (`#5540`, `#5549`, `#5529`, `#5557`):** Standardized full Antigravity `[cmd](slashCommand;cmd)` auto-invoke syntax across docs & living-docs sync and upgraded 10 emergent human-facing skills with interviews and contextual handoff graphs.

## [5.21.0] - 2026-12-31

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 Windows host & autopilot reliability cures, emergent adaptive feedback & full README rework, Prompt Vault / Feature Compass / native `[cmd](slashCommand;cmd)` UX, emergent Swarm & Ambition Quartet + quality/delivery SmartScripts packs, Ghost Hands W1-1 exorcism, and Pure-Blood S0 expansion (33 merged commits since `v5.20.1`, `adcea1c0..cb9c2fce`).

### Fixed — P0 Host & Autopilot Reliability
- **`#5520` (`#5517`):** Added single-flight L0 rotation lock, repo-scoped `parent_cid`, and Windows `WinError 5`/`32` atomic write retry in autopilot.
- **`#5537` (`#5532`):** Eliminated flashing console windows and focus steal from the autopilot hub with 90 Python `CREATE_NO_WINDOW` fixes and `pythonw.exe` hub launch.
- **`#5499` (`#5495`):** Broke circular import between podcast and humanizer via lazy anti-slop gate import.

### Added — Feedback & Docs
- **`#5519` (`#5514`):** Shipped emergent adaptive skill interview engine, consent-gated collector, and fail-closed 3-tier redactor.
- **`#5531` (`#5515`):** Added `/fractalpus-feedback` & `/submit-feedback` skills, SmartScript pack, and fail-closed submitter.
- **`#5533` (`#5516`):** Completed full README rework, downstream feedback prompt, and living docs sync.

### Added — Prompt Vault, Compass & PCP
- **`#5536`:** Shipped PV-1 Prompt Vault engine, universal presets, CLI cell, and `@prompt:` auto-resolver hook.
- **`#5534` (`#5525`):** Added self-aware feature compass (`<250`-token session injection) and `/guide` navigator.
- **`#5535` (`#5524`):** Added human-facing `/pp` & `/pcp` skills and native post-compaction anchor.
- **`#5542`, `#5543` (`#5541`), `#5546` (`#5539`):** Standardized native Antigravity `[cmd](slashCommand;cmd)` auto-invoke syntax across skills, PCP, bus SSOT (`slash_command_format`), and CI syntax gate.

### Added — Emergent Skills & SmartScripts Packs
- **`#5544` (`#5527`), `#5548`:** Added Swarm & Ambition Quartet (`/brainstorm`, `/mega-plan`, `/megaswarm`, `/ambitionmaxx`) skills, `smartscript.v2` packs, and tests.
- **`#5545` (`#5528`):** Added emergent quality & delivery duo skills and SmartScripts packs.

### Added & Fixed — Ghost Hands, Pure-Blood S0 & Core Hardening
- **`#5521` (`#5502`), `#5494` (`#5376`):** Exorcised app-macro scripts, synthetic gauntlets, and app Dockerfiles (W1-1); fixed Blender Render modal dismissal and gated `distinct_frame_count>=12`.
- **`#5498` (`#5463`), `#5475` (`#5421`), `#5488` (`#5453`), `#5487` (`#5448`), `#5476` (`#5433`):** Added Pure-Blood S0 AST conflict-cone & contention radar, squad speciation & role-chemistry router, multi-stack detector & build-adapter classifier, doctrine capture & Reason+Expiry gate, and `contract_verify_s0` verifier.
- **`#5497`, `#5500`, `#5496`, `#5484`, `#5481`, `#5486`, `#5485`, `#5482`, `#5480`, `#5479`, `#5467`:** Hardened CI failure healer, content-addressed depot store, triad intel router, dynamic `*_s0` Blood parity benchmarks, nightly RSI loop, feature_bench ROI scorer, Crucible Gen-4 holdout guard, distill-mind & reopen-ideas pilots, GitHub bot deduplication, bi-temporal research pyramid, and hosted `jev-1.16.0` calibration tuner.

## [5.20.1] - 2026-12-30

Patch release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering P0 Windows `--from-github` upgrade & windowless binary cures, Pure-Blood S0 expansion, Ghost Hands multi-seat studio & browser farm upgrades, and autonomic brain, docs-sync, onboarding & governance improvements (26 merged PRs since `v5.20.0`, `a439051d..77175758`).

### Fixed & Added — P0 Windows `--from-github` Upgrade & Windowless Binary Cures
- **`#5478` (`#5458`):** Synced `fractalpus-nativew.exe` across all native bin slots and preferred installed wheel plugin root on `--from-github`.
- **`#5460` (`#5457`):** Excluded `PLUGIN_COPY_EXCLUDED_DIRS` and pruned stale leaked dirs in `_sync_tree_in_place`.
- **`#5477`:** Added unified multi-repo micro-release propagation, airlock handoff, and post-release convergence verifier.

### Added — Pure-Blood S0 Expansion
- **`#5426`:** Added SmartScript v2 motif matcher and `$0` replay accelerator.
- **`#5438`:** Added hook policy, plan-contract gate, and orphan-reap evaluator.
- **`#5430`:** Added world-state spatial index and `<1ms` hit-rate cache.
- **`#5445`:** Added skill-preference and routing policy matcher.
- **`#5405`:** Added multi-seat fabric lease and temporal ring arbitrator.
- **`#5443`:** Added Pure-Blood subtractive parity gate.
- **`#5441`:** Recognized live-Python-bridged drop-in cellular Blood crates.

### Added & Fixed — Ghost Hands Multi-Seat Studio & Browser Farm
- **`#5461`:** Added native-rate radix-2 FFT octave bands.
- **`#5446`:** Fixed live 3-seat Docker studio Blender X11 / LMMS / Chromium CC0 pipelines.
- **`#5431`:** Added human-safe host isolation proof and multimodal critic.
- **`#5428`:** Added parallel private Chrome profile isolation and Canon Law 1 browser farm.
- **`#5425`:** Integrated HDESK/WGC/WASAPI multi-seat telemetry into the adaptive scheduler.

### Added & Fixed — Autonomic Brain, Docs-Sync, Onboarding & Governance
- **`#5468`:** Shipped 3-Gear Autonomous Docs-Sync Pipeline (`S0 -> S1 Jev -> S2 DeepSeek`).
- **`#5469`:** Added anytime-valid BAI racing in specialization auto-evolver.
- **`#5459`:** Added `astra_pool_v2` risk-tier routing and witness verdict aggregation.
- **`#5444`:** Added `arena_v2` cross-family Pareto arena and e-value BAI router.
- **`#5442`:** Added metacognition gravity-well retry detector and intervention bridge.
- **`#5440`:** Added native memory-cone bridge and priority btw inbox.
- **`#5439`:** Added octopus-mesh neural router.
- **`#5437`:** Added S2 `:floor` 429 fallback router.
- **`#5419`:** Added clean-room multi-stack onboarding crucible.
- **`#5418`:** Whitelisted `bus launch-one --level L0` under RED lock.
- **`#5417`:** Hardened MCP server discovery, comms, and federation.

## [5.20.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the fast Windows upgrade cure & windowless sweep, Pure-Blood S0 expansion, Ghost Hands multi-seat studio & creative pipelines, and autonomic brain, capsules, SmartScripts & governance upgrades (29 merged PRs since `v5.19.0`, `736c449b..dcd67829`).

### Added & Fixed — Fast Windows Upgrade Cure & Windowless Sweep
- **`#5416` (`#5392`):** Added `_upgrade_helpers.py` fast excluded-dir copy-staging, single-level staging path, and zero-console doctor subprocess.
- **`#5363` (`#5350`):** Completed repo-wide `CREATE_NO_WINDOW` sweep and `windows_no_window_gate` enforcement.
- **`#5415` (`#5396`):** Added HTTP 404 durable-inbox rebind and corrupt shift card auto-pruner.
- **`#5369` (`#5298`):** Added event-driven CI/release watcher and autopilot RPC liveness.

### Added — Pure-Blood S0 Expansion
- **`#5364`, `#5359`, `#5336`, `#5282`:** Added `budget_ledger_s0`, `cutover_oracle_s0`, `multi_repo_hub_s0`, and `worktree_diff_s0`.
- **`#5301`:** Added dirty-tile visual delta and shared world-state cache.

### Added & Fixed — Ghost Hands Multi-Seat Studio & Creative Pipelines
- **`#5401`:** Shipped unified multi-seat orchestrator and shared world-state fabric.
- **`#5362`:** Added AIMD elastic seat autoscaler.
- **`#5410`, `#5408`, `#5407`, `#5370`, `#5361`:** Added Blender EEVEE choreography, Chromium `/tmp/gh_downloads` handoff, LMMS SF2 PulseAudio render + silent-WAV gate, and purity frames.

### Added & Fixed — Autonomic Brain, Capsules, SmartScripts & Governance
- **`#5406`:** Added entropy reaper / Borax shelfware pruner.
- **`#5404`:** Added `bon_mav` ToT e-value coding race.
- **`#5403`:** Added genius capsule airlock and lossless shift handoff.
- **`#5402`:** Added P55-3 SmartScripts auto-composer SHA-256 sealing and Blood runner.
- **`#5390`, `#5389`, `#5388`, `#5387`, `#5386`, `#5368`, `#5367`, `#5366`, `#5365`:** Shipped autonomic brain, capsule, and governance improvements.

## [5.19.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering Phase 51 Windowless Windows & Zero-Flash UX (4/4), the fast Windows `--from-github` upgrade cure (<180s North Star) and self-healing engine, 10+ new Pure-Blood S0 crates with cellular auto-discovery, the real creative studio / HDESK / multi-seat control plane, and autonomic brain, economics, and governance upgrades (46 merged PRs since `v5.18.0`).

### Added & Fixed — Phase 51 Windowless Windows & Zero-Flash UX (4/4)
- **`#5348`:** Added windowless Blood PE binary (`fractalpus-nativew.exe`) and Win32 `CREATE_NO_WINDOW` FFI hardening.
- **`#5337`:** Added permanent `windows_no_window_gate` CI AST gate.
- **`#5345`:** Completed windowless Antigravity `hooks.json` and native hook runner cutover.
- **`#5347`:** Added idle-repo zero-spawn backoff and pure in-process heartbeat.

### Added & Fixed — Fast Windows `--from-github` Upgrade Cure (<180s North Star) & Self-Healing
- **`#5339`:** Eliminated 25-minute Windows upgrade latency via 14-dir `.git`/`worktrees` exclude and staging fix.
- **`#5312`:** Added atomic `doctor-repair` self-healing engine.
- **`#5300`:** Added continuous canary/rollback self-healing.
- **`#5303`:** Added zero-poll native daemon watchdog.
- **`#5316`:** Added live autonomous release convergence proof.

### Added — Pure-Blood S0 Expansion & Cellular Auto-Discovery
- **`#5314`:** Added drop-in cellular Blood crate auto-discovery.
- **`#5288`, `#5309`, `#5295`, `#5299`, `#5271`, `#5270`, `#5274`, `#5248`:** Added `train_queue_s0`, `stigmergy_s0`, `bus_launch_s0`, `release_verify_s0`, `smartscript_seal_s0`, `file_lock_s0`, `hook_dispatcher_s0`, and `proc_hygiene_s0`.
- **`#5343`:** Added Blood S0 crystallizer transpiler.

### Added — Real Creative Studio, HDESK & Multi-Seat Control Plane
- **`#5315`, `#5317`, `#5344`:** Shipped P37 3-seat studio and Blender GPU/EEVEE choreography.
- **`#5273`:** Added `14.2us` HDESK human-input yield.
- **`#5289`:** Added zero-copy MPMC seqlock dirty-tile SHM.
- **`#5335`:** Added cross-OS hybrid a11y perception.
- **`#5269`, `#5258`, `#5254`, `#5290`:** Added multi-profile private Chrome broker, isolated per-seat audio capture, universal app auto-discovery, and multi-seat crash-recovery reaper.
- **`#5310`, `#5292`, `#5275`:** Added visual-drift & modal-interrupt recovery, visual/auditory director-critic loop, and cross-app vision-motor orchestration.

### Added — Autonomic Brain, Economics & Governance
- **`#5342`, `#5318`, `#5338`, `#5302`:** Added multi-horizon VOI planner, `ParetoBandit` + `ContinuousAuctionScheduler`, online conformal quorum fusion & Brier drift, and S1/S2 adaptive escalation calibration.
- **`#5313`, `#5311`, `#5341`:** Added Merkle provenance ledger, adversarial prompt-injection shield, and zero-jargon Mission Control `<50ms` stream.
- **`#5287`, `#5291`, `#5340`, `#5346`, `#5264`:** Added autonomous workflow crystallization, cross-project SmartScript v2 capsule exchange, holdout promotion gate, `gh-portal` glob-overlap enforcer, and cross-shift scar distillation.
- **`#5237`, `#5268`:** Added 4-axis compounding scorecard and superlinear concurrency harness.

## [5.18.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering the Phase 40 live `v5.17.0` dogfood RSI cure (4/4), 2 new Pure-Blood S0 crates (`27` -> `29` crates in `fractalpus-native/`), multi-seat real creative studio and shared grounding (Phases 31, 35, 36, 38), and hardware arbitration, routing economy, and overnight endurance (15 merged PRs since `v5.17.0`).

### Fixed — Phase 40 Live `v5.17.0` Dogfood RSI Cure (4/4)
- **`#5252`:** Enforced dual-entry `SHA256SUMS.txt` parity and fail-safe multi-slot native mirroring.
- **`#5250`:** Relocated plugin backup and rollback staging out of `plugins/`.
- **`#5253`:** Eliminated Autopilot Hub tick-1 `30.0s` isolated-worker timeouts.
- **`#5249`:** Enforced complete downstream `.ops/fractalpus.lock.json` field parity.

### Added — 2 New Pure-Blood S0 Crates (`27` -> `29` crates in `fractalpus-native/`)
- **`#5203`:** Added zero-copy `dirty_tile_s0` frame differ and per-window capture indexer.
- **`#5226`:** Added `input_lease_arbiter` and multi-seat runtime seam.

### Added & Fixed — Multi-Seat Real Creative Studio & Shared Grounding (Phases 31, 35, 36, 38)
- **`#5212`:** Added real-time shared grounding and CC0 asset cache across containers and host.
- **`#5228`:** Wired collaborative scene graph and choreographer.
- **`#5235`:** Added live multi-app creative project persistence and iterative critic-driven refiner.
- **`#5222`, `#5251`:** Shipped Phase 31 live-proof studio polish.

### Added — Hardware Arbitrator, Routing Economy & Overnight Endurance
- **`#5236`:** Added cross-repo hardware pressure broker and dynamic headroom arbitrator.
- **`#5229`:** Added self-improving Thompson/Pareto receipts and SHA-256 prompt-cache distillation.
- **`#5220`:** Added overnight endurance, shift verification, and NUL-state rescue.
- **`#5219`:** Added autonomous downstream repo mission dogfood harness and public/private airlock.

## [5.17.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering 4 new Pure-Blood S0 crates (`23` -> `27` crates in `fractalpus-native/`), live RSI hardening and the mathematical anti-shelfware BFS gate, the multi-seat real creative studio and native Windows HDESK control plane with Phase 31 live-proof runtime fixes, the real-computer workflow SmartScript v2 pack library, and Autopilot Hub self-healing CI and E2E benchmarks (20 merged PRs since `v5.16.0`).

### Added — 4 New Pure-Blood S0 Crates (`23` -> `27` crates in `fractalpus-native/`)
- **`#5179`:** Added `cli_doctor_fast` and `bus_status_fast` Pure-Blood S0 native engines.
- **`#5191`:** Added `autopilot_fast_ticks` Pure-Blood S0 native engine.
- **`#5183`:** Added `smartscript_dag_s0` Pure-Blood S0 native DAG engine.

### Added & Fixed — Live RSI Hardening & Anti-Shelfware Gate
- **`#5176`:** Hardened Windows `--from-github` upgrades with `WinError 5` rename-aside, `WinError 32` backup relocation, `SHA256SUMS.txt` alias support, sniper topology guard, and `smartscripts doctor` `ledger_files`.
- **`#5178`:** Added mathematical anti-shelfware BFS reachability gate and real-seam activation of Phase 27/28 engines.
- **`#5209`:** Added live OpenRouter `:floor` + hosted Jev cost/latency/hit-rate governor.

### Added & Fixed — Multi-Seat Real Creative Studio & Windows HDESK Control Plane
- **`#5177`:** Phase 29 real-studio 3x live polish and Chromium PolyHaven CC0 XTest download.
- **`#5199`:** Real multi-step Blender 3D scene composer.
- **`#5193`:** Real DAW original orchestral composer.
- **`#5201`:** Real 3-seat studio choreographer.
- **`#5211`:** Phase 31 live-proof runtime fixes for the 3-seat choreographer, Blender, and DAW drivers.
- **`#5185`:** Native Windows HDESK studio bridge and `WindowIsolationGuard`.
- **`#5202`:** Per-seat private Chrome profile isolation.
- **`#5182`:** Shared `jev-1.16.0` grounding cache and 256-seat live fabric 4-axis proof.
- **`#5180`:** Real-time watchable preview and multi-seat mission control feed.
- **`#5192`:** Cross-family adversarial anti-hollowing and visual/audio quality critic.

### Added — Autopilot Hub, Self-Healing CI, SmartScript v2 Pack Library & E2E Benchmarks
- **`#5181`:** Multi-repo self-healing playbooks and live Autopilot Hub wiring.
- **`#5200`:** Autonomous live self-healing CI and SmartScript v2 crystallization loop.
- **`#5210`:** Real-computer workflow SmartScript v2 pack library (`#5175`).
- **`#5184`:** Continuous E2E creative and engineering benchmark suite.

## [5.16.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering live real-seam S0 + S1 + S2 + SmartScripts activation across all hooks and control-plane seams (Epic `#5143`), real-container Docker creative studio and Canon Law 1 vision-motor grounding (Phase 29 4/4 `#5119`), Founder-grade showcase and fleet compounding (Phase 28 4/4 `#5091`), and Windows load-resilient hook canary and self-upgrade diagnostics (`#5158` / `#5156`).

### Added & Fixed — Real-Seam S0 + S1 + S2 + SmartScripts Live Activation (Epic `#5143`: `#5153`, `#5154`, `#5155`, `#5159`)
- **`#5153`:** Eliminated empty native `{}` hook short-circuit and wired live S0 Blood, Hosted `jev-1.16.0` S1, OpenRouter DeepSeek `:floor` S2, and SmartScript dispatch across `PreInvocation`, `PreToolUse`, and `PostToolUse`.
- **`#5154`:** Wired `tick_organ_wiring`, S2 `:floor` activator, SmartScripts, and `precut_hard_gate` into all 5 live control-plane seams.
- **`#5155`:** Closed the CLI-only shelfware loophole in `check_organ_wiring.py`.
- **`#5159` / `#5157`:** Updated `SmartScriptStore.list_skills()` to read live `.ops/smartscripts/<skill>/health.json` receipts.

### Added & Fixed — Real-Container Creative Studio & Vision-Motor Grounding (Phase 29 4/4 `#5119`: `#5148`, `#5139`, `#5152`, `#5150`)
- **`#5148`:** Fixed `JevVisualEffectVerifier` `jev-1.16.0` vision image payload and added `gh-jev-vision-probe` CLI.
- **`#5139`:** Shipped real isolated Docker creative studio images and anti-Tkinter health gate.
- **`#5152`:** Added Real-Blender and Real-Chromium Canon Law 1 XTest/uinput hardware-input driver.
- **`#5150`:** Added Real-DAW orchestral Canon Law 1 XTest/uinput driver and showcase pack.

### Added — Founder-Grade Showcase & Fleet Compounding (Phase 28 4/4 `#5091`: `#5149`)
- **`#5149`:** Shipped Founder-grade live creative and engineering showcase orchestrator, completing Phase 28 alongside fleet upgrade convergence (`#5137`), cross-project SmartScript v2 `$0`-hit transfer (`#5141`), and showcase airlock gate (`#5142`).

### Fixed — Windows Load-Resilient Hook Canary & Self-Upgrade Diagnostics (`#5158` / `#5156`)
- Raised stripped-PATH hook canary timeout floor to `min_timeout=20.0s` for heavy Windows multi-agent load and surfaced `stripped_path_canary_ok` and `nul_clean_ok` in `local_self_upgrade.py` rollback diagnostics.

## [5.15.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, delivering BSOD crash-safe atomic storage and post-BSOD self-heal, bulletproof downstream auto-upgrade and Autopilot Hub restoration (Epic `#5082`), Pure-Blood S0 hot-path engines (Phase 19 3/4), packaging purity and pre-cut release gates, real-container Docker creative studio (Phase 24 4/4 + live probe fix `#5115`), live compounding and federation (Phase 25 4/4 + Phase 26 4/4), and 200/250-seat multi-seat scale crucibles.

### Added & Fixed — BSOD Crash-Safe Atomic Storage & Post-BSOD Self-Heal (`#5022`, `#5033`, `#5045`)
- Crash-safe `os.fsync()` / `FlushFileBuffers` atomic writes, plugin NUL canary, `doctor --repair-nul`, Python and Blood `staleness_guard.blood` all-NUL self-heal, and Blood multi-file sibling symbol wiring checks.

### Fixed — Bulletproof Downstream Auto-Upgrade & Autopilot Hub Restoration (Epic `#5082`: `#5114`, `#5113`, `#5112`)
- **`#5114`:** Fixed native Autopilot Hub `use_native` `TypeError` crashes and added stale test-repo pruning.
- **`#5113`:** Eliminated active-shift auto-upgrade deadlocks and added stale repo lockfile sync.
- **`#5112`:** Shipped Windows GitHub upgrade parity, backup-outside-`plugins/` shadow-MCP eviction, and isolated `python -I -B` split-brain verification.

### Added — Pure-Blood S0 Hot-Path Engines (Phase 19 3/4: `#5051`, `#5061`, `#5062`)
- **`#5051`:** Pure-Blood S0 Bus Inbox & Card Dispatch Engine.
- **`#5061`:** Pure-Blood S0 Resident Autopilot Tick Loop & Crash-Safe Heartbeat IPC.
- **`#5062`:** Pure-Blood S0 `world_ring_shm` shared-memory world-state ring buffer.

### Added — Packaging Parity, Wheel Import Purity & Pre-Cut Release Gate (`#5068`, `#5048`, `#5104`, `#5036`)
- Clean-room wheel import purity bridge and CLI audit (`#5068`), zero-touch cross-OS external clean-room install and upgrade crucible (`#5048`), hard pre-cut release gate covering wheel purity, packaging parity, and NUL canary (`#5104`), and live zero-drift self-upgrade and rollback chaos crucible (`#5036`).

### Added — Multi-Seat Scale, Docker Creative Studio, Multimodal A/V Gates & Live Compounding (Phases 17–18, 20–26)
- **Multi-Seat Scale & Studio Composition:** 200/250-seat headroom-governed scaling and superlinear shared world-state fabric crucibles (`#5038`, `#5070`, `#5098`, `#5099`), 14.2us human-input yield and Desktop-1 focus-invariance crucible (`#5076`), universal app-agnostic generalization (`#5079`), watchable studio mosaic (`#5071`), and autonomous multi-seat studio composition plus multimodal A/V verification gates (`#5058`, `#5050`, `#5105`, `#5100`, `#5107`).
- **Docker Creative Studio (Phase 24 4/4 + Live Probe Fix):** Real-container Docker creative seat provisioner, browser+Blender hardware-input runner, Canon Law 1 DAW audio harness, live A/V showcase proof pack (`#5103`, `#5097`, `#5096`, `#5101`), and live Docker probe + XTest Tkinter DAW fix (`#5115`).
- **Live Compounding, Economics & Hygiene (Phase 25 4/4 & Phase 26 4/4):** Live S2 `:floor` cost-arbitrage activator and SHA-256 cache (`#5075`), sub-second doctor probes and PowerShell `-NoProfile` hardening (`#5073`), live HUD receipt telemetry (`#5078`), zero-shelfware activation sweeper (`#5102`), multi-tenant federation stress and compounding hub (`#5035`, `#5046`), anti-cement / anti-mock-tautology PR gate (`#5106`), Phase 25 completion (`#5108`), live multi-repo economics dashboard (`#5109`), and Phase 26 completion (`#5111`).
- **Wheel Import Purity & Phase 19 / Phase 23 Completion (`#5128`, `#5063`, `#5116`):** Eliminated all 14 unguarded top-level `from scripts.*` imports in `fractalpus/` for 100% clean isolated `python -I -B` wheel imports (`#5128` / `#5117`), shipped the Phase 19-4 Pure-Blood S0 SmartScript v2 runner (`#5063`, completing Phase 19 4/4 across 23 native Blood crates), and completed Phase 23-2 (`#5116`, completing Phase 23 4/4).

## [5.14.0] - 2026-12-30

Milestone minor release shipping under the zero-bypass Monotonic Ratchet Release Gate, completing five major epics — Phase 10 Autonomous S2 Routing & Clean-Room Onboarding (Epic `#4934`), Phase 11 Canonical `smartscript-depot v0.4.0` Unification (Epic `#4939`), Phase 13 Pure-Blood S0 Multi-Seat & Sub-2ms Hook Runtime (Epic `#4949`), Phase 15 Visual Landmark Graph & Multimodal Quality Gates (Epic `#4974`), and Phase 16 Closed-Loop Calibration, 20-Repo Scale & Packaging Parity (Epic `#4979`) — plus Phase 14 DAW Hardware-Input GUI Crucible (`#5014`) and zero-findings Organ Wiring across all 1,404 organs (`#4985` / `#5005`).

### Added — Phase 10: Autonomous S2 Routing, Auto-Heal & Clean-Room Onboarding (Epic `#4934` Complete)
- Autonomous S2 `:floor` routing activation, degraded-SmartScript auto-heal, `PreToolUse` worktree isolation guard, and clean-room 4-stack onboarding crucible (`#4984`).

### Added — Phase 11: Canonical `smartscript-depot v0.4.0` Single-Substrate Unification (Epic `#4939` Complete)
- Unified `smartscript-depot v0.4.0` adapter, bridge refresh, `depot-parity` CLI (`#4971`), PackRegistry + `StaticProofCertificateV1` delegation (`#4973`), cognitive algebra triad/auto-composer delegation (`#4972`), and cross-repo Vision-Motor end-to-end crucible (`#4970`).

### Added — Phase 13: Pure-Blood S0 Multi-Seat Fabric & Sub-2ms Hook Runtime (Epic `#4949` Complete)
- **`#4989`:** Pure-Blood S0 Multi-Seat Lease Broker.
- **`#4995`:** Lock-Free World-State Merkle Index (128-seat `avg_read_ms=2.6e-5`).
- **`#4988`:** Pure-Blood SmartScript WAL Motif Miner.
- **`#4987`:** Sub-2ms Native Hook Latency Crucible.

### Added — Phase 15: Visual Landmark Graph & Multimodal Quality Gates (Epic `#4974` Complete)
- **`#5002`:** Cross-Seat Visual Landmark Graph.
- **`#5008`:** Vision-Motor Skill Compiler to `smartscript-depot v0.4.0` Pack Publisher.
- **`#5016`:** Per-Process Audio Spectral Quality Gate.
- **`#5004`:** Video Render Frame-Coherence Gate.

### Added — Phase 16: Closed-Loop Calibration, 20-Repo Scale & Packaging Parity (Epic `#4979` Complete)
- **`#5006`:** Closed-Loop Bandit/Thompson Calibration Evaluator.
- **`#5003`:** Multi-Project Hub 20-Repo Scale Stress Crucible.
- **`#5010`:** Zero-Drift Release Packaging Parity Auditor.
- **`#5001`:** Automated Shift-Handoff Lossless Continuity Verifier.

### Added & Hardened — Phase 14 Hardware Crucible & Zero-Findings Organ Wiring
- **`#5014` (`#4956`):** Canon Law 1 Hardware-Input DAW GUI Crucible (Phase 14 1/4).
- **`#5005` (`#4985`):** Achieved `0` findings across all `1,404` organs in `scripts/check_organ_wiring.py --json`.

## [5.13.0] - 2026-12-30

Milestone minor release shipping under the new zero-bypass Monotonic Ratchet Release Gate, completing Phase 0 Anti-Hollowing & Constitutional Purity (Epic `#4838`), Phase 1 Zero-Touch Autonomic Composable SmartScripts Engine (Epic `#4824`), Hardware-Input Multi-Seat Ghost Hands (Epic `#4843`), Triad 3-System Composable Meta-Packs (Epic `#4815`), Default-ON Host Smoothness & Adaptive Autopilot (Epic `#4797`), and Telemetry / Review / Windows Upgrade Hardening (Epics `#4804`, `#4810`).

### Added — Phase 0: Anti-Hollowing, Loud Alarms & Monotonic Ratchet Gate (Epic `#4838` Complete)
- **`#4839` (`#4866`):** Per-file diff `ORGAN_WIRING_GATE` and Antigravity channel lint preventing unwired modules and channel regressions.
- **`#4840` (`#4872`, `#4887`):** Cured silent `degraded_organs` crashes (`gear_shifting`, `capability_discovery`), added cellular loud organ alarms, and shipped the fail-closed Monotonic Ratchet Release Gate with `utc` timestamp window support.
- **`#4841` (`#4873`):** Canon Law 1 constitutional lock and fail-closed hardware-input purity gate for Ghost Hands.
- **`#4842` (`#4869`):** Purged legacy shortcut drivers and `cul_*` scripts (`-11,050` lines) while verifying unbounded FPS hardware-input capture.

### Added — Phase 1: Zero-Touch Autonomic Composable SmartScripts Engine (Epic `#4824` Complete)
- **`#4825` (`#4861`):** Single canonical trajectory WAL and persistent reflex crystallization.
- **`#4826` (`#4870`):** Autonomic multi-repo SmartScript crystallizer subsystem in Autopilot.
- **`#4827` (`#4859`):** `PreInvocation` `smartscript_reflex` cell and `do_router` auto-compose.
- **`#4828` (`#4871`):** Zero-config end-user project bootstrap with sterile external-repo end-to-end proof.

### Added — Hardware-Input Multi-Seat Ghost Hands & Triad 3-System Meta-Packs (`#4843`, `#4815`)
- **`#4844`–`#4847` (`#4862`, `#4864`, `#4865`, `#4867`):** Empirical dual-plane hardware-input experiment matrix, multi-seat hardware seat broker + world-state fabric + real `bench.rs`, packed `jev-1.16.0` vision fan-out + multimodal S2 + A/V ring buffer + hardware motor nodes, and real heavy-app hardware-input crucible.
- **`#4816`–`#4819` (`#4833`, `#4834`, `#4835`, `#4837`):** Triad 3-system meta-composer engine, Fleet Engineering & Host-Ops triad packs, visual-cinema-critic / feedback-to-epics / shift-handoff triad packs, and `triad-demo` CLI auto-discovery with `S0->S1->S2` cascade proof.

### Fixed & Hardened — Host Smoothness, Telemetry, Peer Review & Windows Upgrades (`#4797`, `#4804`, `#4810`)
- **`#4798`–`#4801` (`#4830`, `#4831`, `#4832`, `#4836`):** Wired `HostSmoothnessGovernor` default-ON into `subprocess_utils` and `bus/launch`, adaptive Autopilot scheduler with job-object cleanup and bounded doctrine capture, default-ON native `.blood` SmartScript fast-path + live scorecard telemetry, and resilient Windows `wheel_sync` cleanup.
- **`#4805`–`#4809`, `#4886` (`#4821`, `#4822`, `#4823`, `#4829`, `#4888`):** Cured silent empty bus stdout, `WinError 5/32` resilient lockfile + `<1s` fast boot watchdog, linked-worktree sniper validation + Windows 32KB stdin prompt pipe, atomic Windows upgrade health checks, `channel_lint` hook-helper marker, and honest deferred-upgrade reporting.
- **`#4811`–`#4814` (`#4858`, `#4860`, `#4863`, `#4868`):** Hosted `s1_jev` response cache + `jev_chain_lock` + `s2b_swarm` reservation reconciliation, inline `--input K=V` SmartScript hints + auto-heal, native `$0` pre-tool anti-crawler & shared-cache guard, and auto-compiled peer-review antibodies pre-PR gate.

## [5.12.0] - 2026-12-30

Milestone minor release completing five major epics — Host-Smoothness OS Governor (Epic `#4778`), Full Pure-Blood (`.blood`) S0 Runtime Conversion (Epic `#4748`), Universal Hybrid Browser + Desktop Autonomy (Epic `#4714`), Multi-Project Stress Crucible (Epic `#4720`), and Zero-Babysitting Fleet Self-Healing (Epic `#4733`) — plus all 6/6 Blood-First Multi-Hundred-Agent Control Plane Core code PRs (Epic `#4741`).

### Added — Host-Smoothness OS Governor (Epic `#4778` Complete)
- **`#4779` (`#4794`):** Live OS CPU/RAM headroom admission gate and Win32 `BelowNormal` priority + Job-Object subprocess governor (`fractalpus host-governor`).
- **`#4780` (`#4793`):** Event-driven `AdaptiveScheduler` for Autopilot with `<2%` idle CPU guard.
- **`#4781` (`#4796`):** PowerShell `-NoProfile` helper and opt-in backed-up PowerShell profile fast-guard (`profile-guard`).
- **`#4782` (`#4792`):** Hard Anti-Desktop-1-Leak isolation guard using isolated `CreateDesktopW` HDESK and Job-Object window containment.

### Added — Full Pure-Blood (`.blood`) S0 Runtime Conversion (Epic `#4748` Complete)
- **`#4749` (`#4795`):** Pure-Blood compiled `smartscript.v2` DAG runtime (`<5 ms`) and fail-closed bridge.
- **`#4750` (`#4790`):** Pure-Blood pre-dispatch memory cone, scar, and pheromone indexer (`<1 ms`, `p50=0.81ms`).
- **`#4751` (`#4788`):** Pure-Blood unified multi-repo autopilot hub and pressure broker (`<5 ms`).
- **`#4752` (`#4785`):** Pure-Blood conversion coverage scorecard (`fractalpus blood status`) and regression gate (`40+` native crates).

### Added — Blood-First Multi-Hundred-Agent Control Plane Core (Epic `#4741` 6/6 Code PRs)
- **`#4746` (`#4774`):** Live shared multi-agent world-state fabric (`19,900x` fresher at 100 concurrent agents, zero collisions, zero focus steals).
- **`#4742` (`#4783`):** Blood-First S0 Universal App Capability & Bridge Discovery Registry (dynamically discovers `3,651` local apps).
- **`#4743` (`#4777`):** Parallel private Chrome CDP CC0 asset acquisition engine and SmartScript v2 pack.
- **`#4744` (`#4767`):** App-agnostic `StudioPipeline` DAG, SmartScript pack, and tests.
- **`#4745` (`#4773`):** One-command `fractalpus ghost-hands studio` CLI and `<10 ms` warm daemon benchmark (`0.1178ms` — `2,755x` speedup).
- **`#4747` (`#4776`):** Permanent Anti-Hollowing Constitution lock across PCP, Ghost Hands documentation, and tests.

### Added — Universal Hybrid Browser + Desktop Autonomy (Epic `#4714` Complete)
- **`#4715` (`#4789`):** Universal fast persistent `ghost-handsd` engine (`0.192 ms` warm RTT), `windows_live` discovery cure, isolated `CreateDesktopW` HDESK + Job-Object cleanup, and bounded `PrintWindow` capture.

### Added — Multi-Project Stress Crucible (`#4720`) & Zero-Babysitting Fleet Self-Healing (`#4733`)
- **`#4722` (`#4766`):** Live 3-repo simultaneous swarm stress crucible (`75.8 MiB` unified hub, `p50=4.99ms`).
- **`#4734` (`#4786`):** Autonomous `FleetSelfHealer` for cross-repo lock, daemon, and CI recovery.
- **`#4735` (`#4784`):** Live cross-project task handoff with Bucket-A airlock isolation.
- **`#4736` (`#4787`):** Fail-closed `ReleasePostVerifier` post-cut release self-verification watchdog.

## [v5.11.0] - 2026-12-30

Milestone minor release completing Default-ON Pure-Blood S0 & Live Federation (Epic `#4701` 4/4) and Compounding Self-Improvement & Live Telemetry (Epic `#4724` 3/3), alongside major advances in Universal Hybrid Browser + Desktop Autonomy (Epic `#4714` 3/4).

### Added — Wave 13: Default-ON Pure-Blood S0 & Live Federation (Epic `#4701` 4/4 Complete)
- **`#4702` (`#4738`):** Default-ON Pure-Blood S0 runtime cutover and 4-system live Cost ROI (`fractalpus cost`).
- **`#4703` (`#4739`):** Sub-50ms A/V + SmartScript v2 compiler, capability index, and replay pipeline.
- **`#4704` (`#4728`):** Live downstream multi-repo federation and auto-upgrade compounding crucible (`<60s`).
- **`#4705` (`#4740`):** Fail-closed behavioral-delta release gate in the release train.

### Added — Compounding Self-Improvement & Live Telemetry (Epic `#4724` 3/3 Complete)
- **`#4725` (`#4757`):** Live WAL trajectory auto-miner graduating repeated workflows into SmartScripts v2.
- **`#4726` (`#4755`):** Autonomic `reopen-radar` and epistemic scar feedback loop with wave compounding metrics.
- **`#4727` (`#4753`):** Live release-over-release compounding scorecard (`fractalpus scorecard`).

### Added — Universal Hybrid Browser + Desktop Autonomy (Epic `#4714` 3/4)
- **`#4716` (`#4754`):** Universal parallel private Chrome CDP runner (`ghost-hands`).
- **`#4717` (`#4758`):** Universal hybrid Browser + Desktop goal orchestrator and proof bundle CLI (`ghost-hands demo`).
- **`#4718` (`#4759`):** Universal multimodal visual and audio verification with drift self-healing crucible (`ghost-hands`).

## [v5.10.0] - 2026-12-30

Milestone minor release completing three major epics: Mega-Swarm Hardware Diet & Multi-Project Unlimited Fan-Out (Epic `#4695`), Ghost Hands Unleashed (Epic `#4600` 11/11), and Native Blood Core (Epic `#4610` 4/4).

### Added — Mega-Swarm Hardware Diet & Multi-Project Unlimited Fan-Out (Epic `#4695` Complete)
- **`#4696` (`#4710`):** PowerShell `-NoProfile -NonInteractive` across internal spawns (23x faster Windows shells: 7,222 ms -> 311 ms) and non-destructive `doctor --check env.powershell_profile`.
- **`#4697` (`#4709`):** Cross-project machine-wide RAM/CPU pressure broker (stdlib live OS free RAM + CPUs, dead-PID reclamation, zero invented caps) and automatic shared `CARGO_TARGET_DIR`.
- **`#4698` (`#4708`):** Auto-force ephemeral worktree cleanup in `retire-and-prune` and orphan watchdog (fail-closed on dirty tracked source edits).
- **`#4699` (`#4711`):** Sub-second Windows hot paths (`subpackage_wiring_coverage` 46x faster import / 73x faster 100 ms audit; `_check_compiled_code_guards` 3,760x faster 1.76 ms).
- **`#4700` (`#4712`):** Unified multi-repo single-process Autopilot hub (71.5 MB RSS for 3 repos instead of ~950 MB per repo).

### Added — Ghost Hands Unleashed (Epic `#4600` 11/11 Complete)
- **`#4625` (`#4707`):** Wave 12F active S2 SmartScripts v2 compiler, unified visual+motor DAG nodes, spatial-visual atlas, and heavy-app native drivers (Blender `bpy` beat-sync, DAW OSC/MIDI loopback 1.03 ms, multi-tab browser).

### Added — Native Blood Core (Epic `#4610` 4/4 Complete)
- **`#4612` (`#4713`):** Native Blood System-0 Autopilot Tick (`p50=23.52 ms`), completing the 4/4 native Blood core migration alongside bus/hooks/CLI.

### Fixed
- **`#4719`:** Restore `jev_s1` string-question compatibility with node-level `wire_type` in SmartScripts v2 DAG validation.

## [v5.9.6] - 2026-12-30

Patch release completing Epic `#4605` (Downstream DX, Mission Control, Economics & Federation) alongside Ghost Hands hybrid CDP + native OS workflows, live Windows named-pipe/SHM IPC, temporal A/V ring buffer, sub-2s Tier-B approval & PiP UX, Crucible regression leaderboard, 3-OS functional smoke suite, 24-cluster native Blood hook parity, and release-notes mention hygiene.

### Added — Ghost Hands & Computer Use
- **`#4602` (`#4693`):** Hybrid Browser CDP + Native OS SmartScripts workflows with Jev vision verification.
- **`#4624` (`#4691`):** Wave 12D live Windows named-pipe/SHM IPC, MCP `ghost_hands_act` fix, live PiP, CUL purge, and Proof P4 (8.85 ms).
- **`#4639` (`#4689`):** Temporal A/V ring buffer, WASAPI loopback ring (103 dB SNR), onset DSP, and 0.02 ms A/V sync Proofs P2/P5.
- **`#4603` (`#4686`):** Sub-2s Tier-B approval and watchable PiP UX.
- **`#4604` (`#4685`):** Crucible regression leaderboard and auto-healing selector migrator.
- **`#4601` (`#4688`):** Live 3-OS Ghost Hands functional smoke workflow and suite.

### Added — Downstream DX, Mission Control, Economics & Federation (Epic `#4605` Complete)
- **`#4614` (`#4692`):** 4-system adaptive cascade live telemetry and ROI accounting.
- **`#4606` (`#4681`):** Fail-closed SHA-256 verification, `safe_extract_zip`, and downstream auto-upgrade crucible.
- **`#4609` (`#4683`):** Plain-English `$0` Mission Control snapshot TUI and status dashboard v2.
- **`#4607` (`#4684`):** Consent-gated Bucket-A federation airlock and cross-repo SmartScript bridge.
- **`#4608` (`#4694`):** Under-60s clean-room onboarding crucible across Python, TypeScript, and Rust, aligned doctor timeouts, and warm init copy.

### Added — Native Core & Release Hygiene
- **`#4613` (`#4687`):** 24-cluster native Blood hook parity and live Win32 `<5ms` p50 latency receipt.
- **`#4682`:** Pre-tool-use GitHub mention guard and release-notes sanitizer blocking bare internal role handles.

## [v5.9.5] - 2026-12-30

Patch release delivering Ghost Hands 1,340+ Hz DXGI/WGC capture & 69,583 Hz overlapped IPC input, full-power packed `jev-1.16.0` visual metacognition & mass optical sieve, subscription-first ephemeral S2 SmartScript providers, unified hash-chained `jev_receipts.jsonl`, 51.5x faster `recover-intent` harvesters, and live config-driven `RoutingEconomy` candidate arms.

### Added
- **`#4623` (`#4667`):** Zero-copy DXGI dirty-tile capture (1,340.8 Hz 4K), WGC `CreateForWindow` per-HWND capture (Proof P1), WASAPI loopback, and Rust Felzenszwalb-Huttenlocher 2D EDT Hausdorff (`ghost-hands`).
- **`#4621` (`#4671`):** 69,583 Hz Ghost Hands overlapped named-pipe / SHM `input_batch`, persistent workers, and 14.2 µs hardware preemption (`ghost-hands`).
- **`#4638` (`#4665`):** Subscription-first ephemeral multimodal S2 providers (`antigravity_headless`, `codex_astra`, `custom_cli`, `openrouter_floor`) for SmartScripts.
- **`#4640` (`#4673`):** Full-power packed `jev-1.16.0` + `PG(2,2)`/`PG(2,3)` ECOC + Visual Metacognition + Mass Optical Sieve (`ghost-hands` / `visual-mass-sieve.smartscript.json`).

### Fixed
- **`#4670` (`#4672`):** Unified cross-process locking and SHA-256 hash-chaining across all `jev_receipts.jsonl` writers.
- **`#4668` (`#4674`):** 51.5x faster incremental mtime/size-indexed and parallel `recover-intent` Claude/Codex harvesters.
- **`#4669` (`#4675`):** Config-driven and level-filtered `RoutingEconomy` candidate arms (`applied=True` live).

## [v5.9.4] - 2026-12-30

Patch release completing 100% of Epic `#4592`: core org-loop starter SmartScripts, hands-free release-train asset verification & telemetry, `<50ms` `@cos` yield fast-path, and Crucible R2 fast/wheel-safe hardening.

### Added
- **`#4594` (`#4663`):** Add `v6.5.0` core org-loop starter SmartScripts and JIT noise creation gate.
- **`#4597` (`#4661`):** Add hands-free release-train asset verification, `<1s` no-op fast path, and `clean_micro_releases` telemetry.

### Fixed
- **`#4664`:** Add `<50ms` `@cos` yield fast-path and honest in-flight lease TTL in autopilot.
- **`#4660`:** Crucible R2 hardening — fast `arch-map`, honest fast `wiring_coverage`, and wheel-safe `neural_routing`.

## [v5.9.3] - 2026-12-30

Patch release curing downstream post-upgrade consent discovery & autopilot activation, adding native auto-worktree provisioning for `fractalpus bus launch-sniper`, and completing `schedule()` Python/Blood guard parity.

### Added
- **`#4654`:** Native auto-provisioned linked git worktrees for `fractalpus bus launch-sniper`.

### Fixed
- **P0 `#4656`:** Cure downstream post-upgrade consent discovery and autopilot activation.
- **`#4645`:** Ensure `schedule()` Python/Blood guard parity.

## [v5.9.2] - 2026-12-30

Patch release landing Wave 10B hardening, live `routing_economy` telemetry, zero-`scripts` wheel parity, and autopilot/watchdog/bus reliability cures.

### Added
- **`#4596` (`#4636`):** Live `routing_economy` cold-start state initialization and living organs telemetry in `fractalpus status`.

### Fixed
- **Wave 10B Epics (`#4589`, `#4590`, `#4591`):**
  - **`#4647` / `#4651` (`#4591`):** Harden SmartScripts publish locking, shadow staging, inherited rollback, PS 5.1 CLI, GC noise, UTF-16/0-byte synth, compat range, and `merge-closeout` `skip_local_pull`.
  - **`#4646` (B3B-10..14):** Enforce crucible isolation, candidate honesty, and real validators.
  - **`#4632` (B3B-15..16):** Sanitize credential-bearing origins and preserve repo opt-outs during onboarding.
  - **`#4642` (`#4599`):** Enforce fail-closed SHA-256 verification, rollback snapshot safety, and isolated canary probes in `fractalpus upgrade`.
- **Zero-`scripts` Wheel Fix (`#4616` / `#4641`):** Eliminate `scripts.*` imports in routing (removing `cascade_router_cell` `RuntimeWarning`) and fail-close the parity mirror.
- **Autopilot, Watchdog & Bus Reliability Cures:**
  - **`#4618` (`#4637`):** Add PID-reuse repo guard, OS lock mutex, stale-lease eviction, and worktree probe cache in autopilot.
  - **`#4619` (`#4649`):** Pin HEAD, refresh CI pre-merge, and harden `shifts/active` safety in merge-train and watchdog.
  - **`#4620` (`#4633`):** Fix bus `rotate` parser parity, `--no-retire`, `shifts/active` discovery, and L0 budget lookup (B2-15/16/17).
  - **`#4516` (`#4648`):** Fail honestly on malformed audio and non-object JSON in `podcast-tts`.
- **Onboarding, Fleet & Living Docs:**
  - **`#4506` (`#4644`):** Harden auto-consent flow against B1-01..04.
  - **`#4509` (`#4650`):** Enforce post-rollback fencing verification and preserve unrelated `failed_repos` in fleet.
  - **`#4598` (`#4635`):** Overhaul living `ROADMAP.md` generator with Gen-2 epics and remove file-count cutoff.

## [v5.9.1] - 2026-12-30

Patch release hardening `fractalpus doctor`, `local_self_upgrade`, and Ghost Hands Astra R2 P0/P1 safety walls.

### Fixed
- **`#4585` (`#4584`):** Fix `fractalpus doctor` `hooks.registration` false-positive on `hook_daemon.py` and cure `local_self_upgrade` post-receipt stall.
- **`#4622` (`#4586`):** Surface exact sub-step errors in `local_main_sync.py` and `upgrade_cmd.py` (eliminate silent `local_main: [failed]`).
- **`#4626` (`#4588`):** Fix Astra R2 P0 Hybrid Session `rmtree` data-loss bug and 5 P1 hardening fixes.
- **`#4627` (`#4587`):** Fix Astra R2 P0 Tier-B Policy & Approval safety walls and 3 P1 hardening fixes.

## [5.9.0] - 2026-12-29

3-OS Native Ghost Hands Binaries, Lean Nuclear Release Pipeline & Full `v6.0`–`v6.4` Autonomy Wave **Fractalpus v5.9.0**.

### Added & Changed
- **3-OS Native Ghost Hands Release Binaries (`#4420`):** Shipped native macOS (`arm64`, `fractalpus-ghost-hands-macos-arm64.tar.gz`) and Linux (`x86_64`, `fractalpus-ghost-hands-linux-x86_64.tar.gz`) Ghost Hands builds alongside Windows (`x86_64`, `.zip`), with SHA-256 verified artifact reuse, fail-closed `.tar.gz` extraction with executable-bit enforcement and path-traversal/link rejection, and honest SLSA v1 provenance receipts across all three operating systems.
- **Lean Nuclear Release Pipeline:** Preserved the fast, anti-ossification `.github/workflows/release.yml` (tag/SemVer check, fast security & leak scan, behavioral zero-dep wheel/sdist inspection, isolated-venv wheel install & doctor gate, 3-OS Ghost Hands + unified native Blood binaries, SHA256SUMS + SLSA provenance) while keeping heavy meta-audits in `nightly-audits.yml`.
- **Completed `v6.0`–`v6.4` Autonomy, Ghost Hands Gen-3 & Collective Intelligence Upgrades:** Includes cross-OS autopilot supervisor, pre-release parity mirror, hybrid browser+native Ghost Hands sessions, visual effect verifier, Tier B policy engine, benchmark crucible, selector migration, role-prompt BAI tournament, speculative execution cascade, zero-to-first-swarm onboarding wizard, and downstream transfer crucible.

## [5.8.2] - 2026-12-29

Clean-room release-gate cure & consolidated Gen-2 release **Fractalpus v5.8.2 — "POSIX Clean-Room PATH Cure, 5/5 Downstream Friction Cures, Native Blood S0 Bus, Strangler-Fig Phase 2 & 4-Layer `schedule()` Guard"**.

### Fixed, Added & Changed (Since v5.6.2 / v5.8.1)
- **Clean-Room `upgrade_case_detection` (`doctor_rc=1`) Root-Cause Cure (`scripts/clean_room_acceptance.py`, `#4561`):** Fixed `_isolated_venv_path()` stripping POSIX directories like `/usr/bin` that co-locate system `python3` with `git` (which caused `fractalpus doctor` on `upgrade_case` to fail with `git: not found in PATH` in `release.yml` Run `52665908842`). `_isolated_venv_path()` now prepends the isolated venv `bin`/`Scripts` first, strips all host `python*` and `fractalpus*` directories (preventing Windows `python_version_split_brain` AND shim shadowing), re-exposes missing essential OS tools (`git`, plus `which`/`sh`/`env` on POSIX) via `temp_root/clean_tools_bin`, applies `env=venv_path_env` across `unborn_main`/`existing_repo`/`upgrade_case`, preserves strict `doctor_rc == 0` enforcement, and prints `failing_checks=[...]` on any future doctor failure.
- **All 5/5 Downstream Production Friction Report Cures (`#4547`, `#4546`, `#4544`, `#4543`):** Shipped downstream CLI rough-edge fixes (`board`, `bus rebind`/`rotate`, `contradiction_scan`, `skill_config`), "Installed = Active" profile activation with boot dashboard, auto-memory ingest & human-first L0 (`#4546`), SmartScripts worktree hierarchy, adhoc default-ON, `worktree-forge` & cerebellum root publish (`#4544`), and external git worktree sniper edit support (`#4543`).
- **Native Blood S0 Bus & Sub-10ms AST-Disjoint Wave Shatter (`#4446`):** Shipped native Blood S0 bus state, Merkle provenance verification, and sub-10ms AST-disjoint wave shattering (`#4530`).
- **Strangler-Fig God-Files Phase 2 & Autopilot Safety (`#4476`, `#4545`):** Completed Strangler-Fig Phase 2 cellular decomposition (`#4555`) and hardened autopilot with fail-closed zero-CI-checks guard, `@cos` yield, GPU-safe eval, and bus-protected tidy (`#4558`).
- **4-Layer `schedule()` Guard & RED-Staleness Fix (`#4541`, `#4556`):** Closed the native `schedule()` hook bypass to hard-block agent polling timers (`#4553`), allowed `send_message` under RED staleness, and resolved external `ops_dir` shift card levels (`#4559`).
- **Full `v5.8.0` / `v5.8.1` Capabilities Included:** Auto-generated CLI command index in living docs (`sync_living_docs.py`), 418x CLI cold-start fastpath, Pure-Blood S0 hook cutover, continuous micro-release train, nightly RSI loop, cross-project epistemic federation, Ghost Hands 3-OS parity, Living MCP, 26 creative SmartScripts packaged in the wheel, and zero-shelfware wiring ratchet.

## [5.8.1] - 2026-12-29

Release-parity & living-docs root-cause cure **Fractalpus v5.8.1 — "Auto-Generated CLI Doc Parity, 418x CLI Cold-Start, Pure-Blood S0 Hooks, Continuous Micro-Release Train, Nightly RSI Loop & Epistemic Federation"**.

### Added, Changed & Fixed (Since v5.6.2 / v5.8.0)
- **Permanent `doc_missing_cli_command` Root-Cause Cure (`fractalpus/docs_sync/s0_facts.py`, `docs/LIVING_DOCS_MANIFEST.json`, `llms.txt`, `docs/AGENT-SETUP.md`):** Added the `cli_commands_index` autogen block to `scripts/sync_living_docs.py` (`--write` / `--check`) using the exact AST CLI discovery source of truth shared with `scripts/check_public_hygiene.py`, automatically keeping every registered `fractalpus <cmd>` subcommand synced across `llms.txt` and `docs/AGENT-SETUP.md`.
- **418x CLI Cold-Start Fastpath & Pure-Blood S0 Hook Cutover:** Shipped lazy CLI dispatch, Pure-Blood S0 hook cutover, and native Blood bus-shatter S0 acceleration.
- **Continuous Micro-Release Train, Nightly RSI Loop & Epistemic Federation:** Shipped autonomous continuous micro-release train (`fractalpus release-train`), nightly RSI loop (`fractalpus rsi-loop`), cross-project epistemic federation (`fractalpus federation`), Jev auto-tuner e-value (`fractalpus jev-tune`), Ghost Hands replay vault (`fractalpus replay-vault`), and zero-file-count semantic routing (`fractalpus routing`).
- **Zero-Shelfware `0/1172` Wiring Ratchet & Downstream Mega-Swarm Friction Fixes:** Enforced zero-shelfware organ wiring, installed=active profile activation, boot dashboard, auto-memory ingest, human-first L0, and downstream CLI polish.

## [5.8.0] - 2026-12-29

Major feature & release-gate milestone **Fractalpus v5.8.0 — "Ghost Hands Awakened (3-OS Parity), Living MCP, Smartscript-Depot & 26 Creative Packs, `$0` Mission Control & Cost Meter, Official `fractalpus-action`, Living RSI & Autonomous Roadmap Track-Layer"**.

### Added, Changed & Fixed (Since v5.7.2)
- **Clean-Room Release Gate Unblock (`fractalpus/live_probes.py`, `scripts/clean_room_acceptance.py`):** Fixed `organ.runtime_activation` in `fractalpus capabilities --verify-live` to pass `strict_wiring=True` on clean downstream repos (enforcing L1/L2/L3 + AST wiring without failing on 0 prior `.ops/` wave receipts), isolated `PATH` in `clean_room_acceptance.py` so host `fractalpus` shims never pollute clean-room `doctor` split-brain checks, and added instant `stderr` diagnostics on `--strict-release-gate` failures.
- **Ghost Hands Awakened & 3-OS Parity:** Full `windows_live` + macOS/Linux parity, `#unlimited` multi-desktop (`HDESK`/Xvfb/Spaces) fleet stress & AIMD backpressure, watchable mosaic PiP v2, spatial drift healer, universal app crucible, and trajectory-to-SmartScript distillation.
- **Living MCP & Smartscript-Depot Ecosystem v2:** Multi-IDE Living MCP installer with Resources/Prompts and `core8` profile, plus 26 creative composable SmartScripts across 6 domains packaged directly in the wheel.
- **`$0` Mission Control v2, Cost Meter & Fleet Coordinator:** Live cross-repo wave coordinator, fenced lease broker, chained CI, and real-time `$0` Mission Control cost/telemetry dashboard.
- **Official `fractalpus-action`, Strangler-Fig Decomposition, Living RSI & Autonomous Roadmap Track-Layer:** Shipped official GitHub Action integration, god-file cellular decomposition, verified RSI scars, auto-upgrade canary rollback, and autonomous roadmap track-layer with reopen radar.

## [5.7.2] - 2026-12-29

Forward-only release tag **Fractalpus v5.7.2** — updates the final two stale `cul` assertions in `fractalpus/downstream_transfer_gate.py` (`binary_installer_fail_closed_security` and `release_workflow_windows_binaries_parity`) to verify `build-ghost-hands-windows`, `fractalpus-ghost-hands-windows-x86_64.zip`, `ghost-hands-cli-windows-x86_64.exe`, and `ghost-handsd-windows-x86_64.exe` so the full `release.yml` pre-publish transfer gate passes end-to-end.

## [5.7.1] - 2026-12-29

Forward-only release tag **Fractalpus v5.7.1** — syncs all 9 newly shipped CLI subcommands (`commute`, `connect`, `cost`, `hands-record`, `hands-swarm`, `lease`, `new`, `replay-card`, `ui`) into `llms.txt` and `docs/AGENT-SETUP.md` so `CI=true` public hygiene passes with 0 findings, and ships the first live Ghost Hands `windows_live` & 3-OS native Blood parity release.

## [5.7.0] - 2026-12-29

Major feature release **Fractalpus v5.7.0 — "Ghost Hands Awakened, Sub-200ms CLI & Warm Hook Daemon, SmartScripts & `/podcast` Studio v2, Universal MCP & Gen-3 Scale"**.

### Added, Changed & Fixed (Since v5.6.2)
- **Ghost Hands Awakened (Epic `#4331`):** Full Ghost Hands rename (`/ghost-hands`, `fractalpus hands` / `ghost-hands`, CI legacy-name guard), live Python->Rust wire & `ghost-handsd` Job Object supervisor (banning fake `ok:True`), universal closed-loop `observe -> ground -> act -> verify` engine (`MenuHotkeyDiscovery`, `DeltaVerifier`, Jev Vision box-to-click), zero-focus-steal Watchable PiP live preview + Tier-B Take-Control/Resume, 5-seam autonomic activation + 6 MCP tools + zero-mock `fractalpus hands prove-live` (`LIVE_VERIFIED`), Trajectory Recorder & `$0` SmartScript Distiller (`#4340`), and `#unlimited` Multi-HDESK Watchable Mosaic + AIMD backpressure (`#4336`).
- **Speed, Ops & Diagnostics (Epic `#4332`):** Sub-200ms lazy CLI (`27.5ms` `bus --help`) + warm IPC hook daemon (`p50 1.12ms`), fast parallel `/recover-intent` with live Antigravity `USER_INPUT` schema, fail-closed `organ_activation_audit` + 5-key starter config, cross-OS hook parity + `fractalpus start` 60s wizard, and permanent empty-orphan `Untitled Conversation` reaper (`#4377`).
- **SmartScripts & `/podcast` Studio v2 (Epic `#4333`):** Typed port graph + declarative `uses`/`pipe`/`fanout` auto-composer, 26 creative composable SmartScripts across 6 domains (`creative`, `hands`, `detective`, `founder`, `redteam`, `life` — all packaged in the wheel) + 5 flagship composites, NL `smartscripts create`, hybrid S0+S1+S2 `DagExecutor`, `/podcast` Studio v2 (1..4 hosts, HTML5 `episode_player.html`, local RSS 2.0 `serve-feed`, `/btw` Decision Inbox).
- **Universal MCP & Gen-3 Scale (Epics `#4334` partial & `#4335`):** Universal Living MCP multi-IDE installer + Resources/Prompts + `core8` profile (`#4351`), Self-Healing 50-100 Agent Scale Ops + `fractalpus connect` (`#4342`), Multi-Repo `fractalpus fleet` + Resource Leases + `@fractalpus` PR Bot (`#4347`), Honest 24-Cluster FOOM Crucible + Two-Way Commute Voice Copilot (`#4350`).

## [5.6.2] - 2026-12-29

Forward-only release tag **Fractalpus v5.6.2** — regenerates living documentation (`llms.txt` and `docs/AGENT-SETUP.md`) with worktree `PYTHONPATH` so all 145 CLI commands (including `fractalpus catalog`, `fractalpus demo`, `fractalpus podcast`, and `fractalpus skill-config`) are in full parity with the packaged wheel (`#4307`).

## [5.6.1] - 2026-12-29

Forward-only release tag **Fractalpus v5.6.1** — includes the `llms.txt` `fractalpus demo` doc-sync fix from `#4330` and the full `v5.6.0` feature set (Flagship `/podcast` Studio Engine, Universal Durable Skill Preferences, Self-Discovering SmartScripts Library Hub, and P0/P1/P2 Hardening).

## [5.6.0] - 2026-12-29

Feature & ecosystem release **Fractalpus v5.6.0 — "Flagship `/podcast` Studio Engine, Universal Durable Skill Preferences, Self-Discovering SmartScripts Library Hub & P0/P1/P2 Hardening"**.

### Added, Changed & Fixed (Since v5.5.2)
- **Flagship `/podcast` Studio Engine (`fractalpus podcast`):** Multi-host podcast & voice memo studio powered by modular SmartScripts and pluggable Local/Cloud TTS providers (Kokoro, OS native, Gemini, OpenAI, ElevenLabs), plus `docs/guide/PODCAST-STUDIO.md`.
- **Universal Durable Skill Preferences & Interactive First-Run Onboarding:** Added `fractalpus skill-config` for durable per-skill preferences, interactive `ask_question` first-run onboarding across all 10 human `/` commands, and automated CLI-to-SKILL drift guard (`tests/test_skill_cli_drift_guard.py`).
- **Self-Discovering SmartScripts Library Hub (`fractalpus catalog`):** Added `fractalpus catalog` and 28 new executable SmartScripts across `dev/*`, `quality/*`, `media/*`, `polyglot/*`, and `swarm/*` (all packaged in the wheel under `smartscripts/packs/*`).
- **10-Second Interactive Tour & Launch Guides:** Added `fractalpus demo` CLI tour and `docs/guide/FIRST-5-MINUTES.md`.
- **P0/P1/P2 Hardening:** Shift-safe `auto-upgrade`, `ci_triage_v2` infra guard, autopilot hot-reload, Windows headless `CREATE_NO_WINDOW` migrations, Day-0 sealed `smartscripts doctor`, CLI/PowerShell 5.1 parity, and `#4049` Codex discovery.

## [5.5.2] - 2026-12-29

UX & onboarding release **Fractalpus v5.5.2 — "Human-Native README Overhaul, Animated Obsidian Hero Assets & `/fractalpus` L0 Bootstrap"**.

### Added, Changed & Fixed (Since v5.5.1)
- **Animated Obsidian Banner & Fractal Octopus Hero Artwork (#4293, PR #4297):** Shipped the logo-free animated obsidian banner (`assets/fractalpus-banner.svg`) with the exact Founder tagline alongside museum-grade fractal octopus hero artwork (`assets/fractalpus-hero.jpg`).
- **Human-Native + Agent-Native `README.md` & Onboarding UX Overhaul (#4294, PR #4299, #4296):** Rebuilt `README.md` with a two-column hero layout, 1-click Brownfield, Greenfield, Ultra-Aggro, Exorcism, and `/fractalpus` prompts, a ground-truth Autonomy Profiles table matching `fractalpus/commands/init_autonomy_picker.py`, coupling-based sniper fast-path docs, and deslopified living-docs renderers.
- **First-Class `/fractalpus` L0 Bootstrap Slash Command (#4295, PR #4298):** Added `skills/fractalpus/SKILL.md`, deslopified `plugin.json` with `/fractalpus` as the #1 suggested prompt, and improved zero-boilerplate `fractalpus bus launch-one --level L0` ergonomics.

## [5.5.1] - 2026-12-28

Polish & full-asset release **Fractalpus v5.5.1 — "Clean Human-Facing `/` Slash Commands, New `/status` Skill & 10/10 Strict-Wiring Release Gate"**.

### Added, Changed & Fixed (Since v5.5.0)
- **Clean Human-Facing `/` Slash Commands & New `/status` Skill (#4288, #4285):** Marked 19 agent-internal skills with `disable-slash-command: true` so they stay available to agents without cluttering the human `/` selector, leaving 8 clean plain-English human commands (`/init-org`, `/status`, `/upgrade`, `/setup-keys`, `/exorcise`, `/recover-intent`, `/smartscripts`, `/cul`), modernized all 7 existing human skill descriptions/docs, updated `plugin.json` `suggestedPrompts`, and added regression tests in `tests/test_human_slash_commands.py`.
- **10/10 Strict-Wiring Release Gate (#4287, #4286):** Removed the pruned `fractalpus/arena/singularity_arena.py` probe from `holdout_arena_shift_budgets.py` and deleted the unwired residual `fractalpus/cognition/` subpackage (`-1,588 LOC`), restoring `10/10` (`0` failing) on `fractalpus.organ_activation_audit --strict-wiring`.

## [5.5.0] - 2026-12-28

Lean architecture release **Fractalpus v5.5.0 — "The Great Pruning: -195k LOC Shelfware Removal, Zero `[STIGMERGY]` Spam, Thin `Smartscript-Depot` Bridge & Interactive `init` Autonomy Picker"**.

> **Full Pre-Pruning Archive:** Every pruned subsystem (`frontier/*`, `podcast/`, `bloodshot/`, `arena*`, `neuro_pbt/`, `evolution/`, `map_elites/`, `belief_dag/`, `context_membrane/`, `sovereign/`, `skills_mesh/`, `specialization/`, `graveyard_cells/`, `rsi_cockpit/`, pheromones/stigmergy, duplicated internal `smartscripts/`, and archived CLI commands) is preserved verbatim under git tag **`archive/frontier-2026-12-28`** (on `v5.4.7`).

### Added, Changed & Removed (Since v5.4.7)
- **Interactive Autonomy-Profile & Per-Feature Toggle Picker in `fractalpus init` (#4280, #4278):** Added `--autonomy {careful,balanced,high,ultra-aggro}` presets plus explicit per-feature CLI toggles (`--autopilot`/`--no-autopilot`, `--auto-upgrade`/`--no-auto-upgrade`, `--release-train`/`--no-release-train`, `--ghost-hands`/`--no-ghost-hands`, `--adhoc-mode {off,advisory,enforce}`) and interactive prompts with `-y`/`--yes` non-interactive defaults.
- **Thin `Smartscript-Depot` Bridge (#4281, #4277):** Pruned duplicated internal `smartscripts/` implementations and orphaned tests (`-22,287 LOC`), keeping a clean thin bridge over the standalone `smartscript-depot` package.
- **Zero `[STIGMERGY]` Hook Spam & Semi-Wired Shelfware Removal (#4282, #4277):** Completely removed `[STIGMERGY]` `PreInvocation` injection and deleted semi-wired shelfware subsystems (`-60,031 LOC`).
- **Isolated Shelfware, `podcast`, `bloodshot` & Dead CLI/Skills Pruning (#4283, #4277):** Deleted isolated frontier shelfware, `podcast/`, `bloodshot/`, dead CLI commands, and obsolete skills (`-112,779 LOC`), bringing total pruning across `#4281`–`#4283` to `310` files and `-195,097 LOC` (`3,104 -> 2,800` tracked files; `1,456,602 -> 1,271,432` Python LOC net).

## [5.4.7] - 2026-12-28

Stabilization release **Fractalpus v5.4.7 — "P0 Hook Safety, Bounded `code_graph.db`, Consumer Repo Hardening & Fast-Path CLI/Audit"**.

### Added, Changed & Fixed (Since v5.4.6)
- **P0 Hook Stability & Guard Hardening (#4273, #4269):** Added wall-clock and RSS memory watchdogs to `pre_tool_use_dispatcher.py`, stamped absolute Python paths into Antigravity `hooks.json` across both plugin and user-config schemas, normalized spillover `sniper_files`, expanded the `chief_of_staff` L1-EXEC allowlist, and eliminated `adhoc_interceptor` false positives.
- **P0 Bounded `code_graph.db` & Disk Guard Reaper (#4272, #4270):** Bounded `code_graph.db` growth in `scripts/repo_graph.py`, honored `.gitignore` exclusions during indexing, and wired automatic stale graph reaping into `fractalpus/disk_guard.py`.
- **P0 Autopilot Storm Guards, Standalone Repo Ergonomics & Windows Upgrade Hardening (#4274, #4271):** Added draft/billing/backpressure storm guards to `ci_triage_v2.py`, per-CID lock isolation in `heartbeat_cells/rotation.py`, cwd-first resolution in `comms/directory.py`, dynamic repo-root discovery in `perturbation_scoreboard_v2.py`, Windows `WinError 5` resilience in `upgrade_cell.py`, and dual-schema `hooks.json` stamping in `_install_helpers.py`.
- **Fast-Path CLI, Diff-Scoped Wiring Gate, `DagExecutor` & Projects Mailbox (#4260, #4262, #4263, #4264, #4265):** Lazily wired `ssdepot_v030_optimizer` into live `DagExecutor`, added zero-eager direct fast-path dispatch in `cli.py` for `board`/`autopilot`/`do`/`projects`, deferred heavy `importlib.metadata` imports in `doctor_caps_cell.py`, added `<250ms` diff-scoped `--changed-files`/`--subpackage` `UNIT_ONLY_UNWIRED` audit checks, and shipped `fractalpus projects mailbox` CLI subcommands.

## [5.4.6] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.6 — "26/26 Frontier Waves 1-4 Complete, Wave-4 #4081 Native Hook Cutover 3/3, Wave-5 V3 & V4 3/3 Complete & 97/97 Strict-Wiring"**.

### Added, Changed & Fixed (Since v5.4.5)
- **26/26 Frontier Waves 1-4 100% Complete (#4224, #4225, #4234, #4246, #4250, #4249):**
  - **Wave-4A 5/5 Complete (#4224):** `fractalpus frontier-specialize` (`/unhollow` + `/specialize` forge, synergy wave injector, and Astra scar ingestor).
  - **Wave-4B 5/5 Complete (#4225, #4234, #4246, #4250, #4249):** `fractalpus frontier-belief-revision` (semantic belief revision, TTL auto-retraction, atomic rollback, and zombie-belief PR gate), `fractalpus frontier-bitemporal` (bi-temporal causal memory 8192-char PPR, joint-sufficiency packer, and airgapped local private council seats), `fractalpus frontier-compute-abi` (SovereignKernelABI benchmark-gated dual-native compute substrate), `fractalpus frontier-hypersquad` (HyperSquad AIMD, 4-rung crystallizer, SpecialistLiaisons, and RepoSandboxJail), and `fractalpus frontier-work-market` (Anti-Fractalpus #1396 flat work-market and typed-effect replay parity).
- **Wave-4 `#4081` 3/3 Complete, 97/97 Strict-Wiring & P0 Hooks Auto-Sync Fix (#4213, #4228, #4245, #4259):** Pure `blood test` CI fast-path, atomic PATH installer wired into `fractalpus upgrade` (`97/97` `organ_activation_audit --strict-wiring`), final 3/3 direct `<5ms` `fractalpus-native` hook cutover across `hooks.json` and `.codex/hooks.json`, and pure-stdlib `hooks.json` absolute-Python stamping + upgrade-lock yield in `SessionStart` auto-sync.
- **Wave-5 V3 3/3 Complete (#4219, #4236):** Wired Track Q Blood S0 `skip_dirs` & `hygiene_fast` into Python hot paths (`47.11x` `build_symbol_graph` speedup) and migrated all 28 remaining subprocess calls in `fractalpus/commands` & `fractalpus/doctor_cells` to headless Windows `CREATE_NO_WINDOW`.
- **Wave-5 V4 3/3 Complete (#4232, #4233, #4235, #4248):** Bounded 20s wall-clock deadline + parallel log fetch in `ci_triage_v2.py`, PEP 562 lazy imports in `bus_cells/_deps.py` & `_shared.py` (`~100x` faster cold import with full re-export parity), and bidirectional signed Cross-Project Sovereign Mailbox on `GeniusCapsuleV1`.

## [5.4.5] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.5 — "16/16 Frontier Waves 1-3, Wave-4A Frontier (1-4), Wave-3/3B Core Complete, Wave-5 V1 3/3 & S0 Release Sanitizer"**.

### Added, Changed & Fixed (Since v5.4.4)
- **16/16 Frontier Waves 1-3 Complete (#4195, #4198):** `fractalpus frontier-reopen-wisdom` (R1: 840x speedup on `reopen-ideas scan` 17m -> 1.2s + Graveyard Wisdom Pipeline) and `fractalpus frontier-acd` (F9: ACD & Leakage-Free Alice/Bob Skill Forge).
- **Frontier Wave-4A Organs 1-4 (#4205, #4212, #4215, #4223):** `fractalpus frontier-cognition` (Rev66 Cognition Mesh), `fractalpus frontier-faculty` (Autonomous Faculty Formation), `fractalpus frontier-consequential` (SS-31 Intervention-Aware Learning), and `fractalpus frontier-jevception` (Autonomic Jev 1.16 Pack Optimizer).
- **Wave-3 & Wave-3B Core 100% Complete (#4158, #4196, #4206, #4218):** Track N `#4054` (`fractalpus studio` + `fractalpus replay` E-Graph/Merkle/CaMeL IFC), Wave-3B `#4084` FINAL 3/3 (Consent-First Day-0 & Standing Consent Airgap), Track Q 0.171ms stripped-PATH Blood locator polish, and Wave-4 `#4081/#4200` Native Parity Oracle.
- **Wave-5 V1 3/3 Complete & V3 Velocity (#4214, #4216, #4221, #4222):** Downstream `blind-council --include-astra` fix, Proprioception live telemetry cure, 5-seam autonomic organ activation, and 20.25x faster `bus retire` (22.36s -> 1.10s).
- **Permanent S0 Release-Notes & Changelog Sanitizer (#4202):** Fail-closed guard against bare handle mentions and ASCII control characters across `CHANGELOG.md` and release workflows.

## [5.4.4] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.4 — "All 5 Frontier Pillars F1-F5, Wave-2/3 Frontier F7/F8/F10/R3 & Track O 2/2 Complete"**.

### Added, Changed & Fixed (Since v5.4.3)
- **Frontier Pillars F1, F2, F3 Complete (#4039, #4051, #4026, #4041):**
  - **F1 (`fractalpus frontier-conformal-voi`):** Online Conformal Risk Control (ACI + GRAPA E-Process) and Active-Inference VOI Designer.
  - **F2 (`fractalpus frontier-evolution`):** CVT-MAP-Elites (CMA-ME/MAE), DGM Stepping-Stone Lineage, and Cross-Family Pareto Arena.
  - **F3 (`fractalpus frontier-pcc`):** Proof-Carrying SmartScript Compiler, Zero-TOCTOU Verifier, and `patch_tournament` wiring.
- **Wave-2 & Wave-3 Frontier Organs (#4140, #4146, #4149, #4153):**
  - **F7 (`fractalpus frontier-causal-credit`):** Pearl do-calculus causal intervention engine and counterfactual Shapley credit attribution.
  - **F8 (`fractalpus frontier-bai`):** Anytime-Valid E-Value Best-Arm Identification (BAI) router.
  - **F10 (`fractalpus frontier-quorum`):** Correlated conformal quorum fusion and budgeted multi-horizon VOI planner.
  - **R3 (`fractalpus frontier-blind-witness`):** Cryptographic blind-witness quarantine, AST expectation diff, and anti-mock-tautology gate.
- **Core Track O 2/2, Track P-2 P0 Cure & Track C-2 Velocity (#4147, #4150, #4154, #4156):**
  - **Track O 2/2 (#4147, `fractalpus autopilot-watchdog`):** Autopilot immortality, Win32 Job-Escape cascade, and expired-lease eviction.
  - **Track P-2 P0 Cure (#4156):** Fail-closed `doctor_cmd.py` timeout handling running all 43 real checks live.
  - **Track C-2 (#4150, #4154):** O(1) `supervisor/cards.py` (4.19ms across 2,100 cards, 0 globs) and fail-closed `--fast-spawn` guard with `127.0.0.1` `CreateConversation` fallback.

## [5.4.3] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.3 — "Track K 4/4, Wave-2 Core 4/4, Sub-2s Doctor & Release-Parity Lock"**.

### Added, Changed & Fixed (Since v5.4.2)
- **Track K 4/4 Complete (#4008, #4023, #4025, Closes #3926):** Diff-scoped 4-check PR `Fast gate` + `<5s` `verify/slice`, external PR parity, 1-hop snipers, dynamic role discovery, Kill #5 stripped-PATH hook canary (`5/5` + `17/17` `hooks.registration`), and Kill #6 monotonic `@l0` fencing.
- **Wave-2 Core 4/4 Complete (#3920, #3921, #3922, #3999):**
  - **Track B-4 6/6 (#4003, #4010, #4014, #4037):** Strangler-Fig collapse of `adhoc_interceptor`, `dag_executor`, `base`/`mixins`/`constitution_kernel`, and `cone_context` onto `smartscript-depot` (`-2,890` net LOC).
  - **Track C-1 (#4033):** O(1) `fast-retire` & `127.0.0.1` keep-alive RPC (Founder D5 PASS, `p95 = 2.48s < 3.0s`).
  - **Track L-1 3/3 (#4035):** Blood S0 native production cutover (`do-route` & `merkle-fresh`, 100% green across Linux, macOS, and Windows).
  - **Track S Live `<3s` Hunter (#4141):** Live `full_antigravity_local` scanner budget cured (`2932.94ms`).
- **Wave-3 Core Velocity (#4143, #4144, #4148, #4151, #4152):** Sub-2s bounded concurrent `fractalpus doctor`, sub-1s `scandir`/overlapped I/O `fractalpus status`, Track O stuck-swarm rescue & zombie auto-archive, fleet-wide `127.0.0.1` keep-alive `cs_transport_cell.py` pool (`p50 = 1.35ms`), and push-first `send_message` PCP contracts.
- **Sterile Wheel & Release Workflow Hardening (#4142, #4155):** Removed stale `_DELEGATED_HOOK_SCRIPTS` import in `fractalpus/doctor.py` (restoring sterile `wheel_smoke_gate` `fractalpus doctor --json`), scoped `doc_missing_cli_command` in `scripts/check_public_hygiene.py` to CLI-index docs (`llms.txt`, `docs/AGENT-SETUP.md`), and documented `fractalpus nozzle` in `docs/AGENT-SETUP.md`.

## [5.4.2] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.2 — "Multi-Project L0, Living MCP Singularity & Live 50-Spawn RPC Bench"**.

### Added, Changed & Fixed (Since v5.4.1)
- **First-Class Multi-Project Antigravity L0 Orchestrator (#4004, Closes #3934):** Added `fractalpus/projects/` (discovery, bootstrap, launcher, transfer) and `fractalpus projects` CLI organ.
- **Living MCP `fractalpus_do` Singularity (#4002, Closes #3959):** Unified `fractalpus_do` with dynamic Gen-3 organ discovery (`fractalpus/mcp_server/gen3_organs/*`) and unmocked stdio JSON-RPC verification.
- **Live 50-Spawn Antigravity RPC Benchmark (#4001, Closes #3948):** Added scripts/bench_fast_spawn_live_rpc_50.py for honest 50-spawn zero-leak baseline measurement.
- **Full Release Parity & Living Docs Sync:** Synced pyproject.toml, plugin.json, CHANGELOG.md, README.md, llms.txt, and docs/* with check_release_parity.py --dry-run verified green.

## [5.4.1] - 2026-12-28

Continuous micro-release **Fractalpus v5.4.1 — "Cellular Autopilot, Stage 1 Waterjet & Speculative CLI"**.

### Added, Changed & Fixed (Since v5.4.0)
- **Cellular Autopilot Ticks (#3984, Closes #3950):** Wired `fractalpus/autopilot/ticks/` (`cerebellum_tick`, `rsi_cockpit_tick`, `speculative_tick`) into `daemon_supervisor.py`.
- **Stage 1 Advisory Waterjet & Demotion Ratchet (#3985, Closes #3954):** Advanced `fractalpus/do_cells/stage_controller.py` to Stage 1 advisory waterjet rollout with atomic demotion ratchet.
- **Cellular Speculative CLI Organ (#3996, Closes #3952):** Added `fractalpus speculative` cellular CLI organ (`fractalpus/commands/speculative_cmd.py`).

## [5.4.0] - 2026-12-28

Minor release **Fractalpus v5.4.0 — "Inline-6 -> V16: Getting the Sand Out"**.

### Added, Changed & Fixed (Since v5.3.7)
- **Fast 1-Job PR CI & Hygiene Parity (`#3836`, `#3864`, `#3894`, `#3896`, `#3899`):** Single-job PR CI, wheel smoke with bundled `smartscripts/packs`, lazy catalog loading, `borax_stub_audit = 0`, and full living-docs/hygiene parity.
- **Gen-3 Bus Fast-Spawn & Self-Cleaning Leases (`#3887`, `#3875`, `#3890`):** Added persistent local bus `fast-spawn` pool, self-cleaning lease cascade lifecycle with atomic shift-card archival, and single-pass `scandir` `orphan_reaper` perf upgrade.
- **Gen-3 SmartScript Nozzles & `fractalpus_do` MCP (`#3866`, `#3881`, `#3886`, `#3882`, `#3867`):** Shipped `board-batch`, `blind-council`, `verify/slice` + cellular `fractalpus nozzle` CLI, 5 safety/stage `do_cells`, and stage-gated `fractalpus_do` MCP facade.
- **Native Blood S0 Guards & `bloodshot` (`#3891`, `#3731`):** Added native Blood S0 `do_kernel` + `merkle_freshness` guards (`<5ms`) and native Blood `bloodshot` CLI (`unsafe_free: true`, Blood `0.0.23`).
- **Upstream `smartscript-depot`, Constitution & Autopilot Cures (`#3806`, `#3807`, `#3808`, `#3828`, `#3837`, `#3846`, `#3856`, `#3889`, `#3897`):** Integrated upstream `smartscript-depot v0.1.0`, unified `dag_executor` (`-1,117 LOC`), slimmed `constitution_kernel` (`662->160 LOC`), enshrined the 12-line Core SmartScripts Mantra, cured autopilot timeouts/thread pileup, added 5m `release_stall_probe`, V16 live crucible bench, `delta_auditor`, and `compounding_index`.
- **Synced Living Docs & Version Bump:** Bumped `pyproject.toml` and `plugin.json` from `5.3.7` -> `5.4.0` and regenerated all living docs via `sync_living_docs.py --write`.

## [5.3.7] - 2026-12-28

Immutable append-only SemVer patch release **Fractalpus v5.3.7 — "Downstream Unblock, Gen-2 Living Docs & Autonomic Release Parity"**.

### Added, Changed & Fixed (Since v5.3.2)
- **P0 Downstream Auto-Gate Unblock (`#3668-A` `#3674`, `#3668-B` `#3672`):** Made Codex/Astra, pre-PR receipt, and plan-contract gates opt-in for downstream repos, with graceful Astra skip when `codex` is not installed. Removed temporary `.ops/plan_contract_override.json`.
- **P4-A Gen-2 README & Living Docs SSOT (`#3611` `#3689`):** Updated repository README and living-doc headers/references to Gen-2 architecture and current CLI/role/skill counts.
- **P0 Daemon & Release-Train Hardening (`#3615` `#3671`, `#3694`):** Added daemon lock eviction and hardened `pr_eval_worktrees` teardown retry and stale reaper.
- **W1-A/C/E/I Gen-2 Autonomic Organs & Fast PR CI (`#3622` `#3691`, `#3670` `#3690`, `#3685`):** Landed live FOOM wave gauntlet/scorecard/scoreboard publisher (`#3308`/`#3317`), Jev 7-Noul parser fix (`#3656` `#3669`), Auditor Turbo pruned `os.walk` (`#3660` `#3666`), merge-closeout `expected_head_sha` fix (`#3650` `#3673`), and dynamic artifact root / uncapped Jev defaults (`#3651` `#3652`).
- **Synced Living Docs & Version Bump:** Bumped `plugin.json` and `pyproject.toml` from `5.3.2` -> `5.3.7` (previous `v5.3.4`–`v5.3.6` tags did not carry the bump on `main`) and regenerated all living docs via `sync_living_docs.py --write`.

## [5.3.2] - 2026-12-28

Immutable append-only SemVer patch release **Fractalpus v5.3.2 — "The Autonomic Brain, Zero-Shadow Specialization & Runtime Wiring"**.

> **Release Note:** Tags `v5.3.0` and `v5.3.1` never published GitHub Releases (`v5.3.0` hit living-docs drift; `v5.3.1` hit `organ_activation_audit --strict-wiring` on unwired `benchmarks` & `oracle_cells`). **`v5.3.2` is the first published `v5.3.x` release**, consolidating all Rev-76..83 upgrades plus real runtime wiring of `benchmarks` & `oracle_cells`, `W1-B`, Downstream Auto-Upgrade, `truth-check`, and `handoff-capsule`.

### Added, Changed & Fixed (Since v5.3.1)
- **Active Runtime Wiring for `benchmarks` & `oracle_cells` (`sleep_engine`):** Wired `fractalpus.oracle_cells.counterfactual_integrity_cell` (fail-closed `scar-1b7282b02121` timed-out audit gate + zero-inference mutant tournament) and `fractalpus.benchmarks.blood_control_crates_parity` (static Blood control-plane crate hazard & parity readiness audit) into `fractalpus/consolidation/sleep_engine_cells/sleep_orchestrator.py` (`WIRED_IN_DEFAULT_LOOP: 84/84`, `UNIT_ONLY_UNWIRED: 0`).
- **Rev 83 Downstream Auto-Upgrade, `W1-B`, `truth-check` & `handoff-capsule`:** Consolidated latest `main` merges including downstream auto-upgrade subsystem, `W1-B` live pilot harness, `truth-check`, and cross-repo `GeniusCapsuleV1` `handoff-capsule` packager & CLI.
- **Synced Living Docs & Release Parity:** Regenerated all living documentation headers, badges, wheel URLs, module metrics, and CLI command tables for `v5.3.2` (`check_release_parity.py --dry-run` 100% green).

## [5.3.1] - 2026-12-28

Immutable append-only SemVer patch release **Fractalpus v5.3.1 — "The Autonomic Brain, Zero-Shadow Specialization & Full-Organism Uncorking"**.

> **Release Note:** Tag `v5.3.0` never published a GitHub Release due to concurrent `Core Python Modules` (`960 -> 962`) living-docs drift during the PR `#3517` merge window. **`v5.3.1` is the first published `v5.3.x` release**, consolidating all `v5.3.0` Rev-76..82 upgrades plus latest `main` merges (`SW-04`, `W0-03`, and synced living docs).

### Added & Synced (Since v5.3.0)
- **Synced Living Docs & Release Parity:** Regenerated all living documentation headers, badges, wheel URLs, module metrics, and CLI command tables for `v5.3.1` (`check_release_parity.py --dry-run` 100% green).

## [5.3.0] - 2026-12-28

Minor release **Fractalpus v5.3.0 — "The Autonomic Brain, Zero-Shadow Specialization & Full-Organism Uncorking"**.

### Added, Changed & Fixed (Since v5.2.0)
- **Rev 82 Autonomic Brain & Forced Metacognition (`#3394`, `#3347`, `#3419`, `#3420`):** Forced Metacognition Gravity-Well Engine, Autonomic SmartScript Hunter & in-the-moment Composition Reflex (`/hunt-smartscripts`, `/compose-now`), background autonomic organ wiring (`reopen_radar`, `blind_witness`, `faculty_formation`, `smartscripts_hunter` in `autopilot/daemon_supervisor.py`), AmbitionMaxxing Planner Council & pure-stdlib `PlanContractV1` verifier.
- **Rev 80 Lean Helium-First Defaults & 4-Tier Pre-Compaction Shift Rotation (`#3137`, `#3087`, `#3263`):** Permanent `gemini-4-neon-xhigh` L0 + Helium-first lean gearing, autonomic 4-tier pre-compaction shift rotation, Antigravity urgent-inbox rescue, universal OpenRouter `sort="price"` `:floor` routing with persistent hook cache & zero artificial caps, and legacy SQLite cap purge.
- **Rev 79 Vision Un-Hollowing & Downstream Pilot Skills (`#3397`, `#3348`, `#3134`, `#3135`, `#3140`, `#3413`, `#3398`, `#3399`):** `/recover-intent` brownfield prompt archaeology & wave execution, universal consent-first disabled-organ discovery, holistic Fractalpus-native upgrades across all core skills, unified Portal/SmartScript/GhostHands stack, native Blood control-plane unification & parity honesty, and GeniusCapsule & CognitiveTriad live escalation.
- **Rev 77 Operation Into the Light & Specialist Evolution (`#3071`, `#3080`, `#3081`, `#3133`, `#3416`):** Abolished `SHADOW_EVAL` purgatory and hardcoded `shadow_mode=True` bandits, shipped first-class specialist roles & squad chemistry, lean persistent specialist deltas, additive role Hats, and independent-uplift anti-LARP gate.
- **Rev 76 Standing Authority, Quality & Evaluation Rigor (`#3069`, `#3063`, `#3084`, `#3412`, `#3417`, `#3254`, `#3260`, `#3309`, `#3303`, `#3247`, `#3249`, `#3400`, `#3402`, `#3136`):** Code-enforced `StandingAuthorityEnvelope`, fail-closed `DeliverableQAGate`, 4-System Semantic Sandbag Inquisitor, SS-09..SS-11 perturbation CI gate, SS-31 intervention-aware credit, autonomous faculty formation, blind-witness fault attribution, consumer-specific `ContextMembraneReceiptV1`, sub-3m self-assimilation reflex, Native Blood Counterfactual Constitution, all-PR trusted-base CI guard, and doc placeholder leak gate.
- **Hardware, Capsules, Blood & Living Docs (`#3054`, `#3055`, `#3046`, `#3047`, `#3050`, `#3051`, `#3058`, `#3079`, `#3082`, `#3396`, `#3418`, `#3415`):** RTX 4070 Ada CUDA TTS Turbo, signed `GeniusCapsuleV1`, cross-OS multi-Python GPU discovery, native Blood typed-effect schema coercion & PR-gate cures, `rubric_self_optimizer` Strangler-Fig split, and synced living docs.

## [5.2.0] - 2026-12-27

Minor release **Fractalpus v5.2.0 — "Apple Silicon Native, Bulletproof Hooks & Wave N+5/N+6 Autonomy"**.

> **Release Note:** Tags `v5.1.0` and `v5.1.1` never published GitHub Releases (concurrent CLI subcommand merges drifted `check_public_hygiene.py`). **`v5.2.0` is the first published post-`v5.0.0` release**, consolidating all cumulative `v5.0.0 -> v5.2.0` upgrades under a single verified release.

### Why Upgrade to v5.2.0
- **Apple Silicon macOS Kokoro TTS Discovery (`PR #3045` / `#3035`):** Discovers `mlx_audio`, PyTorch MPS, ONNX, Homebrew / miniforge / `uv` Python environments, and `espeak-ng` on `PATH` cleanly on Apple Silicon macOS.
- **Strict `hooks.json` Protojson & Pre-Compaction Shift Rotation Cure (`PR #3043` / `#3034`):** Enforces strict Antigravity protojson schema compliance across `hooks.json` and dispatchers so safety guards and pre-compaction shift rotation stay reliably active.
- **Live-LLM 2-Stage `#368-v2` `Gen_4` FOOM Runner & `<=4KB` Slim-Membrane Bus (`PR #3038` / `#3028`):** Ships the live 2-stage `#368-v2` `Gen_4` FOOM runner and active `<=4KB` slim-membrane bus pipeline.
- **4-Rung Taste-the-Sauce Crystallizer & Jev `1.16` Semantic Boundary Portal Compiler (`PR #3049` / `#3040`):** Ships `WN6-04` autonomic crystallization and Jev `1.16.0` semantic boundary portal compilation.
- **Wave N+5 Pillar-4 Autophagy & SmartScripts Bench (`PR #3027`, `PR #3036`):** Ships `fractalpus prompt-audit` Pillar-4-safe autophagy & prompt-retirement auditor (`PR #3027`) and `fractalpus smartscript-bench` `SCAR_CONTRACT` mutant checker & native-vs-Python parity bench (`PR #3036`).

### Added, Changed & Fixed (Since v5.1.1)
- **Apple Silicon Kokoro TTS Discovery (`PR #3045` `d76afeb0`, `#3035`):** Added Apple Silicon macOS discovery for `mlx_audio`, PyTorch MPS, ONNX, Homebrew/miniforge/`uv` environments, and `espeak-ng`.
- **Strict Protojson `hooks.json` Cure (`PR #3043` `33542164`, `#3034`):** Enforced strict Antigravity protojson schema compliance across `hooks.json` and dispatchers.
- **Gen_4 `#368-v2` Runner & `<=4KB` Slim Membrane (`PR #3038` `78d5fa3a`, `#3028`):** Wired the live 2-stage `#368-v2` `Gen_4` FOOM runner and active `<=4KB` slim-membrane bus pipeline.
- **4-Rung Taste-the-Sauce Crystallizer & Jev `1.16` Portal Compiler (`PR #3049` `32850ac7`, `#3040`):** Shipped `WN6-04` autonomic crystallization and Jev `1.16.0` semantic boundary portal compilation.
- **`smartscript-bench` & `prompt-audit` CLI Portals (`PR #3036` `4aa8e881`, `PR #3027` `8b4610c5`):** Added `fractalpus smartscript-bench` (`SCAR_CONTRACT` mutant checker & native-vs-Python parity bench) and `fractalpus prompt-audit` (Pillar-4-safe autophagy & prompt-retirement auditor).
- **Living Docs & Release Parity Sync:** Regenerated all living documentation headers, badges, wheel URLs, and command tables for `v5.2.0`.

## [5.1.1] - 2026-12-27

Immutable append-only SemVer patch release **Fractalpus v5.1.1 — "Downstream Velocity, Honest Holdout & Autonomous Fleet"**.

> **Release Note:** Tag `v5.1.0` never published a GitHub Release due to concurrent `cli=113->115` living-docs drift. **`v5.1.1` is the first published `v5.1.x` release**, consolidating all `v5.1.0` features plus Wave N+5 `#3025`, `#3030`, `#3031`, `#3032` (`cli=117`: `autopilot-verify`, `daemon-watchdog`, `smartscript-compile`, `wire-mesh`).

### Added & Synced (Since v5.1.0)
- **Wave N+5 Native Supervisor, Trace-to-SmartScript & Wire-Mesh Portal (`PR #3025` `4a23493c`, `PR #3030` `af2d039e`, `PR #3031` `5a78c006`, `PR #3032` `262b2161`):** Ships `fractalpus smartscript-compile` trace-to-hybrid-smartscript compiler (`#2119`), `fractalpus autopilot-verify` sovereign autopilot RPC/CLI health bridge & workspace parity verifier (`#2544`), `fractalpus wire-mesh` native Blood `#1396` market router & modality budget portal (`#2538`), and `fractalpus daemon-watchdog` native breakaway daemon launcher, 60s hook watchdog & disk-pressure reaper (`#2542`).
- **Living Docs & Release Parity Sync (`cli=117`):** Regenerated all living documentation headers, badges, wheel URLs, and command tables for `v5.1.1` (`117` top-level CLI commands).

## [5.1.0] - 2026-12-27

Minor release **Fractalpus v5.1.0 — "Downstream Velocity, Honest Holdout & Autonomous Fleet"**.

### Why Upgrade to v5.1.0
- **Zero-Friction Downstream Key Setup, `keys set --both` & `v5.1.0` Capability Playbook (`PR #3026`, `PR #3015`):** Fixes `fractalpus keys verify --provider jev` `HTTP 404` (verifying against `/v1/models` + `/v1/systemone`), adds `fractalpus keys set --both`, elevates OpenRouter (`deepseek/deepseek-v4.1-flash-1214`) + Jev (`jev-1.16.0`) to HIGHLY RECOMMENDED during Day-0 onboarding, and ships an auto-generated capability playbook with one-time keys nudge (`#3003`, `#3004`).
- **First-Class `'Orchestrator (Carbon)'` L0 Routing, Clean `v*` Tags & Headless Windows Hygiene (`PR #3006`, `PR #3005`, `PR #3008`, `PR #3013`):** Adds first-class `'Orchestrator (Carbon)'` (`Orchestrator · Carbon High`) L0 routing with lossless auto-rotation preservation (`#2999`), excludes `v*` tags from `ci.yml` push triggers + adds a pure-Python `ffmpeg -> Python` podcast mastering fallback (`#3000`), ships a Windows headless spawn helper & AST console popup auditor (`#2564`), and cures background disk/CPU hemorrhage via hotloop write coalescing, incremental memoization & ephemeral DB relocation (`#2511`).
- **12-Lane Wave N+2 Self-Improving Autonomy Stack (100% Complete):**
  - **Semantic AST 3-Way Auto-Merger (`PR #2985`) & Louvain Auto-Strangler / Amdahl Decomposer (`PR #2993`):** Automatic symbol-level 3-way merging (`#2081`) plus graph community-cut refactoring (`#2154`, `#2083`) and privacy-safe living SVG & Pareto charts (`PR #3018`).
  - **Shift-Left `verify-falsify` & Astra-to-Graveyard Antibody Compiler (`PR #2994`), Conformal PID v2 / e-BH Wave FDR (`PR #2988`), Speculative ToT Coding Race (`PR #2991`) & PGS `TDD_THEATER -> PBT` Rewriter (`PR #2992`).**
  - **Self-Evolving Jev Rubric Optimizer (`PR #2995`), Shadow Holdout Ring & Z3 Fixed-Point Verifier (`PR #2996`), `SS-09..SS-11` Legible Net Scoreboard (`PR #2990`, `#3002`), & ShinkaEvolve AST/WL Novelty Filter + UCB1 Bandit (`PR #3012`).**
  - **Letta Sleep-Time Briefings, FadeMem Decay & MemoRAG (`PR #2989`), `<500ms` Lossless Handoff Capsule Compressor (`PR #3017`), & Cross-Platform Ghost Hands (Linux/macOS + GTA1 Grounding + ScreenSpot-Pro/OSWorld e-Value Gate — `PR #2986`, `#3014`, `#3020`).**
- **Wave N+3/N+4 Coordination, Work-Market & Crucible Upgrades:** Ships flat event-sourced `#1396` work-market & HEAD-SHA merge-train portal (`PR #3022`, `PR #3024` `<550 LOC` `board_cells` split + isolated-wheel fallback `#3023`), event-driven `ci_release_watcher` & RED-zone staleness scanner (`PR #3021`), typed-effect WAL motif miner & 5-stack SmartScripts parity (`PR #3019`), SALE `<=150`-token strategy-bid & DALA VCG strategic silence (`PR #3007`), verifier Brier calibration & Dual-Blade scope scorer (`PR #3009`), CoAgent MTPO conflict-repair & MELD 5-outcome `.ops` sync (`PR #3010`), FeatureBench & SWE-Lancer economic scorer (`PR #3011`), and Slim `<=4KB` C5 Arrival Context + `bon-mav` Tournament & Sealed `#368-v2` Crucible (`PR #3016`).
- **Honest Single Blind 12-Cluster `#368` Live Holdout Dossier (`PR #2997`):** Publishes the sealed, run-once confirmatory holdout receipt (`benchmarks/rev56_foom_crucible/receipts/v500_holdout_live_receipt.json`, `docs/FOOM_RECEIPT.md`, `docs/foom_scorecard.html`) with zero retuning and full scientific honesty (`verdict: "FALSIFIED"` on primary `B-A` contrast: `A=5/12`, `B=6/12`, `C=5/12`, `D=8/12` transplanted, `E=9/12` Best-of-N).

### Added, Changed & Fixed (Since v5.0.0)
*(33 merged PRs since `v5.0.0`)*
- **Downstream P0 Upgrades, Onboarding Playbook & Release Polish (`PR #3005` `ba85a3aa`, `PR #3006` `6e9d21c0`, `PR #3008` `ea2eb165`, `PR #3013` `4110927`, `PR #3015` `f88ea0ba`, `PR #3024` `ad50027c`, `PR #3026` `521bdd6d`):** Fixed `fractalpus keys verify --provider jev` `HTTP 404` + added `keys set --both` & OpenRouter/Jev onboarding (`#3003`), shipped `v5.1.0` capability playbook (`#3004`), split `board_cells` `<550 LOC` + isolated wheel fallback (`#3023`), added first-class `'Orchestrator (Carbon)'` L0 routing (`#2999`), excluded `v*` tags from `ci.yml` + added pure-Python podcast mastering fallback (`#3000`), shipped Windows headless spawn helper & AST console popup auditor (`#2564`), and cured background disk/CPU hemorrhage (`#2511`).
- **Wave N+2 Autonomy, Verification, Memory & Grounding (12/12 Lanes — `PR #2985` `978e7f66`, `PR #2986` `d5fda874`, `PR #2988` `9c2496d5`, `PR #2989` `a8df648a`, `PR #2990` `99d32ec6`, `PR #2991` `996df2f0`, `PR #2992` `deba08ce`, `PR #2993` `5cc2dec5`, `PR #2994` `43e1c7c4`, `PR #2995` `9e64b832`, `PR #2996` `9354121a`, `PR #3002` `cea7fc2d`, `PR #3012` `f3791c33`):** Shipped Semantic AST 3-Way Auto-Merger, Louvain Auto-Strangler / Amdahl Decomposer, Shift-Left `verify-falsify` & Astra-to-Graveyard Antibody Compiler, Conformal PID v2 / e-BH Wave FDR, Speculative ToT Coding Race, PGS `TDD_THEATER -> PBT` Rewriter, Self-Evolving Jev Rubric Optimizer, Shadow Holdout Ring & Z3 Fixed-Point Verifier, `SS-09..SS-11` Legible Net Scoreboard, ShinkaEvolve AST/WL Novelty Filter + UCB1 Bandit, Letta Sleep-Time Briefings / FadeMem / MemoRAG, and Cross-Platform Ghost Hands.
- **Wave N+3/N+4 Coordination, Work-Market, Cross-Platform CUL, Handoff & Crucible Gen-4 (`PR #3007` `58274beb`, `PR #3009` `1b9e2646`, `PR #3010` `34b9445f`, `PR #3011` `cfa32327`, `PR #3014` `6ae3de3b`, `PR #3016` `b3435beb`, `PR #3017` `82b69530`, `PR #3018` `6d482006`, `PR #3019` `0781f41a`, `PR #3020` `98e551e7`, `PR #3021` `10e130ac`, `PR #3022` `bc513e5a`):** Shipped flat event-sourced `#1396` work-market & HEAD-SHA merge-train portal, event-driven `ci_release_watcher` & RED-zone staleness scanner, typed-effect WAL motif miner & 5-stack SmartScripts parity, SALE `<=150`-token strategy-bid & DALA VCG strategic silence, verifier Brier calibration & Dual-Blade scope scorer, CoAgent MTPO conflict-repair & MELD 5-outcome `.ops` sync, FeatureBench & SWE-Lancer economic scorer, `<500ms` Lossless Handoff Capsule Compressor, privacy-safe living SVG & Pareto charts, GTA1 Grounding + ScreenSpot-Pro/OSWorld e-Value Gate, and Slim `<=4KB` C5 Arrival Context + `bon-mav` Tournament & Sealed `#368-v2` Crucible.
- **Confirmatory 12-Cluster Blind `#368` Holdout Dossier (`PR #2997` `0966616f`):** Published the sealed, run-once confirmatory holdout receipt (`verdict: "FALSIFIED"` on primary `B-A` contrast, zero retuning).

## [5.0.0] - 2026-12-27

Major release **Fractalpus v5.0.0 — "Sovereign Yin-Yang Native-First"**.

### Why Upgrade to v5.0.0
- **`<5ms` Direct Native Blood Hooks & Zero-Import CLI Hot-Path:** Cuts over `hooks.json` directly to native Blood (`<5ms` execution, `#2718` `json_secure.blood` linked-worktree CWD parity, 3-Layer Anti-Brick Shield — `PR #2744`), adds an autonomic anti-bypass PreToolUse organ guard (`PR #2977`, `#2979`), and routes core CLI hot paths through the zero-import native Blood portal (`cli_native_portal.py`, plus `doctor.py` decomposed from `3,234 -> 162 LOC` across 14 cells with S0 composting — `PR #2745`).
- **`20/20` 3-OS Static `fractalpus-native` Binary + `-NativeOnly` Zero-Python Install Option:** Ships SHA-256-verified static native Blood (`v0.0.23`) binaries across Windows, Linux, and macOS spanning all `20/20` crates with native-first `-NativeOnly` install paths in `install.ps1` / `install.sh`, `scripts/verify_v500_sovereign_parity.py` (`PR #2741`, `#2826`), 5 native subcrate typed-effect proofs (`PR #2808`), and permanent live-release activation with monotonic anti-downgrade & zero-stale-version gates (`PR #2822`).
- **Sovereign Yin-Yang C-ABI/JSON Portal (`Blood S0` + `Jev 1.16 S1` + `DeepSeek V4.1-1214 S2` + `Agentic L0–L4`):** Unites the deterministic Blood S0 substrate (`sovereign_portal.blood`) with calibrated Jev `1.16.0` S1 probability gates (`PR #2821` 9-jaggedness armor), default-ON OpenRouter DeepSeek `V4.1-1214` S2 lifecycle wiring (`PR #2978`, `#2741`), `SovereignKernelABI v1` Mojo workspace & ctypes bridge (`PR #2815`), and the 1,000-Way AIMD `HyperSquadRunner` with uncapped zero-spoon budgets (`PR #2811`).
- **Pre-Registered 24-Cluster `#368` Live-LLM 5-Arm FOOM Crucible & Stage 5 Blind Transfer Proof:** Publishes full live-LLM experimental receipts (`docs/FOOM_RECEIPT.md` & interactive `docs/foom_scorecard.html`, `PR #2746`) achieving **`Gen_3` `10/12 = 83.3%`** (`e(B-A) = 28.20 >= 20`, 12-Cluster Holdout sealed and untouched), alongside the Stage 5 Blind Unfamiliar-Mission *"Pottery Cooperative Crate Exchange"* 2-Wave 4-Arm Crucible (`PR #2753`).
- **4-Rung Autonomic Crystallizer, Proof-Carrying `GeniusCapsuleV1` & Fail-Closed Anti-Slop Humanizer/Podcast v2:** Ships the 4-Rung Autonomic Crystallizer (Jev-1.16 Taste-the-Sauce, Blood/Mojo transpilers, differential oracle & strangler deleter — `PR #2953`), executable proof-carrying `GeniusCapsuleV1` & non-saturating 3-Arena league (`PR #2950`), escrowed OSS bounty scout/solver (`PR #2935`), and the Fail-Closed Anti-Slop Humanizer, Multi-Voice Podcast Engine & Longform Portal (`PR #2982`, `#2817`).
- **End-to-End `DecisionEffectV1` 2-Event Telemetry, Cellular Strangler & Zero Invented Caps:** Wires `DecisionContractV1`/`DecisionEffectV1` 2-event telemetry and removes static worker/VOI/radar caps across the entire organism (`WN1-01..12`, `AP07–AP12`, `MG01–MG16`), decomposes the Top-9 Blood/Python/Rust monolith hubs (`PR #2797`, lifting live `fractalpus architect scan` parallelism from `45/100` to `52/100` and reducing estimated serial fraction from `0.534` to `0.471` across `2,469` files), and ships TTL-fenced resource leases (`PR #2798`), push-first cross-lane milestone barriers (`PR #2799`), typed SHA-256 schema contracts (`PR #2800`), multimodal Visual/Audio QA gates & federated C5 Arrival Tablets (`PR #2823`), and permanent pre-compaction shift rotation (`PR #2824`).

### Added, Changed & Fixed (Since v4.1.0)
*(71 merged PRs since `v4.1.0`)*
- **v5.0.0 Sovereign Yin-Yang Native-First Core, Hooks Cutover, CLI Portal & Monolith Strangler (`PR #2741` `86f47c90`, `PR #2744` `e04d4ee2`, `PR #2745` `b4a4d2ef`, `PR #2797` `05291358`, `PR #2808` `6737786f`, `PR #2815` `70f434bf`, `PR #2822` `40359907`, `PR #2826` `facc03a9`):** Cut over `hooks.json` to `<5ms` direct native Blood hooks (`json_secure.blood` linked-worktree CWD parity), shipped zero-import `cli_native_portal.py` + `doctor.py` 14-cell decomposition (`3,234 -> 162 LOC`), decomposed Top-9 Blood/Python/Rust monolith hubs (live `fractalpus architect scan` parallelism `45/100 -> 52/100`, serial fraction `0.534 -> 0.471` across `2,469` files), added `SovereignKernelABI v1` Mojo workspace & ctypes bridge, 5 native subcrate typed-effect proofs, `-NativeOnly` installers, `scripts/verify_v500_sovereign_parity.py`, and monotonic anti-downgrade live-release gates.
- **FOOM Crucible `#368` Receipt & Stage 5 Blind Transfer Proof (`PR #2746` `a5ef06c7`, `PR #2753` `d615ab2d`):** Published full 24-cluster `#368` Live-LLM 5-Arm FOOM Crucible receipts (`docs/FOOM_RECEIPT.md`, `docs/foom_scorecard.html`, `Gen_3` `10/12 = 83.3%`, `e(B-A) = 28.20 >= 20`, 12-cluster holdout sealed) and the Stage 5 Blind Unfamiliar-Mission *"Pottery Cooperative Crate Exchange"* 2-Wave 4-Arm Crucible.
- **Rev 71 Ouroboros (`OURO-02/04/05/07/08A/08B` — `PR #2935` `dadbf1bc`, `PR #2943` `bb6aa291`, `PR #2950` `5eb99a7b`, `PR #2953` `90b127e3`, `PR #2960` `a4470c56`, `PR #2977` `12cb2039`, `PR #2978` `f7929fb5`, `PR #2979` `50739ccb`, `PR #2980` `0c3ac247`, `PR #2982` `a9e1a99a`):** Shipped the 4-Rung Autonomic Crystallizer, executable proof-carrying `GeniusCapsuleV1` & 3-Arena league, escrowed OSS bounty scout/solver, Fail-Closed Anti-Slop Humanizer & Multi-Voice Podcast Engine v2, default-ON DeepSeek `V4.1-1214` S2 lifecycle wiring, and autonomic anti-bypass PreToolUse organ guard.
- **Rev 70 Integration Blitz (`MG01–MG16` — `PR #2798` `ee429e45`, `PR #2799` `659a086c`, `PR #2800` `ba0ac0c6`, `PR #2801` `552dcc55`, `PR #2803` `a53e93bf`, `PR #2804` `d4b64991`, `PR #2809` `8936b552`, `PR #2810` `11bf5f15`, `PR #2811` `4d074b34`, `PR #2812` `dbfde395`, `PR #2813` `debf962a`, `PR #2814` `a06d4249`, `PR #2817` `a1cf0b6e`, `PR #2818` `8a4b1e7a`, `PR #2820` `9239bc57`, `PR #2821` `798b449f`, `PR #2823` `7aff4244`, `PR #2824` `6cf6745b`, `PR #2845` `a7482aa6`, `PR #2890` `6ae63399`, `PR #2965` `1e6f8fa5`):** Shipped 1,000-Way AIMD `HyperSquadRunner` with uncapped zero-spoon budgets, Phase-4 AST Merge Train, TTL-fenced resource leases, push-first cross-lane milestone barriers, typed SHA-256 schema contracts, multimodal Visual/Audio QA gates, federated C5 Arrival Tablets, Jev `1.16.0` 9-jaggedness armor, Sovereign Humanizer Documentary, and permanent pre-compaction shift rotation.
- **Organism-Wide `DecisionEffectV1` 2-Event Telemetry, Zero-Cap Consumers & CI/Ledger Hardening (`WN1-01..12`, `AP07–AP12` — `PR #2884` `e0804a6e`, `PR #2885` `ee9fb6fa`, `PR #2886` `34fbafd8`, `PR #2887` `6c6fb670`, `PR #2888` `78dd9499`, `PR #2892` `e1001682`, `PR #2916` `a7c4c97f`, `PR #2917` `03c56e07`, `PR #2923` `0ccb1356`, `PR #2924` `bb94a1cd`, `PR #2926` `dca199d7`, `PR #2929` `5cf036a7`, `PR #2930` `b2078304`, `PR #2932` `f5a79e00`, `PR #2934` `89da17c1`, `PR #2936` `df301698`, `PR #2940` `58218bfa`, `PR #2941` `9eb1ef6a`, `PR #2948` `a86ca4f8`, `PR #2949` `ab6227c7`, `PR #2952` `9e3c37c4`, `PR #2956` `c1f7de51`, `PR #2957` `5ed6493e`, `PR #2958` `17d68963`, `PR #2961` `dc9c6f90`, `PR #2970` `ad40da87`, `PR #2971` `02b24cc1`, `PR #2976` `e5fafcd2`, `PR #2981` `123f9e90`, `PR #2983` `b0d87816`):** Wired `DecisionContractV1`/`DecisionEffectV1` 2-event telemetry across the organism, removed static worker/VOI/radar caps, and hardened CI and ledger parity.

## [4.1.0] - 2026-12-27

Major release **Fractalpus v4.1.0 — "The Legible Net & Zero-Touch Sovereign Organism"**.

### Why Upgrade to v4.1.0
- **`20/20` Native Blood Crates Across Windows, Linux & macOS:** Ships a prebuilt, SHA-256-verified unified `fractalpus-native` binary backed by 100% zero-Python 3-OS Blood Native CI (`PR #2560`, `#2716`), expanding the native Blood core to **`20/20` crates** (`architect`, `autopilot`, `board_ship`, `bus_comms`, `cli`, `hooks`, `humanizer`, `intel`, `kernel`, `lifecycle`, `mcp`, `memory`, `octopus_brain`, `oracle_rsi`, `podcast`, `quality_gates`, `smartscripts`, `sys_ffi`, `wire_mesh`, plus workspace core — `PR #2671`, `#2738`) with dynamic `workspace.blood` release verification, default-ON hot-path cutover (`PR #2623`), native Blood bus/ConnectRPC (`PR #2576`), native autopilot daemons (`PR #2632`), native PPR memory cones & stigmergic hooks (`PR #2666`), `18x` faster `blood_bench` workspace test dedup (`PR #2735`), and fail-closed pure-Python fallback.
- **Yin-Yang 4-System Cognitive Stack (`Blood S0` + `Jev 1.16 S1` + `DeepSeek V4.1-1214 S2` + `Agentic L0–L4`):** Composes deterministic Blood S0 verification, calibrated Jev `1.16.0` S1 probability gates (`fractalpus jev-craft`, `PR #2687`), embedded OpenRouter DeepSeek `V4.1-1214` S2 reasoning (`BudgetLedger`, `CognitiveTriad`, native Blood `intel` crate + `<=50`-LOC Python bridge, semantic log spooler & L0–L4 context synthesizer, `PR #2677`/`#2678`/`#2738`), and unified `setup-keys` + OpenRouter auto-routing (`PR #2691`) — including the 3-gear `/gh-portal` GitHub Epics organ (`PR #2689`).
- **Auto-Composer `smartscript.v2` ("Thinking With Portals"):** Recursively composes deterministic commands, Jev S1 gates, Blood verifiers, and `embedded_s2` reasoning nodes into graduated `smartscript.v2` DAGs (`PR #2688`, `#2681`) with hard `--input K=V` substitution (`PR #2646`), semantic JIT parameterization, `overwrite=True` fleet parity (`PR #2739`), and `6/6` self-healing fleet packs (`PR #2625`, `#2660`).
- **Ephemeral Micro-Minds, Squads & Sovereign Humanizer/Podcast Organs:** Launches short-lived micro-minds and multi-process squads via portable harness adapters (`PR #2707`, with Mojo C-ABI blueprint), paired with the standalone Sovereign Investigative Humanizer (`PR #2706`, `#2670`), persistent `communication_profile` humanizer hook & joint-sufficiency context membrane (`PR #2742`), and GPU-accelerated Kokoro podcast renderer (`PR #2670`, `#2671`, `#2715`).
- **7 Laws of `THE_LEGIBLE_NET` & 7-Noul Perturbation Gate:** Enforces universal consequential-intelligence perturbation testing, a 7-Noul flattening realm & clock-entropy firewall (`PR #2705`), blind witness grading, 7-noul faculty formation & specialist liaison (`PR #2719`), conformal risk-adaptive proof ladders (`PR #2663`), and 1-pass Astra-to-Arrival-Tablet immune compilation (`PR #2662`).
- **Unified Sleep Brain & Honest Causal Accounting:** Consolidates cross-wave learning through the `S4-1` Unified Sleep Brain & `THE_LEGIBLE_NET` semantic correction loop (`PR #2720`), 4-gate `DecisionContractV1`/`EffectV1` & causal blame attribution (`PR #2648`, `#2661`), wire-mesh calibrated bandit routing (`PR #2645`), Strangler-Fig decomposition of 7 hot hubs (`PR #2736`), and reversal of inactivity-as-compost (`PR #2634`).
- **Zero-Touch Day-0 Habitation & Universal Upgrade Healer:** Delivers zero-touch Day-0 habitation with a cellular `session_start` split (`PR #2721`), `<10ms` SessionStart hydration & hereditary PCP (`PR #2646`, `#2708`), relocated plugin state + hook liveness canary (`PR #2713`), universal `v3.5–v4.0.0` split-brain upgrade healer (`PR #2647`), `--local-main` self-upgrade (`PR #2629`), linked-worktree Blood `[PR-VERIFY-GATE]` (`PR #2739`), Rev-60 1-pass-per-PR Astra alignment (`PR #2734`), and lazy CLI startup + batch `bus retire --cids` (`PR #2621`).
- **Axis-C Crucible v2 & Fail-Closed Wiring Gates:** Verifies clean downstream consumer onboarding end-to-end with Axis-C Crucible v2 (`PR #2721`), fail-closed Must-Be-Wired CI gates (`PR #2618`), honest Blood MCP parity + anti-`TDD_THEATER` oracle (`PR #2650`, `#2659`), and parallelized CI critical paths (`PR #2712`, `#2716`).

### Added, Changed & Fixed (Since v4.0.0)
- **Native Blood Core (`20/20` Crates), Zero-Python 3-OS CI & Hot-Path Cutover (`PR #2560` `7357160e`, `PR #2576` `a3c9df34`, `PR #2623` `d8f4dfbd`, `PR #2632` `8ea0e819`, `PR #2666` `8452e410`, `PR #2671` `8641115c`, `PR #2716` `c78cae61`, `PR #2735` `9b2e2983`, `PR #2738` `925cc597`):** Expanded `fractalpus-native` to `20/20` crates with 100% zero-Python 3-OS CI, default-ON hot-path cutover, native Blood bus/ConnectRPC, native autopilot daemons, native PPR memory cones & stigmergic hooks, `18x` faster `blood_bench` dedup, and dynamic `workspace.blood` release verification.
- **Yin-Yang 4-System Stack (`S0/S1/S2/L0–L4`), `/gh-portal` & Keys Setup (`PR #2670` `67d23aee`, `PR #2677` `0867aa31`, `PR #2678` `e09a4cbd`, `PR #2687` `4de99ced`, `PR #2689` `9d9d1e73`, `PR #2691` `ed2266a6`):** Added calibrated Jev `1.16.0` S1 (`fractalpus jev-craft`), embedded OpenRouter DeepSeek `V4.1-1214` S2 reasoning (`BudgetLedger`, `CognitiveTriad`, native Blood `intel` crate + `<=50`-LOC Python bridge), 3-gear `/gh-portal` GitHub Epics organ, and unified `setup-keys` with OpenRouter auto-routing.
- **Auto-Composer `smartscript.v2`, Hybrid S2 DAGs & Self-Healing Fleet (`PR #2625` `a938b50d`, `PR #2646` `e2ee5a46`, `PR #2660` `1e057655`, `PR #2681` `8c32c0ba`, `PR #2688` `61342696`, `PR #2739` `16349e87`):** Shipped recursive Auto-Composer `smartscript.v2` DAGs with hard `--input K=V` substitution, `embedded_s2` nodes, `overwrite=True` fleet parity, and `6/6` self-healing fleet packs.
- **Ephemeral Micro-Minds, Squads, Sovereign Humanizer & Kokoro Podcast (`PR #2706` `5433e368`, `PR #2707` `0df3c65d`, `PR #2715` `3729d428`, `PR #2742` `0a10de12`):** Launched ephemeral micro-minds and multi-process squads via portable harness adapters, standalone Sovereign Investigative Humanizer, persistent `communication_profile` hook & joint-sufficiency context membrane, and GPU-accelerated Kokoro podcast renderer.
- **`THE_LEGIBLE_NET`, 7-Noul Perturbation Gate, Unified Sleep Brain & Immune Compiler (`PR #2634` `9d912bc3`, `PR #2648` `10ee185f`, `PR #2661` `dc228096`, `PR #2662` `b43d05ac`, `PR #2663` `0ae516e4`, `PR #2705` `26eb0736`, `PR #2719` `2e7e297e`, `PR #2720` `e923f7b1`):** Enforced 7 Laws of `THE_LEGIBLE_NET`, 7-Noul perturbation gate & clock-entropy firewall, 7-noul faculty formation & specialist liaison, `S4-1` Unified Sleep Brain, 4-gate `DecisionContractV1`/`EffectV1` & causal blame attribution, conformal risk-adaptive proof ladders, 1-pass Astra-to-Arrival-Tablet immune compilation, and inactivity-as-compost reversal.
- **Zero-Touch Day-0 Habitation, Axis-C Crucible v2 & Split-Brain Upgrade Rescue (`PR #2621` `6bc5f061`, `PR #2629` `51f1cd93`, `PR #2647` `43e9c7bf`, `PR #2713` `09642c19`, `PR #2721` `483c32fd`):** Delivered zero-touch Day-0 habitation with cellular `session_start` split, Axis-C Crucible v2, universal `v3.5–v4.0.0` split-brain upgrade healer, `--local-main` self-upgrade, relocated plugin state + hook liveness canary, lazy CLI startup, and batch `bus retire --cids`.
- **Strangler-Fig Architecture, Routing, Wiring Gates, MCP Parity & CI Acceleration (`PR #2618` `1180ac9c`, `PR #2619` `b0119da7`, `PR #2622` `0918359d`, `PR #2624` `c5c6b05b`, `PR #2628` `a549d56d`, `PR #2630` `ca22808b`, `PR #2631` `a5ede0ea`, `PR #2633` `7eea2971`, `PR #2636` `e1056a66`, `PR #2638` `9029976c`, `PR #2645` `5b9a0ea1`, `PR #2649` `bbd0b786`, `PR #2650` `4be6ddd7`, `PR #2652` `07a0f45a`, `PR #2659` `b790a846`, `PR #2690` `a3bfeaf1`, `PR #2708` `a13af758`, `PR #2712` `8eefde4f`, `PR #2734` `628903d5`, `PR #2736` `e71167d0`):** Shipped fail-closed Must-Be-Wired CI gates, honest Blood MCP parity + anti-`TDD_THEATER` oracle, wire-mesh calibrated bandit routing, Strangler-Fig decomposition of 7 hot hubs, `<10ms` SessionStart hydration & hereditary PCP, Rev-60 1-pass-per-PR Astra alignment, and parallelized CI critical paths.

## [4.0.0] - 2026-12-26

Major release **Fractalpus v4.0.0 — "FOOM"** (Zero Pop-ups Edition).

### Why Upgrade to v4.0.0
- **Clean `<3s` Day-0 Install & Workspace-Targeted Living MCP:** Zero-config `fractalpus init --auto` stack profiling, Day-0 polyglot AST cartography (`<=4KB` C5 Arrival Tablets in Blood), and a zero-dependency local Living MCP server (`roots/list` workspace auto-resolution, unified Octopus tool surface) with Day-0 native downloads deferred cleanly out of the initial path.
- **Zero Windows Miniconda Console Pop-ups (Epic `#2564`):** Enforced `CREATE_NO_WINDOW` (plus `STARTF_USESHOWWINDOW` / `SW_HIDE`) across all 22 hook `subprocess.run` calls (`PR #2577`) and across autopilot, hook isolation canary, bus, comms, and Astra runners (`PR #2578`) — completely eliminating disruptive console flashes on Windows.
- **3-Layer Anti-Brick Shield with Isolated Hook Canary:** Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py` validating `5/5` probes outside site-packages and checkout), and atomic A/B plugin staging with auto-rollback and out-of-band watchdog supervision.
- **Prebuilt SHA-256 `16`-Crate `fractalpus-native` Blood Acceleration:** Zero compiler setup required — SHA-256-verified 3-OS native Blood (`v0.0.23`) binaries spanning `16` crates (`architect`, `autopilot`, `board_ship`, `bus_comms`, `cli`, `hooks`, `kernel`, `lifecycle`, `mcp`, `memory`, `octopus_brain`, `oracle_rsi`, `quality_gates`, `smartscripts`, `sys_ffi`, `wire_mesh`) with fail-closed pure-Python fallback, plus zero-Python Blood compiler bootstrap scripts, native installer/doctor (`lifecycle`), and native Rust hosted-Jev HTTP transport.
- **Downstream Spitfire Video Field-Report Fixes (`#2588` / `PR #2599`):** Scoped public hygiene checks cleanly for downstream repositories (`is_fractalpus_self: false`) alongside targeted developer-experience cures surfaced by real-world consumer usage.

### Added, Changed & Fixed (Since v3.9.8)
- **Windows Zero Pop-ups — `CREATE_NO_WINDOW` Everywhere (`#2564`, `PR #2577` `c6f7ebcc`, `PR #2578` `28866a1a`):** Passed `CREATE_NO_WINDOW` on all 22 `hooks/` `subprocess.run` calls (`#2567`) and enforced `windows_silent_subprocess_kwargs` across autopilot, hook isolation canary, bus, comms, and Astra (`#2566`).
- **Unified `16`-Crate Native Blood Core, `sys_ffi`, `lifecycle` & 23-Tool Living MCP (`PR #2515` `d9c0b5dd`, `PR #2555` `b5a8ef5c`, `PR #2556` `d16d6ac3`, `PR #2573` `638b3789`, `PR #2563` `aef1b013`, `PR #2574` `614f6817`, `PR #2584` `813564a2`):** Shipped unified `fractalpus-native` static binary with 3-OS auto-install, default-ON cutover, and `PR #2495` Astra P0 cures (`#2489`), quarantined OS-native micro-FFI crate `sys_ffi` (`#2523`), 23-tool unified Living MCP server with `roots/list` & honest ledger (`#2528`), native Blood `lifecycle` installer/doctor with `install.sh` & `install.ps1` (`#2526`, bringing `fractalpus-native/` to `16` crates), counterfactual constitution with `0/100` tournament & LOO+MDL autophagy (`#2527`), zero-Python Blood compiler bootstrap scripts (`#2562`), and fleet SmartScript packs ported to 100% zero-Python native commands (`#2522`).
- **Dual-Engine Astra Pool, Auto-Scar Compiler & Bus Shatter (`PR #2600` `f467275d`):** Shipped Rev-57 dual-engine `gpt-6.3-astra` pool CLI, shift-left pre-PR verdict gate, Auto-Scar Compiler, and `fractalpus/bus/shatter.py` (`#2583`).
- **Day-0 Polyglot AST Cartographer & Shift-Left Blood Gates (`PR #2552` `935f506c`, `PR #2558` `19934f04`):** Added Blood Day-0 polyglot AST cartographer emitting `<=4KB` C5 Arrival Tablets (`BB-7`) and Shift-Left `<5s` `verify --falsify` with executable Astra-to-Graveyard witness compiler in Blood (`#2531`).
- **Public FOOM Receipt Dossier & 24-Cluster Crucible (`PR #2553` `9bc8c18e`, `PR #2572` `61eca7ec`):** Shipped public FOOM receipt dossier, interactive HTML scorecard, and privacy scrubber alongside the sealed 24-cluster FOOM crucible with Astra Pass-1 cures and Stage-3 standalone isolation (`#2569`).
- **Axis-C Deferral, Hosted-Jev Transport & Downstream Spitfire Cure (`PR #2554` `ab820fec`, `PR #2568` `e5159797`, `PR #2599` `31e57709`):** Deferred Day-0 native download and fixed `pre-pr-verify` isolated venv + dry-run ledger (`#2534`), landed native Rust hosted-Jev HTTP transport in `fractalpus-cul` with `.gitignore` hard privacy rail, and shipped Spitfire Video field-report P0 + DX cures (`#2588`).
- **Security, RSI, Living Docs & Anti-Theater Hardening (`PR #2571` `4f3c6a35`, `PR #2575` `c2535557`, `PR #2586` `b7ad9ac8`, `PR #2597` `aa6c1266`):** Cured Exorcise P0/P1 security and honesty defects (`ra_a01`, `skeptic-12`, Axis-B Jev receipt, `#2557`), fixed native Blood `.c`/`.h` CI routing, fail-fast `ci_local` ordering, and L1/L2 runtime allowlist (`#2559`), shipped Rev-57 crash kill, plugin split-brain cure, `<2ms` C5 tablets, 6-KPI wave scorecard, and Borax compost (`#2582`), and overhauled flagship README, living docs, and anti-theater SSOT generator (`#2587`).

## [3.9.8] - 2026-12-26

Patch release **Fractalpus v3.9.8** (append-only immutable SemVer release eliminating global `sys.modules` `fractalpus.*` wipes across 5 loaders in `PR #2521` with a permanent AST ban).

> **Release note:** Tags `v3.9.5`, `v3.9.6`, and `v3.9.7` never published GitHub Releases (`v3.9.5`: clean-runner L5 gate; `v3.9.6`/`v3.9.7`: concurrent `sys.modules.pop("fractalpus.*")` wipe under `doctor`'s `ThreadPoolExecutor`). **`v3.9.8` is the first published release** consolidating:
> - **`PR #2521` (`eb428142`):** Eliminated global `sys.modules` `fractalpus.*` wipes across 5 loaders (`scripts/org_vitals.py`, `fractalpus/vitals/checks_hygiene.py`, `fractalpus/arena/eval_core.py`, `scripts/friction_to_pr.py`, `scripts/sleep_consolidation.py`) + permanent AST ban (`tests/test_no_global_sys_modules_wipe.py`).
> - **`PR #2517` (`#2516`, `65c0d28`):** Thread-safe `organ_probes`, `commands`, and `cli_cells` discovery (details recorded under `[3.9.7]` below).
> - **`v3.9.6` bundle (12 merged PRs):** `#2486`, `#2491`, `#2492`, `#2494`, `#2495`, `#2499`, `#2501`, `#2502`, `#2503`, `#2504`, `#2505`, `#2506` (details recorded under `[3.9.6]` below).
> - **`v3.9.5` bundle:** Rev-52 3-Layer Anti-Brick Shield + `CREATE_NO_WINDOW` silent Windows daemon (`#2485`, `c898faa`; details recorded under `[3.9.5]` below).

### Fixed
- **Global `sys.modules` Wipe Cure & Permanent AST Ban (`#2521`, `eb428142`):** Eliminated concurrent `sys.modules.pop("fractalpus.*")` wipes across 5 loaders (`scripts/org_vitals.py`, `fractalpus/vitals/checks_hygiene.py`, `fractalpus/arena/eval_core.py`, `scripts/friction_to_pr.py`, `scripts/sleep_consolidation.py`) and added `tests/test_no_global_sys_modules_wipe.py` to permanently ban global `fractalpus.*` wipes.

## [3.9.7] - 2026-12-26

Patch release **Fractalpus v3.9.7** (append-only immutable SemVer release landing the thread-safe cell discovery cure in `PR #2517`).

> **Release note:** Tags `v3.9.5` and `v3.9.6` never published GitHub Releases (`v3.9.5` caught the clean-runner L5 gate; `v3.9.6` caught an `organ_probes` concurrent `importlib.reload()` race under `doctor.py`'s `ThreadPoolExecutor`). **`v3.9.7` is the first published release** consolidating:
> - **`PR #2517` (`#2516`, `65c0d28`):** Thread-safe `organ_probes`, `commands`, and `cli_cells` discovery (eliminating `importlib.reload()` race and unguarded `_ACTIVE_SCAN_BUFFER` under `doctor.py`'s `ThreadPoolExecutor`, 16-thread stress tests, Pass-1 Astra cured).
> - **`v3.9.6` bundle (12 merged PRs):** `#2486`, `#2491`, `#2492`, `#2494`, `#2495`, `#2499`, `#2501`, `#2502`, `#2503`, `#2504`, `#2505`, `#2506` (details recorded under `[3.9.6]` below).
> - **`v3.9.5` bundle:** Rev-52 3-Layer Anti-Brick Shield + `CREATE_NO_WINDOW` silent Windows daemon (`#2485`, `c898faa`; details recorded under `[3.9.5]` below).

### Fixed
- **Thread-Safe Cell Discovery (`#2516`/`#2517`, `65c0d28`):** Eliminated concurrent `importlib.reload()` race and unguarded `_ACTIVE_SCAN_BUFFER` in `organ_probes`, `commands`, and `cli_cells` discovery under `doctor.py`'s `ThreadPoolExecutor`, backed by 16-thread stress tests and Pass-1 Astra cure.

## [3.9.6] - 2026-12-26

Patch release **Fractalpus v3.9.6** (append-only immutable SemVer release landing 12 merged PRs since `v3.9.5`: Rev-51 Collective Intelligence Awakening, auto-shift-rotation hard gate, `R53-1`/`R53-3`/`R53-4` Living MCP & Axis-C crucible hardening, `Rev47-2`/`Rev47-5`/`Rev47-7`/`Rev47-9` monolith shatters, disk-aware multi-drive worktree pool & 3-OS native Blood cutover, and clean-runner release gates).

> **Release note:** Tag `v3.9.5` never published a GitHub release (its clean-runner L5 gate failed). **`v3.9.6` is the first published release delivering Rev-52's 3-Layer Anti-Brick Shield + `CREATE_NO_WINDOW` (`#2485`, already recorded under `[3.9.5]` below).**

### Added, Changed & Fixed
- **Unified Collective Intelligence Awakening (`#2486`, `f1289c1`):** Shipped Rev-51 C5 Arrival Tablets, Reopen-Triggers, 5-Arm `#368` Crucible, Policy Tournament, and live runtime wiring.
- **Auto-Shift-Rotation Hard Gate (`#2497`/`#2504`, `af9a0e7`):** Enforced auto-shift-rotation hard gate across all 4 root causes.
- **Living MCP, Axis-C Crucible & Security Hygiene (`#2494`, `#2499`, `#2500`/`#2506`):** Shipped `R53-1` living MCP workspace auto-resolution, unified Octopus surface, honest ledger & vitals cures (`03cffbe`), `R53-3` Axis-C clean-repo consumer crucible & `#368` 5-arm FOOM pilot harness (`6299daa`), and `R53-4` Axis-C crucible catches cure (SSH P0 security union, cross-drive `octopus_quality_reflex_guard` unblock, consumer `pre-pr-verify`) + L0-only sidebar hygiene (`daafa4b`).
- **Multi-Drive Disk-Aware Worktree Pool & L3 Guard Fix (`#2357`/`#2505`, `8f85c86`):** Added `Rev47-5` multi-drive disk-aware ephemeral worktree/cache pool and `--no-central-index` L3 guard fix.
- **Monolith Shatters & Cerebellum JIT Hardening (`#2359`/`#2491`, `#2354`/`#2492`, `#2501`):** Shattered top 4 monoliths (`phase4_semantic_gate`, `gh_board`, `merge_train`, `anti_sandbag`, `bb8d99a`), split `trajectory_cerebellum` & `cerebellum_compiler` locks with default-ON `PostToolUse` `>=2x` JIT distiller (`2f523e8`), and required live JIT evidence while constraining replay, bounding WAL locks, and preserving semantic durations (`46d5051`).
- **3-OS Native Blood Release Matrix & Default-ON Cutover (`#2361`/`#2495`, `525c4f0`):** Shipped `Rev47-9` 3-OS SHA-256 native Blood release matrix and default-ON dual-mode cutover.
- **Clean-Runner Release & Tag-Trigger Gates (`#2496`/`#2502`, `#2496`/`#2503`):** Removed `v*` tag push trigger from `blood-release-matrix.yml` (`559e131`) and added `--strict-wiring` and `--verify-dogfood-smoke` clean-runner gates to `release.yml` (`f606571`).

## [3.9.5] - 2026-12-26

Patch release **Fractalpus v3.9.5** (append-only immutable SemVer release landing 9 merged PRs since `v3.9.4`: Rev-52 3-layer anti-brick shield & silent daemon, native Blood `2C`/`2F`/`3B` crates, default-ON `blood-browser` Ghost Hands swarm & SSRF firewall, Massive Parallel Wave Compiler, EffectiveWorkGate v3 & close-wave sleep pass, Universal Capability Ledger & 110-organ census, and CI decoupling).

### Added, Changed & Fixed
- **3-Layer Anti-Brick Shield & Silent Daemon (`#2485`, `c898faa`):** Added Rev-52 3-layer anti-brick shield, `CREATE_NO_WINDOW` silent daemon spawning on Windows, and cross-drive guard fix.
- **Native Blood Crates — Bi-Temporal Memory, Leases & Quality Gates (`#2379`/`#2463`, `#2382`/`#2457`, `#2412`/`#2454`):** Shipped Blood `2C` native bi-temporal memory with `<3ms` per-cone PPR engine & `pkg/verify` proofs (`613af7c`), Blood `2F` native atomic PR lease engine with `<2ms` board disjointness checker & `blood-browser` MCP orchestrator (`d74d7ba`), and Blood `3B` native `v0.0.23` `<5ms` `quality_gates` crate (`5b1462a`).
- **Default-ON `blood-browser` Ghost Hands Swarm (`#2360`/`#2473`, `05ed616`):** Shipped default-ON 2-tier `blood-browser` Ghost Hands swarm with Blood-1A SSRF/no-auth firewall.
- **Massive Parallel Wave Compiler (`#2356`/`#2484`, `60ba867`):** Enabled default-ON Massive Parallel Wave Compiler (VoI + polyglot cones + 20/20 squads) and fixed `speciation_engine` glob overlap detection.
- **EffectiveWorkGate v3, Autophagy Shelfware & Sleep Pass (`#2363`/`#2461`, `5b19d9f`):** Added fail-closed `EffectiveWorkGate` v3, autophagy shelfware flagging, and default-ON close-wave sleep pass.
- **Universal Capability Ledger & 110-Organ Census (`#2406`/`#2455`, `8205b54`):** Added universal capability ledger auto-instrumentation and 110-organ live activation census.
- **CI Decoupling & Living Docs Sync (`#2481`, `f7c03d7`):** Decoupled `test_blood_1e_skills_pcp` from volatile main module counts and synced living documentation.

## [3.9.4] - 2026-12-25

Patch release **Fractalpus v3.9.4** (append-only immutable SemVer release landing 4 merged PRs since `v3.9.3`: `octopus_bootstrap` Day-0 awakening wiring, `Octopus-4` neural routing & `!FWP3` wire/arena mesh, `R49-3` autonomic quality/proof/immune reflexes, and Blood 2E `oracle_rsi` P0 fixes).

### Added, Changed & Fixed
- **Day-0 Awakening Wiring (`#2480`):** Wired `octopus_bootstrap` Day-0 awakening into `init` & `upgrade` (+ `defer_day0_awakening()` `ContextVar` ordering fix; `organ_activation_audit` `10/10`, `50/50` subpackages wired).
- **`Octopus-4` Neural Routing, Wire & Arena Mesh (`#2409` / `#2470`):** Added `fractalpus/octopus_mesh/` (`neural_routing`, `!FWP3` `wire_mesh`, `router`, `eval_release_pipeline`, `ledger`), Living MCP `octopus_mesh_tools`, and `jev_triage_reflex`/`live_probes` wiring.
- **Autonomic Quality, Proof-Carrying & Immune Reflexes (`#2408` / `#2460`):** Added `fractalpus/octopus_reflexes/` (`fast_reflex`, `proof_reflex`, `immune_reflex`, `runner`, `ledger`, `paths`), Living MCP `octopus_quality_tools`, `hooks/guards/octopus_quality_reflex_guard.py`, and `oss_shield`/`anti_theater_guard` hardening.
- **Blood 2E `oracle_rsi` P0 Fixes (`#2381` / `#2472`):** Cured Pass-1 Astra P0 rail, `Random.Live`, e-value-mean, and Merkle capsule defects across `fractalpus-native/oracle_rsi/`.

## [3.9.3] - 2026-12-25

Patch release **Fractalpus v3.9.3** (append-only immutable SemVer release landing 10 merged PRs since `v3.9.2`: Blood native crates & auto-compiler, Octopus Self-Tooling runtime, dynamic sharded CoS pool, Day-0 awakening, SmartScript primitive cells, and `<90s` release/codex polish).

### Added, Changed & Fixed
- **Native Blood Crates & Dynamic Auto-Compiler (`#2458`, `#2459`, `#2462`, `#2464`):** Native Blood `oracle_rsi` (`NativeParetoOracle`, `EvalFirewall`, `ProofCarryingCapsule` & `pkg/verify`, `#2381` / `#2458`), native Blood `octopus_brain` crate with compile-time effect fencing (`#2411` / `#2459`), native Blood `wire_mesh` crate (`!FWP3` codec, quorum, Rev-48 router, `<0.5ms` `capability_ledger`, `#2413` / `#2462`), and dynamic native Blood auto-compiler & live dogfood bench runner (`#2449` / `#2464`).
- **Autonomous Runtime & Day-0 Awakening (`#2451`, `#2453`):** Downstream Day-0 Zero-Friction Awakening (`Stop`/`SessionEnd` hook, `plugin.json` Living MCP & day0 bootstrap, `#2410` / `#2451`) and Octopus Self-Tooling & Evolutionary Brain Runtime (6 organs + shadow promote gate + Living MCP tools, `#2453`).
- **SmartScripts, Sharded CoS Pool & Release Polish (`#2447`, `#2450`, `#2452`, `#2465`):** Default-ON stack-aware SmartScript packs, live capability ledger & `fleet_ops` CLI parity (`#2353` / `#2447`), dynamic sharded CoS pool (`fractalpus ship-sharded`), atomic PR leases, heartbeat grace & Windows breakaway (`#2358` / `#2450`), shattered `_primitives.py` into `primitive_cells` with `<2ms` `PreToolUse` anti-adhoc interceptor (`#2355` / `#2452`), and `<90s` `release.yml` `cul_bin` reuse, `codex 0.180` compat & `fractalpus astra-pool` (`#2448` / `#2465`).

## [3.9.2] - 2026-12-26

Patch release **Fractalpus v3.9.2** (append-only immutable SemVer release landing 17 merged PRs since `v3.9.1`: Blood Wave 1, Frontier Mega-Tracks M1–M6, first 3 Blood Wave 2 native crates, and Rev-47 Living MCP/Memory heavy-lifting).

### Added, Changed & Fixed
- **Blood Wave 1 (`5/5` Complete, Epic `#2292`):** 1A Effect Kernel & `culd` Tier-A/B (`#2337`), 1B `<5ms` 1-process Native Hooks & 128-vector Bucket A parity (`#2341`), 1C Native `status`/Bus/Push-Comms v2 (`#2342`), 1D Singleton Autopilot Heartbeat & `pkg/verify` proofs (`#2347`), 1E Pinned `v0.0.23` SHA-256 Toolchain, `skills/blood/` PCP, Unified CLI & Dual-Mode Dispatcher (`#2345`).
- **Frontier Mega-Tracks (`M1–M6` Complete, Epic `#2292`):** M1 Zero-Latency Reactive Nervous Mesh & Multi-Repo MCP Federation (`#2404`), M2 Lights-Out PR Factory (`#2338`), M3 Nocturnal Shadow-RSI & Python-vs-Blood Pareto Oracle (`#2343`), M4 Proof-Carrying Releases & Dual-Mode Native Blood Auto-Upgrade (`#2346`), M5 Self-Compiling Ghost Hands v3 (`#2335`), M6 Epistemic Compute Router & VoI Allocator (`#2351`), plus CI baseline fixes (`#2340`).
- **Blood Wave 2 (First 3 Native Crates, Epic `#2376`):** 2A Native Blood SmartScripts CLI/Packs/WAL Miner (`#2441`), 2B Native Blood Polyglot Architect Scanner/Wave Compiler/VoI Allocator (`#2424`), 2D Native Blood Living MCP Stdio Server & Compile-Time `FederationConsent` Gate (`#2446`).
- **Rev-47 Heavy-Lifting (Epic `#2352`):** Rev47-10 Default-ON Living MCP Mount, `<10ms` Per-Cone PPR Memory & Consent-Gated Cross-Project Federation (`#2445`), plus living-docs autogen resync (`#2442`).

## [3.9.1] - 2026-12-25

Patch release **Fractalpus v3.9.1** (append-only immutable SemVer patch release completing Epic `#2209` on top of `v3.9.0` `7ef3a39`; immutable tag `v3.9.0` was never rewritten).

### Fixed
- **Dogfood Self-Heal & Live Crucible Hardening (`PR #2291` / `#2283`, `2f569d5`):** Waiting-parent Heartbeat fix, mid-session urgent inbox drain, and live Crucible fixes.
- **Flagship Docs Elegance & 0-Drift Parity (`PR #2304` / `#2286`, `#2287`, `#2288`, `697b725`):** Flagship `README.md`, refreshed `docs/AGENT-SETUP.md`, onboarding interview, architecture/roadmap docs, `llms.txt` (`fractalpus config` & `fractalpus stack-profile`, `smartscripts_count=0`), and `18/18` skills audited.
- **Installed-Wheel `_plugin_root` Scripts Resolution:** Updated `fractalpus/bus_cells/_deps.py`, `fractalpus/vitals/common.py`, `fractalpus/graveyard_cells/_constants.py`, and `fractalpus/rsi_propose_cells/_common.py` to resolve `scripts/` via `fractalpus._paths.get_plugin_root()` (with `_plugin_root/scripts` fallback) while preserving `FRACTALPUS_PKG_DIR` as the `fractalpus` package directory, unblocking isolated-venv `fractalpus bus --help`, `fractalpus board --help`, and `fractalpus doctor --json`, plus real-filesystem regression test `tests/test_wheel_plugin_root_scripts.py`.

## [3.9.0] - 2026-12-25

Minor release **Fractalpus v3.9.0** ("The Awakened & Exorcised Organism", Epic `#2209`, 21 PRs merged since `v3.8.2` `c822507`).

### Added, Changed & Fixed
- **Awakening Spine (A1–A4 + W1) (`#2272`, `#2273`, `#2265`, `#2271`, `#2282`):** Wired all runtime organs LIVE into the default lifecycle loop (`10/10 ACTIVE_LIVE`, `44/44 WIRED_IN_DEFAULT_LOOP`) with unified dispatch/memory spine, autopilot daemon, stigmergy/Merkle provenance, fail-closed organ audit v2, full 4-axis live crucible runner, Comms v2 hooks/MCP integration, lazy CLI passthrough, and live singleton OS heartbeat storm guard (`72` cards scanned, `70` stale skipped, `0` storm actions).
- **5 Awakening Force-Multipliers (FM-1..FM-5) (`#2256`, `#2268`, `#2255`, `#2252`, `#2253`):** Shipped Proof-Carrying Capability-Containment Certificates (`PC2`/`PCAA`, `#2256`), AgentDojo/OS-Harm Chaos Axis 4 + `ProofCarryingCapsule` attestation & Exorcism `ts_12`/`sk_15` (`#2268`), Cerebellum `<40ms` visual-anchor drift self-heal & UI-TARS-2 GUI->CLI/FS action-space demotion (`#2255`), fail-closed Phase-4 semantic merge verification gate & `ts_03` zero-cap fetch (`#2252`), and universal `<3s` stack-aware `fractalpus init` auto-profiler (`#2253`).
- **Self-Exorcism & Push-First Comms v2 (E1–E7 + C1–C2 + Fixes) (`#2278`, `#2274`, `#2269`, `#2270`, `#2275`, `#2279`, `#2276`, `#2266`, `#2267`, `#2277`, `#2281`):**
  - **Single-process hooks (`#2278`):** Consolidated `hooks.json` dispatchers `8->1` (`-87.5%`; `4.14x` faster PreToolUse / `3.42x` faster PostToolUse) with Windows quoting, fail-closed safety, and Borax `impulse_gate`/`wire_lexicon`.
  - **Zero-cap eradication & guards (`#2274`):** Eradicated invented cap clamps, added scar-harvester contracts, slim shims, and `ci_local` `tdd_slop_guard`.
  - **Unified domain-verb CLI (`#2269`):** Reduced top-level CLI surface `82->~12` domain verbs (`-85.4%`) with hidden deprecation aliases.
  - **Monolith cellular splits (`#2270`, `#2275`):** Split all 4 remaining god-monoliths into cellular packages (`jev_adapter`, `exorcist`, `graveyard_graph`, `rsi_propose`).
  - **Product-clarity reset (`#2279`):** Trimmed `README.md` `985->180` lines (`-81.7%`), upgraded `sync_living_docs` v2, landed 13 prompt/skill/PCP SSOT fixes, push-don't-poll guidance, and `docs/` reorg.
  - **Push-First Comms v2 (`#2276`):** Added logical `@role`/`#topic` directory, typed priority envelopes, wake coalescer, `stop_push_hook`, and MCP comms tools.
  - **Crucible hardening & fixes (`#2266`, `#2267`, `#2277`, `#2281`):** Fixed 5 live Axis-B P1/P2 bugs (`browser_farm_v2`, `gh_screenspot`, `zero_axtree_gauntlet`, `gh-cerebellum`, `smartscript.pre_pr_verify`), Borax composted zero-caller losers with `elegance_gate`/`conformal_gate` behavioral tests, fixed `hooks.guards` importlib loading in `test_awakening_a3_evolution_and_audit_v2`, and resolved SSOT pricing re-exports dynamically in `transport_retry`.

### Verified Live Crucible Receipts (`61d7567` vs `v3.8.2` `c822507`)
- **Paired Singularity Arena:** `PROMOTE` (`pareto_dominates=true`, `monotonic_improvement=true`, pass rate `0.929 -> 1.000`, `fractalpus status` `1,431.9 ms -> 277.1 ms` `5.17x` faster, `d2_memory_rollup_rps` `2,333.6 -> 2,616.6` `+12.1%`, Bucket A `32/32`, `0` Borax/shelfware/anti-theater, `ProofCarryingCapsule` `sha256:8622a332c1ccaeb7d9a18b51eb15d09fb0402b923a167a8c3ebd70a666981920`).
- **Live Capabilities & Ghost Hands:** `capabilities --verify-live` `24/24` (`18 LIVE_VERIFIED`, `6 UNIT_VERIFIED`, `0 FAILED`); Ghost Hands Axis B `EXECUTED` (`6/6` real Chrome tabs in `637.5ms`, real Win32 `HDESK`, Hard Privacy Rail).
- **Honesty Note:** Hosted `jev-1.16.0` (`https://api.typesafe.ai`) is an optional paid hosted API (never local or `$0`); only local deterministic tiers run at `$0`.

## [3.8.2] - 2026-12-25

Patch release **Fractalpus v3.8.2** (packaging P0 `#2220` / PR `#2222` fixes for immediate host upgrade ahead of the `v3.9.0` megaswarm).

### Fixed & Changed
- **Topology Guard — Ban L0/L1/L2 `research` Subagents (`#2220`, `#2222`):** Hard-banned `invoke_subagent(research)` from L0/L1/L2 in `hooks/fractal_topology_guard.py` (and `rules/AGENTS.md`, `pcp/levels/l0.md`, `pcp/levels/l1.md`, `skills/exorcise/SKILL.md`, `skills/research-plan/SKILL.md`) so investigation and council orchestration flows through `fractalpus bus`.
- **Exorcist Bus Manifest Emission & Dogfood Harvest Fixes (`#2220`, `#2222`):** Auto-emitted ready-to-launch `fractalpus bus` council manifests from `fractalpus/exorcist.py` and fixed dogfood harvest bugs (false-positive TODO/empty-body scans and module-reference resolution).
- **`bus_cells` Concurrent Lazy-Loading Race (`#2220`, `#2222`):** Fixed `fractalpus/bus_cells` concurrent lazy-cell loading race (`call_cs` in `fractalpus bus retire --all-completed --archive`).
- **`fractalpus doctor` Stale `.egg-info` Skew False Positive (`#2220`, `#2222`):** Fixed `fractalpus doctor` / `doctor_caps_cell.py` `capabilities_skew` false positive when stale local `.egg-info` shadows installed `site-packages/*.dist-info`.

## [3.8.1] - 2026-12-25

Patch release **Fractalpus v3.8.1** (append-only immutable SemVer patch release carrying the full `v3.8.0` 45-PR payload, matching `v3.4.1` immutable tag discipline — tag `v3.8.0` was never rewritten).

### Fixed
- **Installed-Wheel `bus_cells` Probe Discovery (`#2218`):** Fixed installed-wheel `_plugin_root` `bus_cells` discovery in `fractalpus/organ_probes/specialization_overlays.py` so `fractalpus doctor` (`organ.runtime_activation`) passes cleanly in isolated-venv wheel installs.
- **Release Smoke-Gate Diagnostics (`#2218`):** Enhanced `.github/workflows/release.yml` to log full `fractalpus doctor` stdout/stderr diagnostics on non-zero exit in the isolated-venv wheel smoke gate.

## [3.8.0] - 2026-12-25

Minor release **Fractalpus v3.8.0** (Wave 12 Monolith Extinction, Rev 39/40 Hyper-Parallelism & QualityMaxx Defaults, Ghost Hands v2 Body, and the Full Self-Evolving Brain, Economics, Proof & Bridges Organ Suite; `45` commits/PRs merged since `v3.7.0`).

### Added, Changed & Fixed
- **Wave 12 Monolith Extinction (`#2168`, `#2206`, `#2215`):** Shattered the Top-3 Amdahl contention locks (`19,505 -> 727` LOC across `fractalpus/commands/cli_cells/`, `fractalpus/bus_cells/`, and `hooks/guards/`), paired with cellular discovery fixes for organ probes and CLI/bus cells.
- **Rev 39/40 Hyper-Parallelism, Never-Freeze Ops & QualityMaxx Defaults (`#2184`, `#2173`, `#2172`, `#2196`, `#2204`/`#2214`, `#2169`/`#2207`, `#2174`, `#2192`, `#2205`, `#2208`, `#2216`):** Shipped elastic `<=20`-file fast-lane topology with a dynamic worktree-aware pytest worker governor, `<5s` Merge-Train v2 daemon & never-freeze branch releases, `120s/240s` Heartbeat Supervisor & Auto-CI-Triage v2, `_card_file_lock` fix, atomic temp+`os.fsync()`+replace plugin sync, SHA-256 `cul_bin` parity, hygiene/parity/guard fixes, and Rev 40 QualityMaxx shipped gearing defaults.
- **Ghost Hands v2 Body (`#2197`, `#2199`, `#2181`, `#2188`, `#2193`, `#2195`, `#2179`):** Shipped Cross-HDESK Choreography Barriers + Focus-Theft Guard, Transactional Visual Assertions & Rollback, Set-of-Mark (SoM) + Crop-Zoom grounding, Live Procedural Cerebellum compilation, 32+ Tab Real Chrome/Edge Farm, Zero-AXTree Dogfood Gauntlet, and ScreenSpot-Pro / OSWorld Visual Grounding Benchmarks.
- **Self-Evolving Brain, Economics, Proof & Bridges (`#2162`, `#2180`, `#2200`, `#2175`, `#2176`, `#2164`, `#2201`, `#2178`, `#2194`, `#2183`, `#2185`, `#2189`, `#2191`, `#2187`, `#2202`, `#2170`, `#2177`, `#2190`, `#2182`, `#2186`, `#2203`, `#2166`, `#2198`, `#2163`):** Shipped Contextual Thompson Auto-Transmission v2 & `<300ms` Pareto Radar, ParetoBandit, CAGE-Cal, Conflict-Cone Auction Scheduler, Polyglot AST Conflict Cones + `architect apply`, Friction-to-PR Immune Engine, HippoRAG-2 Bi-Temporal Hypergraph, Live GEPA+DGM, 4D MAP-Elites, Sleep Autophagy PR Bot, BoN-MAV, Neuro-PBT, VoI Scout Allocator, SLSA-for-Agents Merkle Provenance, Stigmergic Blackboard, Portable Domain Cartridges & Squad Speciation, 4-Ecosystem Polyglot Crucible + Procedural Mutator + E-Value Gate v2 + Signed Pareto Leaderboard, Chaos Gauntlet + Epistemic Calibration, Zero-Dep Living-Organism MCP Server & GitHub Actions Bridge, and the 6-Pillar SOTA Blueprint.
- **Honesty Note:** `v3.8.0` ships the complete modular cellular organ suite as verified standalone modules and cells; `v3.9.0` ("The Great Awakening") wires all organs into default lifecycle loops alongside full 4-Axis Live Crucible proof. Hosted `jev-1.16.0` (`https://api.typesafe.ai`) remains an optional paid hosted API; only local deterministic tiers execute at `$0`.

## [3.7.0] - 2026-12-25

Minor release **Fractalpus v3.7.0** (Box A+Z Frontier Singularity: `research_swarm` Main-Content Extractor & Bi-Temporal Prior-Art Pyramid, Ghost Hands 3-Tier Visual Grounding Cascade & Live Procedural Cerebellum Compilation, Non-Ceiling Self-Evolving Pareto Archive Loop, Wave 11 Monolith Surgery `-12,197` Net LOC, Crucible & Arena Cures, and Living-Docs Parity Gate).

### Added, Changed & Fixed
- **Box A-1+Z-2 `research_swarm` Main-Content Extractor & Stigmergic Bi-Temporal Prior-Art Pyramid (`#2065` / `#2055`):** Shipped the stdlib Main-Content Extractor and Stigmergic Bi-Temporal Prior-Art Pyramid with hosted `jev-1.16.0` claim supersession.
- **Wave 11 Monolith Surgery (`-12,197` Net LOC) & 4 RSI Cures (`#2072` / `#2058`, `#2025`):** Split `org_bus_supervisor` and `org_vitals` into 19 acyclic cells (`-12,197` net LOC) alongside 4 RSI cures (`#2025` Jev SSOT drift, `rebind.py` manifest/UUID filter, `reap_orphans.py --prune-retired-cards`, and `architect scan .`).
- **Clean-Machine `v3.6.0` Downstream Crucibles, Paired 3-Axis Arena & Public-Surface Audit (`#2073` / `#2054`):** Published the clean-machine `v3.6.0` downstream crucibles, paired `v3.5.0` vs `v3.6.0` 3-axis arena results, and public-surface audit report.
- **Box A-2+A-3 Ghost Hands 3-Tier Visual Grounding Cascade & Live Procedural Cerebellum Compilation (`#2128` / `#2057`):** Shipped the 3-tier universal visual grounding cascade (`1.00` vs `0.40` synthetic ScreenSpot hit rate) and live Procedural Cerebellum compilation (`39.52x` replay speedup).
- **Crucible Polish — `<1s` `doctor`, `exorcise --live-jev` Receipts & `architect scan` Parity (`#2134` / `#2069`, `#2070`, `#2071`):** Accelerated `doctor --fix --dry-run` to `<1s` (`717ms`) with warn-only exit `0`, persisted JSON receipts (`call_id`s) + line-level `.cursorrules` chunking in `exorcise --live-jev`, and aligned `architect scan` method-group parity with `plan`.
- **SingularityArena Frontier Axis 3, Installed-Wheel Axis 1 & Fresh-Clone Organ Audit Cures (`#2135` / `#2066`, `#2067`, `#2068`):** Unblocked `singularity_arena --frontier` Axis 3 SSOT (`PROMOTE`), fixed installed-wheel Axis 1 CLI lookup, and cured uninitialized-clone `organ_activation_audit --strict` (`9/9`) and `capabilities --verify-live` (`24/24`).
- **Box Z-1 Non-Ceiling Self-Evolving Pareto Archive Loop (`#2136` / `#2056`):** Shipped the GEPA + Darwin Gödel Machine + AlphaEvolve Pareto archive loop with live hosted `jev-1.16.0` reflection, `AUTO_REVERT`, and immutable rail firewall.
- **Living-Docs Freshness Overhaul & Fail-Closed Parity Gate (`#2161` / `#2074`, `#2062`, `#2063`, `#2064`):** Overhauled `README.md`, `llms.txt`, and 31 top-level docs with a fail-closed automated Living-Docs Parity Gate (`cli=62`, `skills=18`, `roles=9`).

## [3.6.0] - 2026-12-25

Minor release **Fractalpus v3.6.0** (Self-Dogfooded Cellular Monolith Surgery `-12,089+` Net LOC across 3 God-Files, Procedural Cerebellum Auto-Compiler & Layer-4 Sleep Autophagy, and 100% Cure of `v3.5.0` Crucible, Arena & Public-Surface Audit Defects).

### Added, Changed & Fixed
- **Self-Dogfooded Cellular Monolith Surgery (`-12,089+` Net LOC across 3 God-Files):** Split `fractalpus/specialization_selector.py` (`5,861 -> 140 LOC`, `-5,721` LOC across 18 cells + live emergent squads + hosted `jev-1.16.0` candidate scorer + zero-config polyglot domain synthesis, `#2003`/`#2048`), split `scripts/fractalpus_cli.py` (`10,278 -> 7,234 LOC`, `-3,044` LOC via self-dogfooded `fractalpus architect` + live `fractalpus architect` CLI `#2027` + single-class method-group splits `#2031` + AST command discovery in `sync_living_docs.py`, `#1997`/`#2049`), and split `scripts/org_bus.py` (`-3,324` LOC into 24 dynamic bus cells + unified `org_bus`/`scripts.org_bus` module alias eliminating dual-import xdist CI hangs, `#2036`/`#2046`/`#2051`/`#2052`).
- **Procedural Cerebellum, Ghost Hands Choreography & Layer-4 Autophagy:** Shipped the `v3.6.0` Procedural Cerebellum Auto-Compiler (`#1996`/`#2039`), verified `v3.5.0` Ghost Hands Multi-App Choreographer + private `GhostTraceV2` + 28-tab SOTA Prior-Art Research Swarm with hosted `jev-1.16.0` receipts (`#1995`/`#2035`), cured Layer-4 Sleep Autophagy precision/latency & `<5s` Ops Autopilot hosted `jev-1.16.0` receipts (`#1993`/`#2037`), published the `v3.5.0` downstream crucibles & 3-axis arena report (`#1994`/`#2040`), and converted `fractalpus/smartscripts/__init__.py` to PEP 562 lazy `__getattr__` (`#2024`/`#2047`).
- **100% of `v3.5.0` Crucible, Arena & Public-Surface Audit Defects Cured:** Fixed all public-surface audit drifts + permanent `README.md` link gate + dynamic `llms.txt` counts (`#2015`, `#2016`, `#2017`/`#2043`), cured standalone plugin install issues (`#2018`/`#2034`, `#2038`/`#2041`), added `fractalpus init` fail-open `<5s` Amdahl Contention Scan stdout (`#2028`/`#2050`), hardened Arena `d1_capabilities_live` clean git-archive tarball probes (`24/24 PASS`) & `3.26x` faster deduplicated parallel `doctor` (`45 -> 22` checks, `#2029`, `#2032`/`#2045`), and cured `exorcise` README/VISION Bucket B exclusion + `CLAUDE.md` H1 preservation + daemon-threaded `<5s` contention radar guard (`#2030`/`#2042`).

## [3.5.0] - 2026-12-25

Minor release **Fractalpus v3.5.0** (2027 Swarm-Native Cellular Architecture, Rev 37/38 Autonomic Anti-Fossilization & Zero-Drag CI, Unified Living Organism & SmartScripts v2, and Downstream Crucible Fixes with `3.19x` `doctor` speedup).

### Added, Changed & Fixed
- **2027 Swarm-Native Cellular Architecture (Epic `#1917`):** Shipped the self-registering cellular CLI/bus/organ-probe kernel, CoS allowlist, and fail-closed Pre-PR gate (`#1947`), Polyglot `fractalpus architect` Amdahl Contention Radar + Strangler Planner + `init` scan + `/exorcise --modularize` (`#1955`), and Embedded 2027 Cellular Taste with the hosted `jev-1.16.0` Anti-Fossilization Judge (`#1985`).
- **Rev 37/38 Autonomic Anti-Fossilization & Zero-Drag CI:** Executed the nuclear test diet (`341 -> 26` pure invariant tests, `-182,342 LOC`, ~1 min 1-shard CI), dynamic `ci_router.py`, AST Cement-Test & SSOT-Shadow Killer (`#1982`), Layer-4 Sleep Autophagy & Entropy Reaper (`#1981`), and RED-staleness bus/rotation unmute (`#1978`).
- **Unified Living Organism & SmartScripts v2:** Shipped SmartScript v2 Hybrid DAG Executor & Recursive `SubPlaybookAnchor` (`#1984`), `<5s` Self-Dogfooding Ops Autopilot Pack (`#1979`), `outcome_labels` store (`#1932`), Multi-App Ghost Hands Choreographer + `GhostTraceV2` (`#1977`), `16–32` Tab Ghost Hands SOTA Research Swarm (`#1980`), Uncheatable 3-Axis Non-Ceiling Frontier Eval Arena + monotonic `AUTO_REVERT` gate (`#1983`), and Ghost Hands `v3.4.1` Dogfood & Privacy Redactor (`#1987`).
- **Downstream Crucible Fixes & `3.19x` Speedup:** Accelerated `doctor` by `3.19x` (`-68.6%`) and `organ.runtime_activation` by `5.28x` (`-81.1%`) alongside installed-wheel `organ_activation_audit` & `downstream_transfer_gate` fixes (`#1991`), auto-refreshed Windows `cul_cli.exe`/`culd.exe` on `fractalpus upgrade --from-github` (`#1988`), improved `exorcise` precision & `.ops/` hygiene (`#1986`), hardened `.gitignore` capture patterns + `cul_cli --help` + structured missing-file JSON (`#1989`), cleaned up `bus launch` UX + B8 `normalize_task_family` (`#1990`), and fixed `profile` live ledger reporting (`#1976`).

## [3.4.1] - 2026-12-25

Patch release **Fractalpus v3.4.1** (Rev 36 `<3-Min` Zero-Drag Release & CI pipeline, CI env-isolation, and clean-checkout organ audit parity; published cleanly instead of retagging `v3.4.0` @ `069122b`).

### Added, Changed & Fixed
- **`<3-Min` Zero-Drag Release & CI Pipeline (`#1835`):** Switched `push: main` `--tdd-slop-guard` to diff-scoped checking, moved main verification to a fast 1-shard invariant gate, streamlined the Python `3.12`/`3.13` matrix, and ran direct hygiene, parity, organ-activation, isolated-venv, and downstream-transfer release verification alongside prebuilt Windows Ghost Hands binaries (`cul_cli.exe`/`culd.exe`).
- **Full `v3.4.0` Batteries-Included Living Organism Payload:** Carries forward Project Ghost Hands (`MAX CUL v4`), hosted `jev-1.16.0` Auto-Transmission default-ON, Runtime Organ-Wiring Audit (`--strict`), Self-Exorcism (`/exorcise`), Anti-TDD-Slop overhaul, Emergent Cracked Squads & Portals, and the Downstream Transferability Gate.
- **Pytest CI Env-Isolation & Clean-Checkout Organ Audit Parity:** Hardened `tests/conftest.py` CI environment isolation and ensured clean-checkout parity for `python -B -m fractalpus.organ_activation_audit --strict`.

## [3.4.0] - 2026-12-25

Minor release **Fractalpus v3.4.0** (Project Ghost Hands / MAX CUL v4, Hosted `jev-1.16.0` Auto-Transmission Default-ON, Runtime Organ-Activation Audit, Brownfield `/exorcise`, Emergent Cracked Squads & Portals, and Anti-TDD-Slop 1-Shard CI; `36` commits since `v3.3.0` @ `440ee400d3468a9f4cdf0a04bb63b55280ef6e6a` -> `032616e6a6a4ae4153bcd417ab7332697793e746`: `444 files changed, +139,110 / -50,745` lines).

### Added, Changed & Fixed
- **Project Ghost Hands (MAX CUL v4) (`#1746`, `#1747`, `#1760`, `#1861`, `#1838`, `#1894`, `#1895`, `#1897`, `#1889`):** Shipped the 3-tier Win32 Desktop Matrix (`cul_cli.exe`/`culd.exe` prebuilt Windows release binaries with zero-Rust installer), Dual-Mode Real Chrome/Edge Swarm Bridge (CDP actuation, Chrome 159 privacy hardening, 429 pacing, OS RAM-adaptive concurrency), Autonomic Tier A/B policy, and `fractalpus hands` universal CLI (`<15ms` readiness).
- **Hosted `jev-1.16.0` Automatic Transmission Default-ON Downstream (`#1877`/`#1900`, `#1858`/`#1890`):** Enabled live hosted `jev-1.16.0` (`https://api.typesafe.ai`) gearing (`eco|cruise|high|overdrive`) default-ON downstream with zero invented hard caps (`rev 28`), Helium routing (`rev 29`), fail-closed `BudgetLedger.reserve()`, outbound capture/PII scrubber, `#000000` masking, JPEG q80, downstream `.gitignore`, and TypeSafe Std 2027 pricing transparency.
- **Runtime Organ-Wiring & Live-Activation Audit (`--strict`) + Rev-32 Halved Sub-L0 Shift Budgets (`#1888`/`#1893`, `#1877`/`#1900`):** Added fail-closed `python -B -m fractalpus.organ_activation_audit --strict` proving every organ fires live default-ON, paired with Rev-32 halved sub-L0 shift budgets.
- **`fractalpus exorcise` (`/exorcise`) Brownfield Healing & Anti-Sandbagging / Anti-Meta-Substitution (`#1823`/`#1866`, `#1903`/`#1913`, `#1808`/`#1899`):** Shipped AI-native brownfield repo exorcism (`fractalpus exorcise` / `/exorcise`), resolved live dogfood bugs, and wired semantic council checks + `fractalpus/anti_sandbag_auditor.py` against sandbagging, meta-substitution, invented hard caps, and TDD theater.
- **Emergent Cracked Squads & Portal Composer (`#1873`, `#1896`, `#1902`, `#1907`/`#1914`):** Shipped evolving specialization & collective IQ engine, live organ recombination portals, dormancy detector, `<15ms` `[PORTAL-REFLEX]` hook wiring, sub-wave `disk_guard` reclaim, and resolved schema/lifecycle/bandit dogfood bugs.
- **Anti-TDD-Slop Root-Cause Overhaul & Fast 1-Shard PR CI (`#1901`/`#1915`/`#1916`, `#1875`/`#1898`, `#1910`):** Wired AST `TDD_SLOP_GUARD`, nuked the 4-shard `full_matrix` PR swamp down to a fast 1-shard CI gate, purged `136` dead wave-snapshot slop test files (`-44,190` LOC), and de-brittled `79` test files.
- **Living Docs Auto-Sync, Immune Guards & Release Readiness (`#1801`/`#1887`, `#1750`/`#1828`, `#1772`/`#1878`, `#1766`/`#1841`, `#1769`/`#1836`, `#1854`, `#1860`, `#1840`, `#1853`, `#1862`, `#1829`, `#1830`, `#1837`):** Shipped deterministic `scripts/sync_living_docs.py` parity gate, systemic immune guards (auto-disk-guard, truth/privacy CI gate, installed-wheel smoke gate), autonomic pre-PR CI parity & Meta-RSI cure synthesizer, recursive SmartScripts trajectory compiler, multi-domain Ghost Hands holdout arena, cross-desktop stigmergic choreography, and v3.2.0 crucible P0/P1/P2 cures.

## [3.3.0] - 2026-12-25

Minor release **Fractalpus v3.3.0** (Wave 6 — Sleep Consolidation, Always-On Static Gates, Auto-CUL Visual PR Gate, RepoGraph Co-Change Wave Planner, Crucible Bug Eradication & Thread-Safe Sibling Loading; 7 merged PRs since `v3.2.0` @ `0080b119dfa3d968135156b41ce67c4180f11cd3` -> `49883581aef3782cace0b754caf20cbfa1ecc7c7`: `65 files changed, +29,611 / -962` lines).

### Added, Changed & Fixed (Wave 6)
- **Sleep Consolidation & Living Brain Engine (`#1696`, `41fe18e`, `#1668/#1670-#1673`):** Shipped auto-graveyard antibody injection, cognitive-trace to `$0` SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation.
- **Always-On CI Invariants & Bus/Hook Hardening (`#1716`, `7a5ae82`, `#1682/#1663/#1679/#1685/#1686`):** Pinned always-on CI invariants in `fast-gate-static`, shipped the `<9s` parallel `pre-pr-verify` `$0` SmartScript, cured the `#1663` bus watch leak, fixed `#1679` Mode A L3 sync, and hardened CoS and RED rotation guard ergonomics.
- **Auto-CUL Visual PR Gate, Sub-200ms Hosted Jev Triage & Light-Mode SVG Polish (`#1713`, `e629398`, `#1683/#1689-#1691`):** Shipped Auto-CUL Visual PR Gate, sub-200ms hosted Jev System-1 (`https://api.typesafe.ai`, `jev-1.16.0`) pre-PR triage, and museum-grade Light-Mode SVG polish across `assets/`.
- **Frontier RepoGraph Co-Change Wave Planner & Speculative Patch Tournament (`#1717`, `b2df265`, `#1692/#1694/#1695`):** Shipped the RepoGraph Co-Change Disjoint Wave Planner (`464ms`, `0` overlaps) and Box-A/Box-Z Speculative Patch Tournament (`6.43x` speedup).
- **Wave 6-4 Crucible Bug Eradication & Live Cost Telemetry (`#1719`, `8571a1f`, `#1684/#1675-#1678/#1680`):** Fixed linked-worktree `.ops/` inheritance (`#1675`), CRLF SmartScripts integrity (`#1676`), `memory_rollup` tiny-cap & proxy (`#1677`), nested polyglot detection & wheel-safe `worktree_gc` (`#1678`), `gh_board` CLI polish (`#1680`), and truthful hosted Jev API `cost_usd_est` summation plus `$0` SmartScripts telemetry in `fractalpus/status_reader.py`.
- **Static Bare-Import Gate & Hosted Jev Wording Hygiene (`#1744`, `b5ca362`, `#1739`):** Pinned `tests/test_no_bare_scripts_import.py` into always-on `fast-gate-static` and `pre-pr-verify` SmartScript, and scrubbed legacy offline/in-process Jev phrasing across `scripts/org_vitals.py`, `docs/JEV-SETUP.md`, `docs/JEV-SYSTEM1-ROUTER.md`, and `assets/fractalpus-cul-animated.svg`.
- **Thread-Safe Parallel Sibling Module Loader (`#1752`, `4988358`, `#1748`):** Added a process-wide per-key `threading.RLock` registry in `scripts/_sibling_loader.py`, eliminating the parallel `sys.modules` partial-initialization race in `capabilities --verify-live` and raising `SingularityArena` Domain 1 pass rate from `0.800 -> 1.000` (`13/13 = 100%`).

### Verified Fast Delta Gate & `SingularityArena` Receipts (`4988358`)
- **Fast Delta Gate (`14/14 PASS` in `74.38s` on `4988358`):** `borax_stub_audit --strict` `113/113 WIRED_LIVE` (`0` alarms), `anti_theater_guard --strict` `0` findings, `check_public_hygiene` `1,072` files / `0` findings / `doc_sync_ok=true`, `immutable_rails --self-check` `32/32` PASS, all 5 regression NCs PASS, `clean_room_acceptance --strict-release-gate --live` `39.81s`, `capabilities --verify-live` `1900.1ms` (internal `1229.32ms`, `17 LIVE + 6 UNIT`, `0 FAILED`), `status` `237.86ms`, hosted Jev API (`jev-1.16.0`) text `153.43ms` / vision `183.66ms` (`matches_raw_bytes=true`), live `cul_cli.exe` `16.72ms`.
- **Live `SingularityArena` (`v3.2.0 -> 4988358`):** `PASS` (`exit 0`, `e-value: 0.5`), Aggregate `0.923 -> 1.000` (`13/13`), Domain 1 `0.800 -> 1.000` (`0.99x`), `d2_memory_rollup_rps` `1742.56 -> 2160.27 rec/s` (`+24%`), Domain 3 `0.92x`, `0` Visual FP/FN.

## [3.2.0] - 2026-12-25

Minor release **Fractalpus v3.2.0** (Wave 5 + README Mega Overhaul, 8 merged PRs since `v3.1.0` @ `917d9c4ef4e114f6685f1eb17656d1caf23174c1` -> `572799f0ad9c0824a3f4689a3436fb68ad48ad8f`: `90 files changed, +29,652 / -3,233` lines).

### Added, Changed & Fixed (Wave 5 + README Mega Overhaul)
- **v3.x Visual Studio (`#1646`, `65f86d2`, `#1610`):** Shipped 11 modernized dark/light animated & hero SVGs across `assets/**` (`11/11` `VisualPrGate` PASS at `$0.00`).
- **Frontier Singularity Triad (`#1664`, `55fd972`, `#1644/#1653/#1654/#1655`; `#1674`, `536d095`):** Shipped the uncheatable `v3.N` vs `v3.N+1` Multi-Domain Holdout Arena (`scripts/singularity_arena.py`) and Autonomous Friction-to-PR Immune System (`scripts/friction_to_pr.py`, `docs/SINGULARITY-ARENA.md`), with zero `sys.path` mutations.
- **`<45s` AST-Incremental & `<30s` Docs/Release Fast-Path PR CI (`#1669`, `540e44d`, `#1640/#1598/#1656/#1657/#1658/#1661`):** Shipped `RepoGraph.fast_impact_tests` (`0.13s` cold), parallel static gate, dynamic shard matrix, and `<30s` `docs_release_fast` PR CI routing.
- **Living RSI & SmartScripts Mastery (`#1660`, `4489c77`, `#1643/#1583/#1584/#1585/#1591/#1628`):** Shipped `rsi cycle` wheel packaging, `rsi consult` disk fallbacks & index sync, `TelemetryMiner` Wave 1–4 schema alignment, positive `rsi propose` audit events, and live Jev motif labeling.
- **Bulletproof Bus Supervisor (`#1667`, `edda717`, `#1641/#1650-#1652/#1665/#1586/#1593/#1597/#1600/#1601/#1604`):** Added `>180s` subtree stall detector, background-task awareness, `cmd_launch` default `resolved_cwd`, repeatable `--manifest` status, non-editable wheel module aliasing, and unified `1–10`-file sniper pulse.
- **Zero-Friction Downstream UX, CUL Visual QA & Jev Facades (`#1666`, `570b2bf`, `#1642/#1602/#1626/#1627/#1629-#1635`):** Delivered `v3-doctor` 0-WARN day-1 onboarding, human Dad-Mode `v3-status`, real `cul visual-qa` Playwright pipeline + `95x+` `VisualPrGate` speedup, public `fractalpus.jev_adapter` / `fractalpus.jev_receipts` facades, auto-resize/chunked Jev vision, and conformal `jev calibrate`.
- **Flagship `README.md` & Lean `llms.txt` Mega Overhaul (`#1681`, `572799f`, `#1608/#1611/#1612/#1613/#1638/#1639`):** Museum-grade Dark/Light hero, `0/28` table overflows, 10 collapsed reference vaults, and high-SNR `llms.txt` (`-58.5%` bytes).

### Verified Fast Delta Gate & `SingularityArena` Receipts (`572799f` / `570b2bf`)
- **Fast Delta Gate (`14/14 PASS` in `65.71s` on `572799f`):** `borax_stub_audit --strict` `104/104 WIRED_LIVE` (`0` alarms), `anti_theater_guard --strict` `0` findings, `check_public_hygiene` `1,040` files / `0` findings / `doc_sync_ok=true`, `immutable_rails --self-check` `32/32` PASS, `clean_room_acceptance --strict-release-gate --live` `34.92s`, `capabilities --verify-live` `1441.28ms` (`17 LIVE + 6 UNIT`, `0 FAILED`), `status` `184.26ms`, live Jev text `182.85ms` / vision `130.47ms`, live `cul_cli.exe` `16.67ms`.
- **Live `SingularityArena` (`v3.1.0 -> 570b2bf`):** `PASS` (`13/13 = 100%`), wall clock `29.77s -> 28.35s`, Domain 1 `0.80x`, `d1_status_median_ms` `381.09 -> 289.31ms`, `d2_memory_rollup_rps` `1751.3 -> 1882.07 rec/s`.

## [3.1.0] - 2026-12-25

Minor dogfooding & hardening release **Fractalpus v3.1.0** (Wave 4, 5 merged PRs since `v3.0.0` @ `cf9d9289093bc719e1c7be9a9c9c7075bb195de6` -> `917d9c4ef4e114f6685f1eb17656d1caf23174c1`: `45 files changed, +6,637 / -243` lines).

### Added, Changed & Fixed (Wave 4)
- **Adaptive Topology (`#1596`, `8cec55e`, closes `#1565`, `#1580`, `#1581`, `#1582`):** Direct `L1 chief_of_staff` merge/tag/release/upgrade/hook-sync operations + widened `<=10`-file 1-hop snipers (`topology.sniper_max_files`).
- **Worktree Hygiene & CLI Ergonomics (`#1592`, `936572e`, closes `#1567`, `#1573`, `#1574`, `#1575`):** Pure-Python linked-worktree `.ops/` config inheritance (`resolve_primary_repo_root`), `ci_router` test isolation, harmonized `fractalpus bus` CLI flags (`--registry-out`, `--repo-root`), and `fractalpus board pr-closes`.
- **Fast CI & `<3m` Release Pipeline (`#1594`, `627caa5`, closes `#1569`, `#1570`, `#1571`, `#1572`):** `120x` `memory_rollup` speedup, `.ops/fractalpus.json` test override isolation guard, and `release.yml` CI Fast-gate SHA reuse skipping redundant pytest on already-green commits.
- **Live RSI, SmartScripts & `AGENTS.md` Lockstep (`#1599`, `a2bf0e8`, closes `#1568`, `#1576`, `#1577`, `#1578`, `#1579`, `#1587`, `#1588`, `#1589`, `#1590`):** Live RSI/SmartScripts/GEPA dogfood fixes (`reflective_mutator`, `retire`, `telemetry_miner`, `smartscripts` miner/recorder/compiler) and byte-exact `templates/AGENTS.project.md.tmpl` / `scripts/migrations.py` lockstep suite.
- **`fractalpus status` Fast-Path Perf Fix (`#1636`, `917d9c4`, closes `#1625`):** Rejected dunder lookups (`__path__`) in `fractalpus/cli.py:__getattr__` (eliminating eager 403 KB `fractalpus_cli.py` compilation on `from fractalpus.cli import main`) and raised `fractalpus/status_reader.py` `THREADPOOL_MIN_FILES` from `4` to `64`, cutting `python -B -m fractalpus status` from `641.73 ms` down to `192.23 ms` (`~3.3x` faster).

### Verified Fast Delta Gate Receipt (`14/14 PASS` in `64.57s` on `917d9c4`)
- **`borax_stub_audit --strict`:** `99/99` `WIRED_LIVE`, `0` dead shelfware, `0` alarms.
- **`anti_theater_guard --strict`:** `0` findings.
- **`check_public_hygiene`:** `1,014` files scanned, `0` findings, `doc_sync_ok=true`.
- **`immutable_rails --self-check`:** `32/32` PASS.
- **Regression NCs:** All 5 (`NC-RSI-1`, `NC-RSI-2`, `NC-RAIL-02/03/05`, `NC-P5-01`, `NC-P5-02`) PASS.
- **`clean_room_acceptance --strict-release-gate --live`:** `36.49s`, `gate_passed=true`, `pip_dir_pollution=false`.
- **`capabilities --verify-live`:** `949.53 ms` warm (`447.2 ms` internal probes, `16 LIVE_VERIFIED`, `0 FAILED`, vs `1,447.6 ms` in `v3.0.0`).
- **`status` SLA:** `192.23 ms` (`python -B -m fractalpus status`, `259.64 ms` warm script CLI; vs `267.08 ms` in `v3.0.0` and `641.73 ms` pre-`#1636`).
- **Live Jev (`jev-1.16.0`):** text `152.44 ms`, 512x512 vision `156.28 ms`, `matches_raw_bytes=true`.
- **Live `cul_cli.exe`:** `16.68 ms`, `windows_live=true`.
- **Targeted Wave 4 `pytest`:** 15 test suites `487 passed` + `95 passed` on `#1636` suites.

## [3.0.0] - 2026-12-25

SemVer-major release **Fractalpus v3.0.0 — The Collective Intelligence Singularity & Living RSI Organism** (Waves 1–3.1b, 17 merged PRs since `v2.15.0` @ `af637f6`: `#1513`–`#1518`, `#1535`–`#1538`, `#1556`–`#1558`, `#1560`–`#1563`).

### Added & Changed (Waves 1–2 + Wave 3.1b Hardening)
- **Hooks, Safety & Envelope Parity (`#1515`, `#1561`):** Shared `_hook_envelope.py` + quote-aware `_shell_split.py`, 12 synced hooks with SHA-256 parity, ReDoS/safety hardening, and an offline contract parity suite.
- **Living Autonomous RSI Organism & Immutable Rails (`#1518`, `#1562`):** Bi-temporal Causal Graveyard v2 with fail-closed `NC-RSI-1` receipt SHA verification, SmartScripts JIT v3.0 with commit-point OSR deopt & `NC-RSI-2` live-provenance enforcement, and AST-backed `fractalpus.rsi.immutable_rails` (`32/32` self-check PASS, wired into `merge_train`, `release_train`, `autopr`, `rsi_propose`, and CI).
- **Collective IQ Singularity & Evolving Specialization (`#1513`, `#1558`, `#1458`):** `RoleBoundaryFirewall`, `SelectionReceiptV1`, CoDel+AIMD+USL adaptive gears, `ShiftCapsuleV1`, unified `S*` speculative races (`RT-P3-04` hardened), CRDT blackboard, and single-writer `org_bus` + `<2s` parallel `bus status` (`#1537`).
- **MAX CUL & Full Jeverage (`#1514`, `#1516`, `#1536`, `#1556`):** Real Windows Rust `cul_cli.exe` (`windows_live`, `10.74ms` status), Playwright/CUL 5-stage Visual QA + SSRF exit-2 enforcement, hash-chained `.ops/jev_receipts.jsonl` with raw-HTTP-byte `response_sha256` verification (`matches_raw_bytes=true`), conformal/Brier calibration, streaming `TrainGraph`, and `512x512` RGB PNG vision auto-padding (`157ms` text / `144ms` vision live).
- **Clean-Room UX, Unified CLI & Release Pipeline (`#1517`, `#1535`, `#1536`, `#1561`, `#1563`):** Unified CLI hub (`fractalpus status` `267ms < 300ms` SLA, `capabilities --verify-live` `1,448ms < 1,950ms` SLA with 23/23 probes and `NC-P5-01` stale-lockfile exit 1, `doctor` with `NC-P5-02` corrupt-plugin detection), strict `--live` clean-room acceptance (`31.8s`, zero repo `pip/` pollution), `templates/*` wheel packaging fix, and xdist release pytest.

### Removed (SemVer-Major Borax Purge — `#1514`, `#1517`, `#1535`, `#1536`, `#1538`, `#1560`)
- Removed Web Cockpit UI (`fractalpus/cockpit/`, `-5,458 LOC`) and matching docs.
- Purged 20 legacy shims and purged/relocated 13 `test_only` scripts; restored `borax_stub_audit.py --strict` (`99/99 WIRED_LIVE`, `0` dead shelfware, `0` alarms).

### Verified Deltas vs `v2.15.0` (`af637f6` -> `fbcf34e`)
- **Diff:** `540 files changed, +112,837 / -58,941` lines across 17 PRs (`#1513`–`#1563`).
- **Modules:** Production Python modules (`fractalpus/`, `scripts/`, `hooks/`): `205 -> 178` (`-27` net consolidated/purged); test modules: `386 -> 413` (`+27`).
- **Delta Gate (`60.65s`, `14/14` PASS on `fbcf34e`):** `borax_stub_audit --strict` (`99/99`, `0` alarms), `anti_theater_guard --strict` (`0` findings), `check_public_hygiene` (`1,008` files, `0` findings), `immutable_rails --self-check` (`32/32`), all 7 previously-failed `MAG-01` NCs closed, `clean_room_acceptance --strict-release-gate --live` (`31.78s`, `gate_passed=true`), `capabilities --verify-live` (`19.52s -> 1.45s`, `~13.5x` faster), `status` (`330ms -> 267ms`), live Jev text (`157ms`) + 512x512 vision (`144ms`, `matches_raw_bytes=true`), and live `cul_cli.exe` (`10.74ms`, `windows_live=true`).

## [2.16.0] - 2026-12-25

Minor dogfood release shipping the 10 merged Living Organism Waves 1–2 PRs while Wave 3.1b closes the remaining `v3.0.0` P0/NC remediation items.

### Added & Changed
- `#1513` (`cd1a3fe`): `feat(collective-iq): Wave 1.5 specialization, routing/gears, capsules, races & CRDT blackboard (#1491)`
- `#1514` (`24fffa2`): `feat(cul): MAX CUL v3 runtime, visual QA, Web RAG & Borax purges (#1488)`
- `#1515` (`ecc02c5`): `feat(hooks): Wave 1.1 envelope sync, safety/topology hardening & offline parity suite (#1487)`
- `#1516` (`c0b8166`): `feat(v3): Full Jeverage hash-chained receipt ledger, conformal/Brier calibration & streaming TrainGraph (#1489)`
- `#1517` (`01d49f6`): `feat(v3): uncheatable eval arena (9 P0 fixes), AST-incremental CI, worktree_ops, live probes & Cockpit/orphan Borax purge (#1485 #1492)`
- `#1518` (`4e0f978`): `feat(rsi): Wave 1.4 Living Autonomous RSI Organism — Immutable Rails, Graveyard v2, SmartScripts JIT v3.0 & Empirical GEPA/AutoPR (#1490)`
- `#1535` (`705fc5c`): `docs(v3): sync skills, done.schema.json, AGENTS.tmpl & purge Web Cockpit UI docs (#1521)`
- `#1536` (`9d86db0`): `feat(v3): Unified v3.0.0 CLI Hub, Live Jev 512x512 Vision Padding & 20-Shim Borax Purge (#1520)`
- `#1537` (`c0fa346`): `feat(v3-w2-1): Single-Writer org_bus + Supervisor + Board Hub Integration & Parallel <2s bus status (#1519)`
- `#1538` (`fdd6be6`): `ci(borax): restore --strict on borax_stub_audit.py (#1485)`

## [2.15.0] - 2026-12-24

Major reliability, capability-discovery, and cross-harness parity release spanning Waves 1–6: terminal-state wake semantics, 8-state capability discovery, SmartScripts, shift succession with zero-deadlock RED allowlists, GitHub Project v2 lifecycle sync, Claude Code + ChatGPT Codex cross-family peer review, DRY bidirectional onboarding, 4-shard CI speedup, and hardened guardrails.

### Added
- **8-State Capability Discovery (`fractalpus capabilities`):** Added structured 8-state capability discovery, SmartScripts, and Jev System-1 value gating for fast, deterministic capability routing.
- **GitHub Personal-Account & Project v2 Lifecycle Sync (`gh_board`):** Added `gh_board` support for personal-account repositories and GitHub Projects v2 lifecycle synchronization.
- **Cross-Family Peer Reviewer Parity (`peer_reviewer`):** Added Claude Code + ChatGPT Codex cross-family peer reviewer parity in `peer_reviewer` for independent adversarial review.
- **DRY Bidirectional Agent-Native Onboarding (`AGENT-ONBOARDING-INTERVIEW.md`):** Added `AGENT-ONBOARDING-INTERVIEW.md` and Session Zero handoff for streamlined, bidirectional agent-native onboarding.
- **Dual-Mode Clean-Room Acceptance (`clean_room_acceptance.py`):** Added dual-mode clean-room acceptance verification alongside a 4-shard CI `Fast gate` speedup.

### Changed
- **Terminal-State Wake Semantics & Durable Inbox:** Upgraded wake semantics for terminal states, added a full durable inbox (eliminating 240-char truncation loss), and enabled automatic `watch` recovery.
- **Shift Succession & `pcp_card` Custody:** Improved shift succession with a zero-deadlock RED allowlist and explicit `pcp_card` custody handoffs.
- **Hardened Guardrails & Fast Paths:** Added a hard no-blind-timer `schedule()` hook, fail-fast `watch` behavior, and a `1-3` file `launch-sniper` fast path.
- **Version Bump:** Bumped package and plugin version from `2.14.0` to `2.15.0`.

## [2.14.0] - 2026-12-22

Recommended defaults & builder-ready release shipping tiered model defaults, unlimited default fan-out caps, per-tier `shift_budgets.by_level` overrides, overhauled README/agent docs inviting builders & contributors, plus CI anti-theater enforcement, worktree-reaper safety, judge mutation testing, CUL anti-theater fixes, and Race #1/#2 router calibration.

### Added
- **Per-Tier `shift_budgets.by_level` Overrides (`#1456`, `b88f681`):** Added `by_level` override support (case-insensitive `L0`, `L1`, `L2`, `L3`, `worker`) across `scripts/config_loader.py`, `fractalpus.config.schema.json`, `scripts/fractalpus_cli.py` (`doctor` validation), and `hooks/shift_staleness_guard.py` (level-aware alert banner & self-tests).
- **CI Anti-Theater Guard (`#1424`, `#1434`):** Wired `scripts/anti_theater_guard.py --strict` into CI `Fast gate`.
- **Judge Mutation Testing Suite (`#1442`, `#1448`):** Added `tests/test_judge_mutation.py` proving 5/5 mutation kill-rate against disabled core mechanisms.
- **Race-to-Router Ingest & Calibration (`#1428`, `#1429`, `#1439`, `#1455`):** Added `scripts/dispatch_topology_router.py`, `scripts/heterarchy_replay.py`, `scripts/race_to_router_ingest.py`, and calibrated `rule_coupled_medium_risk_4tier` from the real Race #1 + Race #2 crossover.
- **Worktree Reaper `--max-remove` & Self-Removal Protection (`#1423`, `#1440`, `#1447`):** Added bounded reaping and protected `current_repo_root` / `cwd` from self-removal.

### Changed
- **Recommended Default Model Tiers:** Updated canonical `fractalpus.config.json` (and fallbacks) to `l0: gemini-4-neon-high`, `l1: gemini-helium-high`, `l2: gemini-helium-medium`, `l3: gemini-helium-medium`, and `l3_subagent`/`worker`/`subagent: gemini-helium-low`.
- **Default Turn Budgets:** Set lower-tier defaults to `yellow_turns: 150` / `red_turns: 240` and `by_level.L0` to `yellow_turns: 300` / `red_turns: 450`.
- **Unlimited Default Fan-Out Limits:** Confirmed `max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, and `max_subagents_per_l3` default to `null` (unlimited).
- **README & Agent Docs Overhaul:** Updated `README.md`, `docs/AGENT-SETUP.md`, and `llms.txt` for `v2.14.0` with a clear defaults table and a builder/contributor invitation section.

### Fixed
- **CUL Anti-Theater Fixes (`#1450`, `#1454`):** Removed hardcoded `foreground_interference=0`, fake `time.sleep(0.03)`, and false `"live_verified"` labels; added `verification_level`.
- **Forbidden `sys.path.insert` Removals (`#1435`, `#1453`):** Cleaned `scripts/graveyard_recall.py` and `scripts/race_to_router_ingest.py`.
- **Version Bump:** Bumped package and plugin version from `2.13.0` to `2.14.0`.

## [2.13.0] - 2026-12-21

Minor release spanning 33 merged PRs since `v2.12.0`, shipping the Addendum IV Octopus Cycle integrator CLI, Addendum V `--topology heterarchy` with `DecisionLease` and `topology_race.py`, and Addendum VI execution-trace scoring with 3-arch judge mutation tests, real counterfactual ablation, and `live_topology_race.py`.

### Added
- **Addendum IV Octopus Cycle Integrator CLI (`#1403`, `#1408`, `6e88fb0`):** Added the Addendum IV Octopus Cycle integrator CLI.
- **Addendum V Heterarchy Topology, `DecisionLease` & `topology_race.py` (`#1227`, `#1411`, `#1412`, `#1414`, `1c220d7`, `ad20e75`, `43ec376`):** Added `--topology heterarchy`, the `DecisionLease` context-manager engine (`heterarchy_lease`), and the three-way `topology_race.py` CLI wired to `DecisionLease`.
- **Addendum VI Live Topology Race Harness (`#1417`, `#1420`, `f323da7`):** Added `live_topology_race.py`, a real 3-way live engineering race harness.
- **Frontier, Holdout Gate, Rotation & CUL Tooling (`#1359`, `#1360`, `#1365`, `#1367`, `#1371`, `#1379`, `#1380`, `#1381`, `#1382`, `#1383`, `#1384`, `#1385`, `#1387`, `#1388`, `#1394`, `#1395`, `#1402`, `#1405`, `#1406`, `#1407`):** Shipped Possibility Frontier scanner, frontier holdout pack & receipt-bound promotion gate, uncapped parallel-agent defaults, deterministic `merge_queue_drain` CLI, rotation handoff ACK & descendant smoke guard, CI failure classifier, scar-to-bench draft compiler, release-train readiness verdict & wheel SHA-256 check, Merge Radar verifier & live JSON channel, autonomous experimental scientist CLI, zero-trust co-swarm policy check, graveyard discovery & scout brief injector, and Grand Experiment v2.12.0 vs HEAD report.

### Fixed
- **Addendum VI Execution-Trace Scoring & 3-Arch Judge Mutation Tests (`#1415`, `#1418`, `ad04dd4`):** Updated `topology_race.py` to score from execution traces and mutation-test the judge across 3 architectures.
- **Real Counterfactual Ablation (`#1419`, `460740b`):** Replaced the hardcoded `_ablated_result` stub with real counterfactual execution.
- **`topology_race` Module Reuse & Runtime Fixes (`#1227`, `#1421`, `480eeb1`; `#1361`, `#1393`, `#1404`):** Reused `sys.modules` entry in `_load_module_from_path`, fixed `jev-watch` `replay_pending limit=0`, guarded against bare `scripts` imports under `PYTHONPATH=''`, and restored `swarm{action:add` token in `l2.md`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.12.0` to `2.13.0` (33 merged PRs since `v2.12.0`).

## [2.12.0] - 2026-12-21

Minor release shipping parallel side-by-side main-vs-PR CDP tab diff runner, 10-variant real-browser counterfactual harness, dry-run/gated harvester draft-actions, and 33 Astra scars wired into the generational RSI benchmark with strict rubric schema enforcement.

### Added
- **Parallel Side-by-Side CDP Tab AB-Diff Runner (`#1340`, `#1346`, `0f6332f`):** Added parallel side-by-side main-vs-PR real-browser CDP tab diff runner with 4 Astra Pass-1 P1 fixes.
- **Harvester Dry-Run Draft-Actions & Gated `--apply` (`#1348`, `#1349`, `ea0c800`):** Added dry-run draft-actions JSON plan and gated `--apply` with 5 Astra Pass-1 P1 fixes.
- **Generational RSI Benchmark 33 Astra Scars & Strict Rubric (`#1347`, `#1350`, `f19bd8b`):** Wired 33 Astra scars into generational benchmark and enforced strict rubric schema.
- **10-Variant Real-Browser Counterfactual Harness (`#1331`, `#1345`, `6d6c7f2`):** Added 10-variant real-browser counterfactual harness and CLI.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.11.1` to `2.12.0`.

## [2.11.1] - 2026-12-21

Patch release wiring live CDP HTTP discovery in `cmd_cul_dispatch`, honest hidden-control/structural preview labeling, Pass-1 Astra core-code effort floor/receipt surfacing, and gated `bus-rotate` retirement safety.

### Added
- **Live CDP HTTP Discovery in `cmd_cul_dispatch` (`#1318`, `#1320`, `6d2bd67`):** Wired live CDP HTTP discovery backend in `cmd_cul_dispatch`.
- **Astra Pass-1 Core-Code Effort Floor (`#1322`, `#1326`, `ae106da`):** Enforced Pass-1 core-code effort floor and surfaced effort receipts.

### Fixed
- **CUL Hidden Control & Structural Preview Labeling (`#1324`, `#1325`, `b12aa8c`):** Detected hidden controls and labeled structural previews honestly.
- **Gated `bus-rotate` Retirement (`#1323`, `#1327`, `24a5d6a`):** Gated retirement on valid handoff, successor ACK, and descendant error checks.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.11.0` to `2.11.1`.

## [2.11.0] - 2026-12-21

Minor release shipping `_sibling_loader` migration completion and inline bootstrap hardening, `borax_stub_audit` loader adoption, and `cul`/`culd` `ActionChannelRouter` + `SW_SHOWNOACTIVATE` performance/smoke improvements across Waves 91–96.

### Fixed
- **Inline `_sibling_loader` Bootstrap Hardening (`#1189`, `#1194`, `a8d72c1`):** Hardened inline `_sibling_loader` bootstrap with cache reuse and rollback across scripts.
- **Visible Multi-HWND Foreground Steal Fix (`#1191`, `#1197`, `8e78fdf`):** Fixed `SW_SHOWNOACTIVATE` foreground steal and lifted visible multi-HWND benchmark throughput to 5.5 kHz.

### Added
- **`ActionChannelRouter` & `PostMessageW` Protocol (`#1158`/`#1167` `c6c944e`, `#1169`/`#1174` `a5bfc07`, `#1179`/`#1186` `8d9491a`):** Added `ActionChannelRouter` with foreground-steal gating, public API routing tests, and `culd` `PostMessageW` (`BM_CLICK`/`WM_CHAR`) protocol support.
- **`culd` & Visible-Window Smoke/Benchmark Coverage (`#1192`/`#1196` `c65a1e6`, `#1180`/`#1187` `c9beba0`, `#1170`/`#1175` `c9fb52c`):** Added `ActionChannelRouter` E2E smoke test, concurrent visible `SW_SHOWNOACTIVATE` 4/8 HWND benchmark, and `PostMessageW` vs UIA probe.

### Changed
- **`_sibling_loader` Adoption Complete (Scripts & Tests):** Migrated `borax_stub_audit`, `baseline_scorer`, `behavioral_crosscheck`, `blind_excerpt`, `check_public_hygiene` (`#1149`/`#1156` `616e850`), `fact_card`, `gear_shifting`, `jev_adapter`, `memory_rollup`, `mutation_check` (`#1150`/`#1154` `91a0fef`), `rolling_ledger`, `rsi_lesson_registry`, `upgrade_lock`, `worktree_gc`, `org_vitals` (`#1151`/`#1157` `c39bf08`), `config_loader` and summary tests (`#1161`/`#1164` `1e2c0c5`, `#1162`/`#1172` `1fccefe`), guard tests (`#1163`/`#1165` `59aad89`), and rsi/dogfood/wave/v2 test suites (`#1176`/`#1183` `5b7ce0b`, `#1177`/`#1184` `10e4e91`, `#1178`/`#1185` `64353e9`).
- **Honesty Ladder Receipts:** Refreshed Honesty Ladder docs with Wave 8 (`#1181`/`#1182` `ebf53c7`), Wave 9 (`#1193`/`#1195` `768c8af`), and Wave 10 (`#1200`/`#1201` `58c1025`) receipts.
- **Version Bump:** Bumped package and plugin version from `2.10.1` to `2.11.0`.

## [2.10.1] - 2026-12-21

Patch release shipping the `#931` hook fix for snake_case `conversation_id` in `hooks/fractal_topology_guard.py` and compact `--summary` CLI ergonomics across Waves 55–61.

### Fixed
- **Topology Guard Hook (`#931`):** Resolved snake_case `conversation_id` in `hooks/fractal_topology_guard.py` (`#921`).

### Added
- **Compact `--summary` Ergonomics (Waves 55–61):** Added `--summary` compact output flags across `jev-watch` (`#937`), `jev-gates` (`#935`), `repo-graph` (`#934`), `quick-onboard` (`#933`), `pcp-engine` (`#932`), `org-vitals` (`#923`), `ci-router` (`#924`), `check_public_hygiene` (`#922`), `blind-excerpt` (`#917`), `gh-board` (`#918`), `memory-rollup` (`#914`), `behavioral-crosscheck` (`#915`), `mutation_check` (`#910`), `fact-card` (`#906`), `fast-gate-local` (`#901`), and `rolling-ledger` (`#897`).

### Changed
- **Version Bump:** Bumped package and plugin version from `2.10.0` to `2.10.1`.

## [2.10.0] - 2026-12-21

Minor release shipping the critical `#875` L3 `invoke_subagent` hook fix and compact `--summary`/`--quiet`/`--only-*` CLI ergonomics across Waves 49–54.

### Fixed
- **L3 Hook Classification (`#875`):** Avoided misclassifying L3 `invoke_subagent` workers as L0 on `edit_file` (`#866`).

### Added
- **Compact `--summary` / `--quiet` / `--only-*` Ergonomics (Waves 49–54):** Added `--summary`, `--quiet`, `--only-violations`, `--only-warnings`, `--only-active`, `--show-overrides`, `--json-summary`, `--format {json,table}`, `--baseline-diff`, and `--dry-run` compact outputs across `borax-stub-audit` (`#892`), `baseline-scorer` (`#891`), `worktree-gc` (`#886`), `rsi-metrics` (`#890`), `live-activation-verify` (`#884`), `oss-shield` (`#885`), `merge-train` (`#877`), `config-loader` (`#874`), `hygiene` (`#876`), `ci-router` (`#873`), `org-vitals` (`#872`, `#862`), `bus` (`#864`), `alchemy-grid` (`#865`), `gear-shifting` (`#863`, `#854`), `release-train` (`#857`), `ci_local` (`#861`), and `jev-gates` (`#855`).

### Changed
- **Version Bump:** Bumped package and plugin version from `2.9.1` to `2.10.0`.

## [2.9.1] - 2026-12-21

Patch release resolving `v2.9.0` release-test parity and shipping follow-up CI/vitals improvements (`#808`, `#814`, `#815`, `#816`).

### Added
- **CI Local Delta (`#808`):** Added `--compare-summary` markdown delta output to `ci-local` (`#805`).
- **Org Vitals Summary (`#815`):** Added `--json-summary` compact KPI output for shift handoffs (`#810`).

### Fixed
- **Release Parity (`#814`):** Updated `llms.txt` to `2.9.0` and wired release parity check into CI (`#809`).
- **Dynamic Version Parity Test (`#816`):** Dynamically asserted `pyproject.toml`, `plugin.json`, and `CHANGELOG.md` version parity in `tests/test_org_bus_lifecycle.py`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.9.0` to `2.9.1`.

## [2.9.0] - 2026-12-21

Minor release shipping **Wave 39 RSI** (`#794`, `#795`, `#796`).

### Added
- **Wave 39-A (`#794`, `#791`):** Uploaded advisory `ci-local-receipt.json` artifact in fast-gate CI.
- **Wave 39-B (`#796`, `#792`):** Added actionable remediation hints to `org-vitals` JSON and CLI alarm output.
- **Wave 39-C (`#795`, `#793`):** Added deterministic `--baseline-eval` evaluator to `alchemy-grid`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.8.0` to `2.9.0`.

## [2.8.0] - 2026-12-21

Minor release shipping **Waves 36 & 37 RSI** (`#775`, `#776`, `#777`, `#781`, `#782`, `#783`).

### Added
- **Wave 36-A (`#775`, `#771`):** Dogfooded `--run-tests` in the advisory fast-gate `ci-local` step.
- **Wave 36-B (`#776`, `#772`):** Added `status` field to `--json` receipt and hardened base-ref auto-detect in `ci-local`.
- **Wave 36-C (`#777`, `#773`):** Added `--receipt`, `--seed`, and `--verify-cross-seed` CLI flags to `alchemy_grid`.
- **Wave 37-A (`#781`, `#778`):** Dogfooded `--json` receipt in the advisory fast-gate `ci-local` step.
- **Wave 37-B (`#783`, `#780`):** Added receipt schema metadata and `--output-json` to `ci-local`.
- **Wave 37-C (`#782`, `#779`):** Added multi-seed eval isolation suite runner to `alchemy-grid`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.7.0` to `2.8.0`.

## [2.7.0] - 2026-12-21

Minor release shipping **Waves 34 & 35 RSI** (`#762`, `#763`, `#764`, `#768`, `#769`, `#770`).

### Added
- **Wave 34-A (`#762`, `#758`):** Wired `--baseline origin/main` elegance delta with shallow-clone fallback in CI.
- **Wave 34-B (`#764`, `#759`):** Enforced `PublicWorldView` in `execute_probe_dsl` and discovery harness (`alchemy-grid`).
- **Wave 34-C (`#763`, `#760`):** Added advisory registry and worktree hygiene check in `org_vitals`.
- **Wave 35-A (`#768`, `#765`):** Wired advisory registry/worktree hygiene check into `fractalpus doctor`.
- **Wave 35-B (`#770`, `#766`):** Added safe `--run-tests` changed unit test runner to `fractalpus ci-local`.
- **Wave 35-C (`#769`, `#767`):** Added deterministic world-seed reproducibility and evaluator-separation receipt helper in `alchemy_grid`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.6.0` to `2.7.0`.

## [2.6.0] - 2026-12-21

Minor release shipping **Wave 33 RSI** (`#755`, `#756`, `#757`).

### Added
- **Wave 33-A (`#757`, `#752`):** Wired advisory `org_vitals` check into `fractalpus doctor`.
- **Wave 33-B (`#756`, `#753`):** Added `--baseline` elegance delta scoring to `fractalpus ci-local`.
- **Wave 33-C (`#755`, `#754`):** Sealed hidden mechanism attributes behind `PublicWorldView` in `alchemy-grid`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.5.0` to `2.6.0`.

## [2.5.0] - 2026-12-21

Minor release shipping **Wave 32 RSI** (`#748`, `#749`, `#750`).

### Added
- **Wave 32-A (`#748`, `#747`):** Exposed `fractalpus vitals` enhancements for live organizational vitals reporting.
- **Wave 32-B (`#749`, `#745`):** Added `assert_no_owned_glob_overlaps` guard to prevent disjoint ownership collisions.
- **Wave 32-C (`#750`, `#746`):** Added `ci-local --github-summary` to emit Markdown step summaries to `GITHUB_STEP_SUMMARY`.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.4.0` to `2.5.0`.

## [2.4.0] - 2026-12-21

Minor release shipping **Wave 31 RSI** (`#741`, `#742`, `#743`).

### Changed
- **Wave 31-A (`#741`, `#740`):** Dogfooded `fractalpus ci-local --changed --elegance` in the CI `fast-gate` workflow.
- **Version Bump:** Bumped package and plugin version from `2.3.0` to `2.4.0`.

### Fixed
- **Wave 31-B (`#742`, `#739`):** Added cross-process lockfile and pip debris hygiene in `upgrade`.
- **Wave 31-C (`#743`, `#738`):** Exempted `chief_of_staff` release prep from the L1 zero-child hard block.

## [2.3.0] - 2026-12-21

Minor release shipping **Wave 30 RSI** (`#734`, `#735`, `#736`).

### Added
- **Wave 30-A (`#736`, `#731`):** Integrated `elegance_gate` into `ci_local` fast-gate (`--elegance` / `--elegance-strict`) with unit tests.
- **Wave 30-C (`#735`, `#733`):** Exposed unified `fractalpus ci-local` and `fractalpus elegance` CLI subcommands with README docs and tests.

### Fixed
- **Wave 30-B (`#734`, `#732`):** Hardened incremental AST CI test selector for re-exports, deleted files, and fallback edge cases.

### Changed
- **Version Bump:** Bumped package and plugin version from `2.2.0` to `2.3.0`.

## [2.2.0] - 2026-12-21

Minor release shipping **Wave 29 RSI** (`#727`, `#728`, `#729`).

### Added
- **Wave 29-B (`#727`, `#725`):** Incremental AST-based CI test selector for faster targeted validation.
- **Wave 29-C (`#728`, `#726`):** Zero-dependency AST elegance gate.

### Changed
- **Wave 29-A (`#729`, `#724`):** Exempted `chief_of_staff` release/board ops and aligned Helium-low defaults.
- **Version Bump:** Bumped package and plugin version from `2.1.0` to `2.2.0`.

## [2.1.0] - 2026-12-21

Minor release shipping **Wave 28 RSI & Autonomous Capability Discovery** (`#720`, `#721`, `#722`) with `78/78 WIRED_LIVE` (`0 P0 / 0 P1`) Borax parity and `42` top-level CLI commands.

### Added
- **Wave 28-C (`#722`, `#719`, Epic `#328` / Mega-Epic `#318`):** Added **Autonomous Capability Discovery & Cross-Harness Portability** (`fractalpus/capability_discovery.py`, `fractalpus discover` CLI subcommand, `docs/CROSS_HARNESS_DISCOVERY.md`): safe zero-leakage environment/harness/toolchain probing (`antigravity`, `codex`, `claude-code`, `cursor`, `gemini-cli`, `opencode`), deterministic research-to-primitive gap analyzer, and idempotent cross-harness bridge generation with `--dry-run` and `--check` drift verification (`exit 2` on drift); updated live CLI command count parity (`41 -> 42`).

### Fixed
- **Wave 28-A (`#720`, `#717`, Epic `#313`):** Fixed `bus watch --manifest` false-positive `INVALID_DONE` mismatches by normalizing `"done"`/`"completed"` case-insensitively, adding non-strict sentinel tolerance for omitted `completed_utc` / sibling `deliverable.md`, and surfacing exact diagnostic failure reasons in `INVALID_DONE(...)` supervisor events while preserving strict fail-closed validation.

### Changed
- **Wave 28-B (`#721`, `#718`, Epic `#317`):** Extended declared `--sniper` guard exemptions (`sniper: true` + declared `sniper_files`) cleanly to both `L1` and `L2` in `hooks/fractal_topology_guard.py` (exempting declared L1 snipers from L1's 8-shell-command cap, `[L1-EXEC GUARD]`, and declared-file edit blocks while keeping non-sniper L0/L1 and undeclared files strictly locked), and refined `HOLLOW_TELEPHONE_CHAIN` in `scripts/org_vitals.py` to exempt strict-topology single-PR lanes with `>= 2` parallel leaf subagents while preserving detection of true 1x1x1 hollow chains.
- **Version Bump:** Bumped package and plugin version from `2.0.1` to `2.1.0`.

## [2.0.1] - 2026-12-21

Patch release shipping **Wave 27 RSI Field-Hardening** (`#713`, `#714`, `#715`).

### Fixed
- **Wave 27-A (`#713`, `#710`):** Fixed `_watch_parent_cid` ignoring `--only-done`/`--stall-seconds`/`--swarm-idle-grace` (eliminated false `STALL_DELIVERY_FAILURE` while children await background tasks), added `*/pcp_card.json` discovery, and filtered ghost empty rows in `bus status`.
- **Wave 27-B (`#714`, `#711`):** Fixed false-positive `L0 must not edit` guard blocks on PowerShell here-strings and read-only temp redirects while keeping real mutation blocks airtight.

### Changed
- **Wave 27-C (`#715`, `#712`):** Added `"hydrogen"` to `banned_models.universal_substrings` in public `fractalpus.config.json` and canonical fallbacks/template, aligned pure-Helium eco defaults (`l1/l2=gemini-helium-medium`, `l3/worker/subagent=gemini-helium-low`), and upgraded `fractalpus upgrade --latest` to install directly from SHA256-verified GitHub Release `.whl` + `SHA256SUMS.txt` (with fail-closed mismatch rejection and `git+https` fallback).
- **Version Bump:** Bumped package and plugin version from `2.0.0` to `2.0.1`.

## [2.0.0] - 2026-12-21

Major release shipping **Wave 25 (`v2.0.0` Core)** and **Wave 26 (Field Reliability & Day-1 UX)** with `77/77 WIRED_LIVE` (`0 P0 / 0 P1`) Borax parity and `41` top-level CLI commands.

### Added
- **Wave 25-B (`#686`, `#615`):** Stable public API surface, zero-downtime schema `v1 -> v2` migrator, and `<30s` cold onboarding.
- **Wave 25-A (`#688`, `#614`):** 6-stage closed-loop autonomous org benchmark and `5/5` fail-closed fault-injection gates.
- **Wave 26-D (`#704`, `#693`):** Reusable web static-asset, route, and MIME contract-check proof-carrying capsule (`fractalpus.contracts.web_asset_contract`).
- **Wave 26-A (`#706`, `#690`):** Fail-closed `bus launch --manifest` validation (schema hint on unknown keys such as `slots`), multi-directory `.ops/shifts/` discovery, `bus retire --slot` and `--all-completed`, and L0 rotation `--retire-old-cid`.
- **Wave 26-B (`#705`, `#691`):** Strict read-only inspection exemption from the L1 `unbranched_cmd_steps >= 8` cap and pure-stdlib Windows-safe `scripts/worktree_gc.py`.
- **Wave 26-C (`#703`, `#692` + `W26-E`):** `fractalpus ship <pr>` (with Mega-Epic close protection), `fractalpus worktree gc`, `fractalpus doctor --fix`, top-level `fractalpus onboard` and `fractalpus benchmark`, zero-drift `fractalpus init`, CLI/docs parity (`37 -> 41` commands), and complete eco-model migration to Helium (`0` active legacy hits).

### Fixed
- **Worktree GC Keyword Argument (`#708`, `3663014`):** Fixed `gc_worktrees(repo_root=...)` keyword argument mismatch in `fractalpus worktree gc` caught by the pre-tag `v2.0.0` live dogfood gate, and added an unmocked regression test.

### Honesty Ladder (`v2.0.0`)
- **`unit_verified` & `live_verified`:** 8-point pre-tag dogfood gate passed; `77/77 WIRED_LIVE` (`0 P0 / 0 P1`) in `borax_stub_audit.py --strict --fail-on-p0`; cold `onboard` measured at `28.7ms`; `check_public_hygiene.py` clean (`0` findings).
- **`Mega-Epic M #360`:** honestly `MEASURED_BENEFIT` (no unverified claims).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.14.0` to `2.0.0`.

## [1.14.0] - 2026-12-20

Minor release shipping all 4 Wave 24 FOOM PRs (`#674`, `#677`, `#684`, `#685`).

### Added
- **Wave 24-A (`#684`):** Signed Proof-Carrying Executable Knowledge Capsules.
- **Wave 24-B (`#674`):** Heterogeneous Cross-Harness Routing Economy.
- **Wave 24-C (`#677`):** Continuous Non-Ceiling Frontier Eval Arena v2.
- **Wave 24-D (`#685`):** Mode 2 Zero-Trust Contributor Swarm Economy (`fractalpus contribute`).

### Honesty Ladder (`v1.14.0`)
- **`W23-A` `ReleaseTrainController`:** `LIVE_VERIFIED` (`4/4` cold isolated-venv canary receipt).
- **`Mega-Epic M #360`:** honestly `MEASURED_BENEFIT` (`unit_verified`).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.13.0` to `1.14.0`.

## [1.13.0] - 2026-12-20

Minor release shipping all 5 Wave 23 FOOM PRs (`#654`, `#655`, `#657`, `#658`, `#659`) and the wheel namespace isolation fix (`#670`) with `70/70 WIRED_LIVE, 0 P0` Borax parity.

### Added
- **Wave 23-A (`#655`):** Zero-Touch Autonomous Release Train (`release/vX.Y.Z`, `SHA256SUMS.txt` + SLSA provenance).
- **Wave 23-B (`#657`):** Live Web Cockpit v2 + Cold Polyglot Onboarding.
- **Wave 23-C (`#658`):** 2nd-Order Meta-RSI Loop + Calibrated Mega-Epic M + Anchored `CoevolutionForge`.
- **Wave 23-D (`#659`):** CUL v2 Visual PR Verification Gate.
- **Wave 23-E (`#654`):** Multi-Human Co-Swarming (`fractalpus team`).

### Fixed
- **Wheel Namespace Isolation Fix (`#670`):** Added `_plugin_root` `sys.path` guard to prevent namespace collisions across wheel installs.

### Honesty Ladder (`v1.13.0`)
- **`Mega-Epic M #360`:** honestly `MEASURED_BENEFIT` (`unit_verified`).
- **`AnchoredCoevolutionForge`:** honestly `INCONCLUSIVE` (`killed_drift_alarm`).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.12.0` to `1.13.0`.

## [1.12.0] - 2026-12-20

Minor release shipping Wave 21-A/B/C/D/E and Wave 22-A/B/C/D/V1/V2/V3/S/R/F with `65/65 WIRED_LIVE` and `0 P0 / 0 P1` Borax parity.

### Added
- **Wave 21-A (`a0060eb`, `#577`, `#592`):** Causal Agent Replay & Counterfactual Off-Policy RSI.
- **Wave 21-B (`9d480f2`, `#578`, `#593`):** Proof-carrying verifier and proof-gated capsules.
- **Wave 21-C (`9c19fee`, `#579`, `#586`, `#588`, `#361`, `#596`):** AZR self-play autocurriculum with ZPD ratchet.
- **Wave 21-D (`5bb9464`, `#580`, `#594`):** Stigmergic Zero-Token Workflow Compiler.
- **Wave 21-E (`9ccc898`, `#597`, `#628`):** Wire all 54 CLI/config/docs/skill surfaces live.
- **Wave 22-A (`a7e4d3a`, `#598`, `#630`):** Wake-Sleep `LibraryCompressor` + ShinkaEvolve `HierarchicalCEGISSynthesizer`.
- **Wave 22-B (`dfc8a1a`, `#599`, `#624`):** `AnytimeScientist` sequential e-process, MEL-OPE CS, se-BH FDR & closed-loop falsification.
- **Wave 22-C (`ae1f148`, `#600`, `#626`):** `StigmergicBusBridge` — live `org_bus` routing, F-gate zero-token FSM & Pareto economics.
- **Wave 22-D (`acce2eb`, `#629`):** `CoevolutionForge` — Dual-Population Solver & Adversarial Verifier Co-Evolution.
- **Wave 22-V1 (`1950108`, `#625`):** Local fast-gate mirror and deflaked WAL stress test.
- **Wave 22-V2 (`f48c51d`, `#603`, `#631`):** Zero-token train autopilot, CI diagnosis sniper, and speculative stack.
- **Wave 22-V3 (`d77aea0`, `#632`):** Adaptive Tier-S/M/L topology guard, parallel async bus RPC & turn/token shift watchdog.
- **Wave 22-S (`f7b9df1`, `#618`, `#633`):** Day-1 Zero-Trust OSS Security Shield & Contributor Pack.
- **Wave 22-R (`6c574b9`, `#622`, `#636`):** Native GitHub roadmapping CLI in `fractalpus board`.
- **Wave 22-F (`d32345a`, `#621`, `#647`):** Field-Test P0/P1 Ergonomics, Jev Extractor, Doctor Parity & Multi-Manifest Bus DX.

### Fixed
- **Markdown Integrity Guard (`21574dc`, `#638`):** Removed stray README fence restoring SVGs and added markdown integrity guard.
- **Borax Wiring Audit (`9016d85`, `#637`):** Traced `_dispatch_script_main` and `import_module` in wiring audit.
- **CI Ratchet (`af7bb9a`, `#627`):** Used monotone `WIRED_LIVE >= 50` ratchet in `test_borax_stub_audit_isolated`.

### Honesty Ladder (`v1.12.0`)
- `65/65 WIRED_LIVE` with `0 P0 / 0 P1` Borax parity across Wave 21-A/B/C/D/E and Wave 22-A/B/C/D/V1/V2/V3/S/R/F.

### Changed
- **Version Bump:** Bumped package and plugin version from `1.11.0` to `1.12.0`.

## [1.11.0] - 2026-12-20

Minor release ("The Adaptive Organism") shipping Wave 20 adaptive topology routing, AST EVOLVE-BLOCK shadow RSI, CEGIS/SyGuS invention synthesis, and 6-hour stall upstream immunity with zero shelfware.

### Added
- **Adaptive Topology Gearing Router & L-5 Heterogeneous Arena (`#576`):** Added adaptive topology gearing router and L-5 heterogeneous arena.
- **AST EVOLVE-BLOCK Shadow RSI v2 & Experiment Scientist (`#575`):** Added AST EVOLVE-BLOCK shadow RSI v2 and experiment scientist.
- **CEGIS/SyGuS Invention Synthesizer & Hash-Pinned Capsules (`#574`):** Added CEGIS/SyGuS invention synthesizer and hash-pinned capsules.

### Fixed
- **6-Hour Stall Upstream Immunity & Zero Shelfware (`#573` / `#565`, `#571`, `#572`):** Shipped fail-closed `--parent-cid`, `wire_lexicon_guard` `send_message` UUID guard, CoS ops exemption, `invoke_astra_portable` empty-prompt fast-fail, `tool_output_spooled_filter` hook wiring, True `50/50 WIRED_LIVE` `0 P0 / 0 P1` Borax, `script <subcommand> --help` fix, `org_vitals.py -I` fix, and cold-consumer `dogfood run` fix.

### Changed
- **Version Bump:** Bumped package and plugin version from `1.10.0` to `1.11.0`.

## [1.10.0] - 2026-12-20

Minor release ("The Zero-Stub Singularity") shipping Wave 18 live control-plane wiring, `jev-1.16.0` coarse-to-fine visual pyramid, self-healing SmartScripts, mechanical anti-stub enforcement, consumer auto-upgrade, and 2nd-gen Grand Experiment receipts.

### Added
- **Live Control Plane (`W18-A`, `W18-B`, `W18-C`):** `<5ms` (`4.685ms`) `symbol_guard_hook.py` + ALL 3 hooks LIVE in `hooks.json` (`W18-A #516`); SQLite-WAL `BudgetLedger` + 3-Class `CircuitRegistry` + `O(1)` `MemoryRollup` + `PivotController` wired in `org_bus.py`/`org_bus_supervisor.py` (`W18-B #503`); Swarm Cockpit active-fleet boot (`1,403` lanes) + Rust DXGI `cul_cli.exe` + `3/3` signed tablets (`W18-C #515`).
- **Real Live `jev-1.16.0` Coarse-to-Fine Visual Pyramid (`W18-J` + `W18-L` + `W18-O`):** `IoU=0.924`, `83%` tile pruning, `100%` absent abstention, `542×` Tier-3->Tier-0 speedup (`414.88 ms ($0.01) -> 0.7645 ms ($0.00)`) mounted live in `VisualQaEngine` Tier-3, Rust `VisionClient`, and `fractalpus cul find`.
- **Real Self-Healing SmartScripts (`W18-M` + `W18-O`):** `fractalpus script record|compile|run|heal|rollback`, `v1 -> heal -> v2` `$0`-token execution.
- **Mechanical Anti-Stub & Anti-Theater Enforcer (`W18-N` + `W18-O`):** `scripts/borax_stub_audit.py --fail-on-p0` EXIT `0` LIVE in `org_vitals --assert-live` + CI, plus honest `self_host_dogfood.py`.
- **Consumer Auto-Upgrade (`W18-K`) & Hydrogen/`eco` Slugs:** Automatic wheel->plugin SessionStart self-upgrade (`1.9.0 -> 1.10.0`) + Hydrogen/`eco` verified model slugs (`gemini-4-hydrogen-high|medium|low`) in `fractalpus.config.json`.
- **Airgap Zero-Leakage Privacy Firewall & RSI Bus Ergonomics (`W19-E` `#558`):** `fractalpus init --airgap` zero-leakage privacy firewall (`docs/PRIVACY-AIRGAP.md`) + Wave 18 RSI bus ergonomics (`fractalpus bus retire --manifest` & WAL flake fix).

### Honesty Ladder (`v1.10.0` Wave 18 2nd-Gen Grand Experiment)
- `K-3` (`#526`): `+22.2%` 1st-order lift (`q=3.18e-6`) / 2nd-order `INCONCLUSIVE` (`+0.0015`, `q=0.946`).
- `L-3` (`#531`): `fractalpus_4tier` `8/8 (100%)` at `0.84×` single-agent tokens & `3.5×` faster (directional `p=0.1250` at `n=8`, not claiming `MEASURED_BENEFIT` at `α=0.05` yet).
- `J-4` (`#524`): `72/72` blind trials curing `J-3` cannibalization (`6/12 -> 2/12 C6 / 0/12 C7`) & premature closure (`4.17% -> 100%`).
- `H-3` (`#521`): cured `0/20 -> 16/16` compiler confounder (`INCONCLUSIVE` at `0/16` due to residual compositional gap).
- `C-5` (`#518`): Astra-hardened shadow bridge (`7` P1s fixed, `96 passed`, pre-fix live superseded).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.9.0` to `1.10.0`.

## [1.9.0] - 2026-12-20

Minor release ("The Agent-Native Control Plane") shipping **11 PRs (`#450`–`#461`)** since `v1.8.0`: durable SQLite-WAL budget ledgers & 3-class circuit breakers, bare-metal incremental AST call graphs & BM25F clarity search, immutable world-physics governance contracts, zero-stealth CUL `ElementStore`/`NativeBridge`, pure `RoleOverlay` & `O(1)`-delta bounded memory rollups, a zero-bloat localhost live SSE Swarm Cockpit, live self-hosting dogfood wiring of all 6 `v1.8.0` engines, and 4-generation `FractalWire`.

### Added
- **Durable SQLite-WAL `BudgetLedger` & 3-Class Circuit Breakers (`#458`, `#413`, `M-3`):** Added `Reserve -> Commit / Rollback` ledger and lock-safe `TRANSIENT` / `RATE_LIMIT` / `PERMANENT` circuit breakers.
- **Incremental AST Call Graph, BM25F Clarity Search, Symbol Guard & Fact Cards (`#459`, `#414`, `C-2`):** Added `repo_graph.py`, BM25F + `sqrt(gap_top2)` clarity index, `<15ms` pre-edit `symbol_guard.py` (`6.593ms` warm median), and grounded `fact_card.py`.
- **World-Physics Governance Contract & Pivot FSM (`#452`, `#415`, `F-3`):** Added immutable `OrgPhysicsContract` vs mutable `OrgRuntimeBounds`, overwrite-proof `PivotController` FSM, diverse `QuorumBallot`, non-bypassable `PolicyGate`, and `CalibrationStore`.
- **CUL `ElementStore`, `NativeBridge`, `PoolScheduler` & `CulModalityRouter` (`#456`, `#416`, `B-3`):** Added authorized, zero-stealth SQLite-WAL FTS5/BM25F `ElementStore`, framed stdio `NativeBridge`, tier-isolated `PoolScheduler`, and `CulModalityRouter` (`0 SQLITE_BUSY`, p99 `0.919ms`).
- **Pure `RoleOverlay`, `O(1)`-Delta `MemoryRollup`, LOO `BaselineScorer` & `BlindExcerpt` (`#454`, `#417`, `G-3`):** Added bounded memory rollups, leave-one-out scoring, and evidence-safe blind excerpts.
- **Zero-Bloat Localhost Live SSE Swarm Cockpit & Warm-Up Adaptive RSI Anomaly Detector (`#461`, `#418`, `A-2`):** Added `7,678 B` gzipped UI, loopback-only HTTP/SSE, snapshot-backed rollback, and `1.016ms` p95 at 100k events.
- **Active Executable Tablets (`C5` + BOED EIG) Harness (`#450`, `#419`, `J-3`):** Added harness and honest `NEGATIVE` live trial (`1/24=4.17%`, Double Premature Closure + `6/12` budget cannibalization discovery).
- **Live Self-Hosting Dogfood Loop (`#457`, `#440`, `A-3`):** Wired all 6 `v1.8.0` engines + `1.093ms` fail-open telemetry/graveyard hook (`6/6` stages `ok`, `live_verified: true`).
- **4-Generation `FractalWire` (`FWP`) & 5-Arm Benchmark (`#460`, `#447`, `C-3`):** Added `!FWP1`/`!FWP1T`/`!FWP3`, `SidecarDecoderSentinel` + `SpookyAlert`, `ConceptRegistry`, `EventSubscriptionBus`, `wire_lexicon_guard.py`, and honest 5-arm deterministic benchmark (`C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%` vs Gen-2 `C1`/`C2` losing under codebook/retry tax, `live_llm_mode=false`).

### Fixed
- **Consumer UX, Board Audit, Cognitive Profiler/JIT Polish & Dynamic `__version__` (`#455`, `#420`, `D-2`):** Cleared `fractalpus board audit` (`0 P0`, `0 mega_epic_orphan`) and switched version reporting to dynamic `__version__`.
- **Vitals Retired-Card Filtering & Newest-First `PortableAstraReceipt` Discovery (`#453`, `#451`):** Updated `org_vitals.py` to clear `SUBSYSTEM_DORMANT` and `HOLLOW_TELEPHONE_CHAIN`.

### Honesty Ladder (`v1.8.0` Wave 16 + `v1.9.0` Wave 17)
- `A-3` (`#457`): `live_verified: true` (`6/6` stages `ok`, `1.093ms` fail-open hook).
- `J-3` (`#450`): `NEGATIVE` live trial (`1/24=4.17%`; exposed Double Premature Closure + `6/12` budget cannibalization).
- `C-3` (`#460`): `unit_verified` deterministic benchmark (`live_llm_mode=false`; Gen 3/4 `+90.4%` primed vs `B1` `+31.3%`; Gen-2 `C1`/`C2` lost under codebook/retry tax).
- Wave 16 Core (`#382`, `#390`, `#391`, `#407`, `#408`, `#410`, `#411`, `#412`): `unit_verified` in `v1.8.0`, wired for live self-hosting in `A-3` (`#457`).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.8.0` to `1.9.0` in `pyproject.toml`, `plugin.json`, docs, and tests.

## [1.8.0] - 2026-12-20

Minor release shipping Wave 15 + Wave 16 Core autonomous evolution, isolated multi-agent CUL pool, modality routing & WAL skill compiler, stigmergic blackboard & bi-temporal graveyard, BOED active-inference loop, and organizational/isomorphism benchmarks.

### Added
- **Autonomous Shadow-Evolution RSI Engine (`#408`, `a93618b`, closes `#348`):** Added `fractalpus evolve` with shadow evolution and auto-pruning gate (`F-2`).
- **Zero-Trust Federated Open-Source Swarm Protocol (`#411`, `47e3cea`, `E-2`):** Added federated tablets for zero-trust cross-swarm collaboration.
- **Unified Cost-Aware Modality Router & WAL Skill Compiler (`#412`, `501453f`, closes `#351`):** Added cost-aware modality routing and WAL-backed skill compilation (`G-2`).
- **Multi-Agent Isolated Computer-Use Pool (`#410`, `49cadb4`):** Added `cul_pool` for isolated multi-agent computer-use sessions (`B-2`).
- **Stigmergic Blackboard, Bi-Temporal Graveyard & PlanSearch+S* Crossover (`#407`, `09afc56`):** Added stigmergic blackboard, bi-temporal causal graveyard, PlanSearch+S* crossover, and civic peer reputation ledger (`G-1`).
- **5-Topology Organizational Arena & Brier/BTS Calibrator (`#391`, `83946ae`):** Added 5-topology organizational arena and Brier/BTS peer-audit calibrator (`L-1`).
- **BOED Active-Inference Scientist (`#390`, `6aef802`, closes `#358`):** Added pragmatic Lindley-EIG active-inference loop and decoupled calibrator (`I-1`).
- **Domain-Agnostic Mechanism Index (`#382`, `35224dd`):** Added obfuscated isomorphism benchmark and mechanism index (`H-1`).
- **Cognitive Profiler & Trace-JIT (`M-1`, `#377`) + `AlchemyGrid-N` Benchmark (`J-1`, `#378`) + 2nd-Order Recursion Matrix (`K-1`, `#379`):** Shipped in Wave 15 alongside live receipt follow-ups (`M-2`, `J-2`).

### Fixed
- **Vitals/Merge-Train Honesty & Jev Config Fallback (`#381`, `2102a08`):** Enforced CUL/Jev honesty and `jev_adapter` config fallback.
- **README Auto-Detect & `logo.svg` Wheel Note (`#409`, `7ce16ad`):** Restored auto-detect wording and `logo.svg` wheel note (`#380` regression).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.7.0` to `1.8.0` in `pyproject.toml`, `plugin.json`, docs, and tests.

## [1.7.0] - 2026-12-20

Minor release shipping P1 Polyglot discovery/routing, first-class Windows CUL CLI, live Jev `gate_p0` crosscheck enforcement, mechanical Mega-Epic hooks, and harmonized portfolio epics (`6bd8cc5`).

### Added
- **Real Windows CUL CLI (`#369`, `c7308e25`, closes `#343`):** Shipped first-class `fractalpus cul` CLI, Rust `cul_cli` binary, safety hook, vitals, and agent adoption.
- **Live Jev `gate_p0` Crosscheck Gate (`#370`, `6bd8cc57`, closes `#344`):** Enforced non-advisory `gate_p0` crosscheck gate in `merge-train` and live Jev adoption.
- **Mechanical Mega-Epic Hooks (`#342`, `8045e03`):** Added cold-start and compaction continuity hooks for Mega-Epics (`#326`).
- **Portfolio Mega-Epics (`A–N`):** Seeded and harmonized all 14 Mega-Epics (`A–N`) on the project board.

### Fixed
- **P1 Polyglot `4/4 PASS` (`#354`, `612d4ab`):** Discovered nested polyglot monorepos (`FRIC-03`) and routed polyglot checks and high-risk globs in `ci_router` (`FRIC-04`, refs `#304`).

### Changed
- **Version Bump:** Bumped package and plugin version from `1.6.1` to `1.7.0` in `pyproject.toml`, `plugin.json`, docs, and tests.

## [1.6.1] - 2026-12-20

Patch release cutting `v1.6.1` cleanly past the immutable `v1.6.0` tag (`GH013`), shipping Wave 12 + Wave 13 landed capabilities on `main` (`92ec991`).

### Added
- **Fast PR CI Gate (`#298`):** Slimmed `ci.yml` with `windows-fast-gate`, tag-gated full matrix, and pip caching for `<60s` PR verification.
- **Pre-Push RSI Code Guards (`#299`):** Added pre-push code guards, graveyard e-process quarantine, and proportional `org_vitals`.
- **Tamper-Proof `ACCELERATED` Gate (`#300`):** Added tamper-proof `ACCELERATED` gate, live git benchmark miner, and shadow bandit harvest.
- **Unified Glob & Concurrent Atomic Bus (`#305`):** Added unified glob engine, transactional pre-RPC reservations, concurrent launch, and safe board containers in `org_bus` and `gh_board`.
- **Zero-Config External Polyglot Cartridge v2 (`#308`):** Expanded external polyglot repository detection and cartridge scaffolding.
- **Anti-Serial RSI/Vitals & Day-1 Zero False Alarms (`#312`):** Added anti-serial topology detectors, `MAST-TOPO-SERIAL` compiler, and zero Day-1 external false alarms.

### Fixed
- **Concurrent Manifest Launch Test Race (`#315`):** Made concurrent manifest launch CID lookup thread-safe in `tests/test_org_bus_and_gh_board.py`.

### Changed
- **Version Bump:** Bumped package and plugin version from `1.6.0` to `1.6.1` in `pyproject.toml` and `plugin.json`.

## [1.6.0] - 2026-12-19

Wave 11 release: `fractalpus vitals` (`cli=17`), RSI 6-stage causal ladder & preregistered `revert` honesty updates across animated SVGs and docs, and atomic `1.6.0` version bump.

### Added
- **Organizational Vitals CLI (`fractalpus vitals`, `cli=17`):** Documented `fractalpus vitals` (`[--assert-live]`, `[--strict-advisory]`, `[--json]`, `[--repo-root <path>]`, `[--config <path>]`) backed by `scripts/org_vitals.py` (`docs/META_RSI_VITALS.md`).

### Changed
- **RSI Causal Ladder & Revert Honesty:** Updated `README.md`, `docs/ARCHITECTURE.md`, and animated SVGs to teach the 6-stage causal ladder (`DETECTED -> DECIDED -> ENFORCED -> TRANSFERRED -> REPLICATED -> ACCELERATED`), distinguish synthetic from live evidence (`unit_verified != live_verified`), and document preregistered `revert` enforcement when held-out benchmarks fail (`wrong_effects > 0`, `ContaminationError`, `safety_envelope_unchanged != True`, or regression vs. `cold_start`).
- **CLI Reference Parity:** Updated `README.md`, `llms.txt`, and `docs/AGENT-SETUP.md` to list all 17 top-level `fractalpus` commands (including `top`, `train`, and `vitals`).
- **Version Bump:** Atomic `1.6.0` version bump across package metadata and documentation.

## [1.5.3] - 2026-12-19

Wave 10 release: L0 Carbon High + L1 Neon High routing and PostToolUse integration.

### Changed
- **Full-Effort Quota-Reset Routing:** Moved `carbon` from `universal_substrings` to `child_only_substrings` and allowed `neon-high` for children, enabling L0 Carbon High and L1 Neon High routing.
- **Version Bump:** Bumped package and plugin version to `1.5.3` in `pyproject.toml`, `plugin.json`, `README.md`, `llms.txt`, and `docs/AGENT-SETUP.md` (`#219`).

## [1.5.2] - 2026-12-19

### Fixed
- **Gear Safety Clamp (`#194`):** Guaranteed non-empty allowed model fallback in `resolve_gear()` when `banned_models` (`universal_substrings` or `child_only_substrings`) empties a tier's primary bucket, recording `fallback_reason` explicitly in both JSON and CLI `fractalpus gear show` output.
- Added invariant and mutation-minded tests in `tests/test_gear_shifting.py` and documented fallback semantics in `docs/GEAR_SHIFTING.md`.

### Changed
- Bumped package and plugin version to `1.5.2` in `pyproject.toml` and `plugin.json` (`#195`).

## [1.5.1] - 2026-12-19

Wave 8.5 / Epic F (`#183`) release: L0 ops-surface guard, bounded `bus status` hang fix, autonomous lifecycle `[DONE]` push & auto `retire --archive`, idle-stall alerts, and `scripts/ci_router.py`.

### Added
- **L0 Ops-Surface Guard (`#184`):** Added L0 ops-surface guard in `hooks/fractal_topology_guard.py` with unit tests (`tests/test_l0_ops_guard.py`).
- **Autonomous Lifecycle Plumbing (`#185`):** Added `[DONE]` parent push, auto `retire --archive` when no active children remain, `[IDLE-STALL]` alert formatting/evaluation, and bounded `bus status` wall-clock/RPC timeouts in `scripts/org_bus.py` and `scripts/org_bus_supervisor.py` (`tests/test_org_bus_lifecycle.py`).
- **CI Router (`#186`):** Added `scripts/ci_router.py` and `tests/test_ci_router.py`.
- **Docs:** Added `docs/OPS_LIFECYCLE.md`.

### Changed
- Bumped package and plugin version to `1.5.1` in `pyproject.toml` and `plugin.json`.

## [1.4.0] - 2026-12-18

Wave 7 (`v1.4.0`) release: native `fractalpus` CLI skills overhaul, first-class `/l3` skill, Swarm RSI Cockpit, self-healing board audit, strict 4-tier config defaults, staged Wave 7 config schema sections, Astra `P1-A9` wheel packaging fix, and ground-up animated SVG & docs overhaul.

### Added
- **Wave 7a (`#99`) — Native CLI Skills Overhaul & First-Class `/l3` Skill:**
  - Standardized skills on native `fractalpus` CLI commands (`fractalpus bus`, `fractalpus board`, `fractalpus metrics`, `fractalpus doctor`).
  - Added first-class `/l3` skill (`skills/l3/SKILL.md`) and parity gate checks.
- **Wave 7b (`#102`) — Swarm RSI Cockpit, ASCII 4-Tier Tree & Self-Healing Board Audit:**
  - Added Swarm RSI Cockpit HTML/Markdown reporting support (`fractalpus metrics`, `scripts/rsi_metrics.py --format {text,json,md,html}`).
  - Added ASCII 4-tier tree visualization (`fractalpus bus status --tree`) and self-healing `fractalpus board audit`.
- **Wave 7g (`#126` / `#127` / `#128` / `#129`) — Staged Wave 7 Config Schema, Animated SVGs & Docs Overhaul:**
  - Staged Wave 7 configuration sections in `fractalpus.config.json` and `fractalpus.config.schema.json`: `supervisor`, `graveyard`, `contract_lock`, `merge_train`, and `adaptive_routing`.
  - Overhauled `README.md`, `CONTRIBUTING.md`, `docs/AGENT-SETUP.md`, `CHANGELOG.md`, and `llms.txt` for `v1.4.0` using native `fractalpus` CLI examples and exact schema ground truth, alongside ground-up animated SVG updates.
- **Wave 7 Companion Modules / Roadmap (NOT Yet Bundled on This Branch):**
  - Tracked in sibling Wave 7 Epics — the following companion modules and proposed CLI commands are **not yet present as files on this branch** (only their config schema sections are staged in `fractalpus.config.json` `v1.4.0`):
    - `scripts/merge_train.py` (`fractalpus train`)
    - `scripts/org_bus_supervisor.py`
    - `scripts/graveyard_graph.py`
    - `scripts/routing_bandit.py`
    - `scripts/rsi_propose.py`
    - `benchmarks/canary_harness.py`
    - `fractalpus top`

### Changed
- **Strict 4-Tier Topology Defaults (`v1.4.0`):** Tightened `fractalpus.config.json` defaults to `l2_enforce_mode: "strict"` and `l2_direct_edit_soft_limit: 0`, enforcing `L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Subagents` (`fanout_law`: `L0: "org_bus:L1"`, `L1: "org_bus:L2"`, `L2: "org_bus:L3"`, `L3: "swarm:subagent"`).

### Fixed
- **Astra `P1-A9` Packaging Fix (`#129`):** Added `share/fractalpus/hooks` and `share/fractalpus/scripts` to `[tool.setuptools.data-files]` in `pyproject.toml`, restoring wheel `data-files` parity with `fractalpus/_build_backend.py` (`fractalpus/_plugin_root/{hooks,scripts}/`) and adding wheel regression tests.

## [1.3.0] - 2026-12-18

True 4-tier `L0 -> L1 -> L2 -> L3 -> Atomic Subagents` architecture, 5×8 DRY PCP matrix, mechanical L2->L3 guard physics, and depth/verifier RSI telemetry release (`v1.3.0`).

### Added
- **True 4-Tier `L0 -> L1 -> L2 -> L3 -> Atomic Subagents` Architecture:**
  - Introduced Mode A top-level `L3` independent conversations (`org_bus:L3`) and Mode B atomic scoped subagents (`swarm:worker` / `invoke_subagent`) with mandatory read-only verifier separation (`l3-verifier` / `l3-skeptic`).
  - Added the Brooks's Law 1-file sniper escape hatch (`1` file / `< 50` LoC single concern) while keeping `L0`/`L1` free of direct code edits and native `/swarm` workers, and hard-blocking `L4+`.
- **5×8 (40-Pair) DRY PCP Matrix (`#80` / `#82`):**
  - Added `pcp/levels/l3.md`, flipped `pcp/levels/l2.md` to default atomic `L3` decomposition, updated `scripts/pcp_engine.py` `VALID_LEVELS = ("l0", "l1", "l2", "l3", "worker")`, and trimmed `pcp/roles/skeptic.md` within the non-regressing policy byte budget.
- **L3 Config Schema, Model Routing & Presets (`#80` / `#81`):**
  - Added `models.l3`, `models.l3_subagent`, and L3 topology budgets (`max_parallel_l3_per_l2`, `max_subagents_per_l3`, `l2_direct_edit_soft_limit`, `l2_enforce_mode`) across `fractalpus.config.json`, `fractalpus.config.schema.json`, `scripts/config_loader.py`, and `examples/preset-*.json`.
- **First-Class Mode A L3 Bus, Depth Tree, Bi-Temporal Graveyard & CLI/Board (`#83` / `#84` / `#85`):**
  - Added `org_bus --level L3`, `L4+` rejection, `status --tree` hierarchical depth tree, bi-temporal graveyard, worktree shift indexing, `launch --parent-cid`, and `DONE.json` depth telemetry fields.
  - Added `gh_board` `level:L3` label support, `fractalpus models set --l3 --l3-subagent`, and L3 `doctor` checks.
- **Mechanical L2->L3 Guard & Compaction Trail (`#86` / `#87` / `#88`):**
  - Added `L3` normalization, `L2 -> L3` sidecar nudge/strict physics, and `L4+` hard-block in `hooks/fractal_topology_guard.py`.
  - Activated `run_command` / `invoke_subagent` hook coverage in `hooks.json` and added anchored compaction trail / ring buffer recovery in `hooks/pcp_recovery_hook.py`.
- **Depth & Verifier Telemetry in `rsi_metrics.py` (`#90`):**
  - Extended `scripts/rsi_metrics.py` with `max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, and PILOT/MAST routing metrics.
- **Hygiene Level-Parity Gate (`#91`):**
  - Added `_LEVEL_REGISTRY_SOURCES` parity check (`pcp/levels/*.md <-> VALID_LEVELS`) in `scripts/check_public_hygiene.py`, expanded `tests/test_wave5_frontier_research.py` to 40/40 (5×8) PCP renders, and added drift tests in `tests/test_packaging_and_hygiene.py`.
- **Wave 6E Downstream Field Fixes (`#95` / `#96` / `#97`):**
  - Switched hook/PCP templates to native `fractalpus bus`/`board`, excluded retired shifts from Portfolio Pulse and stamped shift/PCP cards in `bus retire`, added one-command `bus rebind --from-parent --to-parent --out-manifest` and zero-arg `bus status` / `--tree` with watchdog zones, added same-SemVer SHA force-reinstall + copy-mode preservation/refresh + `v1.1 -> v1.2+` migration note on `upgrade`, and displayed resolved `models.role_overrides` in `status` & `models show`.

## [1.2.0] - 2026-12-18

Packaging, namespace-isolation, and zero-friction downstream upgrade release (`v1.2.0`).

### Added
- **Collision-Free `fractalpus/` Python Package Namespace (`#64`):**
  - Added the `fractalpus/` namespace package (`fractalpus.cli`, `fractalpus.org_bus`, `fractalpus.gh_board`, `fractalpus.config_loader`, `fractalpus.migrations`, `fractalpus.hooks`) with lazy submodule loading and `fractalpus.get_plugin_root()`, `get_scripts_dir()`, and `get_hooks_dir()` path helpers (`fractalpus/_paths.py`).
  - Updated console entry point in `pyproject.toml` to `fractalpus = "fractalpus.cli:main"` and stopped shipping top-level `scripts/` and `hooks/` packages into downstream `site-packages/`.
- **Self-Contained Wheel Plugin Root via In-Tree PEP 517 Backend (`#64`):**
  - Added `fractalpus/_build_backend.py` wrapping `setuptools.build_meta` to bundle the complete canonical plugin tree (`plugin.json`, `fractalpus.config.json`, `fractalpus.config.schema.json`, `hooks.json`, `hooks/`, `scripts/`, `skills/`, `rules/`, `pcp/`, `templates/`, `examples/`, `assets/`) under `fractalpus/_plugin_root/` with regenerated PEP 376 `RECORD` and atomic archive writes.
  - `pip install`, `fractalpus install --mode copy`, and `fractalpus doctor` now work 100% standalone with zero local git clone and zero false `WARN`s.
- **First-Class `fractalpus bus` & `fractalpus board` CLI Passthrough (`#65`):**
  - Added `fractalpus bus ...` and `fractalpus board ...` subcommands forwarding arguments verbatim to `org_bus` and `gh_board`, preserving `sys.argv` and exit codes.
- **One-Command Downstream Pull (`fractalpus upgrade --from-github`, `#65`):**
  - Added `fractalpus upgrade --from-github [--ref main] [--auto-upgrade] [--dry-run] [--json]` with atomic `.ops/fractalpus.lock.json` pinning, plugin copy refresh, idempotent repo migrations, fail-closed error handling, and post-upgrade `fractalpus doctor` verification.
- **Live Isolated-Venv Release Gate (`#66`):**
  - Hardened `.github/workflows/release.yml` with anti-collision assertions (`fractalpus/` only, zero top-level `scripts/` or `hooks/`), `_plugin_root` completeness checks, and a live isolated-venv wheel install + `fractalpus install --mode copy` + `fractalpus init` + `fractalpus doctor` + `bus`/`board` verification step.
  - Added end-to-end isolated-venv and CLI passthrough/upgrade tests in `tests/test_wave5_wheel_namespace.py`.

## [1.1.0] - 2026-12-18

Feature and reliability release covering the Wave 1 upgrade lifecycle & CI automation, Wave 2 RSI fan-out (Epics `#18`, `#20`, `#19`), and Wave 3 packaging/metrics/physics milestones (`v1.1.0`).

### Added
- **Wave 1 / post-`v1.0.0` (Upgrade Lifecycle, Local Config & Cross-OS CI):**
  - Upgrade lifecycle (`fractalpus status`, `fractalpus upgrade`, `--migrate-legacy`, `scripts/migrations.py`) with idempotent `.ops/` and `AGENTS.md` migrations and legacy plugin conflict detection (`#15`).
  - Guided `fractalpus init --interactive` setup and machine-local `.ops/fractalpus.local.json` override layer (`#15`).
  - Cross-OS GitHub Actions CI workflow (`.github/workflows/ci.yml`) running `pytest -v`, `fractalpus doctor`, `org_bus.py --self-test`, `gh_board.py --self-test`, `guard_universal_safety.py --self-test`, and `check_public_hygiene.py` across Ubuntu, Windows, and macOS on Python 3.10, 3.12, and 3.13 (`#16`).
  - Tag-triggered SemVer release workflow (`.github/workflows/release.yml`) validating version parity against `pyproject.toml` and `plugin.json`, verifying zero-dependency wheel and sdist builds, and publishing GitHub Releases with attached artifacts (`#16`).
  - Public hygiene scanner (`scripts/check_public_hygiene.py`), `CONTRIBUTING.md`, and `CHANGELOG.md` (`#16`).
- **Wave 2 RSI Fan-Out (Epics `#18`, `#20`, `#19`):**
  - **Automatic Deep Research, DRY Roles & Topology Lock (Epic `#18`, `#31`):**
    - Automatic deep research and pre-flight planning banner in `hooks/session_start.py`.
    - 4 new composable PCP roles (`architect`, `chief_of_staff`, `integrator`, `verifier`) alongside upgraded `researcher` and `skeptic` overlays in `pcp/roles/`.
    - 4 new skills (`chief-of-staff`, `ops-delegate`, `research-plan`, `rsi-loop`) in `skills/`.
    - Hard Topology Lock and Fractalpus RSI Creed in `rules/AGENTS.md` and `pcp/levels/{l0,l1,l2}.md`.
  - **Universal Repo Auto-Profiler, Fleet Upgrade & Packaging (Epic `#20`, `#32`):**
    - Universal repo auto-profiler (`scripts/repo_profiler.py`) and `fractalpus init --auto`.
    - Multi-repo fleet registry (`fractalpus fleet list|add|remove`) and `fractalpus upgrade --all-repos`.
    - PEP 639 packaging metadata and `[tool.setuptools.data-files]` wheel bundling in `pyproject.toml`.
    - `models.role_overrides` config/preset defaults and `find_plugin_root()` wheel fallback.
  - **Extreme Parallelism Guards, Ops CLIs & RSI Telemetry (Epic `#19`, `#33`):**
    - `owned_globs` overlap guards, role-based model routing, and `launch-sniper` scope validation in `scripts/org_bus.py`.
    - Declarative GitHub planning via `scripts/gh_board.py apply-plan`.
    - Cross-shift blackboard (`board-post`, `board-read`, `board-clear`), safe worktree audit (`audit-worktrees`), and single-shot `close-wave` / `rotate-shift` CLIs in `scripts/org_bus.py`.
    - Empirical RSI telemetry engine (`scripts/rsi_metrics.py`).
- **Wave 3 (`v1.1.0`):**
  - Mechanical topology physics, 8-role native PCP engine, and structured RSI telemetry (Epic `#34`).
  - Wheel bundling parity for all 13 skills (adding `chief-of-staff`, `ops-delegate`, `research-plan`, `rsi-loop`) and hard CI wheel-content assertions in `.github/workflows/release.yml` (`#39`).
  - `fractalpus metrics [--ops-dir] [--json] [--markdown]` CLI subcommand delegating to `scripts/rsi_metrics.py` (`#40`).

### Fixed
- **Windows CI Compatibility (`#17`, `#30`):** Decoded UTF-8-sig BOM stdin safely in `hooks/fractal_topology_guard.py` and added Windows NTFS junction/symlink acceptance in `tests/test_upgrade_and_install.py`.
- **Dynamic Live Version Assertions (`#41`):** Replaced hardcoded `"1.0.0"` live-version assertions in `tests/test_upgrade_and_install.py` with SemVer/dynamic `fractalpus_cli.get_plugin_version(REPO_ROOT)` checks.

## [1.0.0] - 2026-12-18

Initial public MIT release of **Fractalpus** (*Octopus fractalis agenticus*), a zero-dependency, config-driven multi-level agent organization OS for Python 3.10+.

### Added
- **Multi-Level Fractal Organization (`L0 -> L1 -> L2 -> Leaf Workers`):**
  - `scripts/org_bus.py` for launching isolated `L0`, `L1`, and `L2` `/swarm` conversations, zero-token OS watching (`watch`), strict handoff/DONE packet validation (`validate`), and clean shift archival (`retire --archive`).
  - `hooks/fractal_topology_guard.py` mechanical `PreInvocation` and `PreToolUse` guard enforcing the `topology.fanout_law`, protecting coordinator levels (`L0`, `L1`) from direct source edits outside `allowed_coordinator_edit_globs`, and guiding downward fan-out.
  - Universal Layer-1 org constitution in `rules/AGENTS.md` and invocable slash-command skills in `skills/` (`/init-org`, `/l0`, `/l1`, `/l2`, `/pcp`, `/gh-board`, `/shift-handoff`, `/astra-sniper`, `/borax-party`).
- **Single-File Configuration & CLI:**
  - `fractalpus.config.json` and Draft 2020-12 `fractalpus.config.schema.json` covering `models`, `banned_models`, `topology`, `shift_budgets`, `paths`, `interactive_defaults`, `github`, and `safety_rails`.
  - `scripts/config_loader.py` implementing 4-layer config deep-merge (plugin defaults -> user overrides -> repo `.ops/fractalpus.json` -> `FRACTALPUS_*` env vars), with legacy `.ops/ORG_CONFIG.json` compatibility.
  - `scripts/fractalpus_cli.py` (`fractalpus` entry point) providing `install`, `init`, `models show`, `models set`, `preset`, and `doctor` (including `--json` machine-readable output).
  - Curated drop-in presets in `examples/` (`preset-balanced.json`, `preset-frontier-heavy.json`, `preset-budget-fast.json`).
  - Portable repository cartridge templates in `templates/` (`AGENTS.project.md.tmpl`, `CURRENT.md.tmpl`, `MISSION.json.tmpl`, `codex_hooks.json`, `codex_run_hook.py`).
- **Compaction Recovery & Lossless Shift Relay (`/pcp`):**
  - `scripts/pcp_engine.py` and composable DRY overlays in `pcp/` (`base.md`, `levels/{l0,l1,l2,worker}.md`, `roles/{builder,coordinator,researcher,skeptic}.md`).
  - Lifecycle hooks in `hooks.json` and `hooks/`: `session_start.py`, `pcp_recovery_hook.py` (restores PCP on `CHECKPOINT #1`, emits `[SHIFT_ROTATION_TRIGGER]` at `CHECKPOINT #2+`), `shift_staleness_guard.py`, and `guard_universal_safety.py`.
- **GitHub Issues Coordination Pillar (`/gh-board`):**
  - `scripts/gh_board.py` for Jira-style label bootstrapping (`bootstrap`), board inspection (`board`), native Sub-Issue creation under Epics (`create --epic`), atomic status transitions (`transition`), close receipts (`close`), and peer-swarm anti-hogging checks.
- **Cross-Harness Peer Red-Teaming:**
  - `scripts/invoke_astra_portable.py` wrapper for scoped, read-only cross-harness peer audits.
- **Documentation, Visual Assets & Packaging:**
  - `README.md` with two-column cosmic hero artwork, `#0d1117` poster blend, feature matrix, Quick Start, CLI reference, and preset gallery.
  - `llms.txt` compact agent-native manifest and `docs/AGENT-SETUP.md` full setup, schema, and troubleshooting reference.
  - Custom SVG and hero artwork in `assets/` (`fractalpus-hero.jpg`, `logo.svg`, `fractal-topology-animated.svg`, `shift-relay-animated.svg`).
  - Zero-dependency `pyproject.toml` packaging and MIT `LICENSE`.
  - Unit test suite in `tests/test_fractalpus_config_and_cli.py`.

[Unreleased]: https://github.com/josh-p-dev/Fractalpus/compare/v3.3.0...HEAD
[3.3.0]: https://github.com/josh-p-dev/Fractalpus/compare/v3.2.0...v3.3.0
[3.2.0]: https://github.com/josh-p-dev/Fractalpus/compare/v3.1.0...v3.2.0
[3.1.0]: https://github.com/josh-p-dev/Fractalpus/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/josh-p-dev/Fractalpus/compare/v2.16.0...v3.0.0
[1.4.0]: https://github.com/josh-p-dev/Fractalpus/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/josh-p-dev/Fractalpus/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/josh-p-dev/Fractalpus/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/josh-p-dev/Fractalpus/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/josh-p-dev/Fractalpus/releases/tag/v1.0.0
