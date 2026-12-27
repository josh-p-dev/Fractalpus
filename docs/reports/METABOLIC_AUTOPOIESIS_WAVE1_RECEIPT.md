# Metabolic Autopoiesis Wave 1 Receipt (`OURO-03`, Ticket `#2898`)

- **Ticket / Epic:** `#2898` (Epic `#2893`)
- **Timestamp (UTC):** `2026-12-27` (discovery shortlist generated `2026-12-27T18:15:22Z`)
- **Mode:** `LIVE`
- **Tier-B External Mutations:** `0` (strictly read-only GitHub discovery; zero forks, pushes, PRs, or comments posted)
- **Outcome:** `1` verified winner (`bad-antics/lateralus-lang#3003`, `$25`, staged locally with caveats), `2` honest rejections (`bad-antics/lateralus-lang#3130`, `aukilabs/splatter-server#5`), `3` reusable `smartscript.v2` portals harvested
- **Combined Live Triage Spend:** `$0.00055313` (Jev S1 `$0.00024205` + Ephemeral Squad Minds `$0.00031108`)

---

## 1. Live Wave 1 Methodology & Dec 2026 Market Reality Findings

Wave 1 executed 4 read-only language scouting lanes (`py-scout`, `ts-scout`, `rs-scout`, `poly-scout`) across public GitHub repositories in Python, TypeScript, JavaScript, and Rust, followed by live 3-substrate EV triage (Jev System-1 + Ephemeral Squad Minds) and isolated local strike verification with blind `gpt-6.3-astra` hostile audits.

### Dec 2026 Public Bounty Market Reality

The live GitHub public bounty ecosystem exhibits severe AI-PR flooding and platform contraction:

- **Algora:** Wound down its public bounty board.
- **Polar:** Badges frequently omit explicit USD amounts.
- **UbiquityOS:** Locks `Price:`-labeled TypeScript bounties to the core team only.
- **`commaai/openpilot`:** Removed its bounty program, citing `"all slop"`.
- **Spam & honeypots filtered:** `label:bounty` search results are dominated by mirrors, honeypot/trap repos (`WholeTroutMedia`, `UnsafeLabs`, `SecureBananaLabs`, `oss-bot-trap-benchmark`), and unsolicited `[Bounty Proposal]` spam.

### Strict Gate Funnel

| Filter Gate | Surviving Candidates |
|---|---:|
| Strict: `0` competing PRs + non-proposal-first + explicit USD + active external merges (`<= 90d`) across Py/TS/JS/Rust | **`0`** |
| Relaxed `90d` merge-age gate only (`0` competing PRs, non-proposal-first, explicit USD) | **`4`** (`bad-antics/lateralus-lang` Python `$25` `BOUNTIES.md` micro-bounties) |
| Proposal-first (`0` PRs, active daily merges) + `2-3` competing-PR active near-misses (cross-language comparison cohort) | **`5`** (`Expensify/App` x2, `avajs/ava#2501`, `paraloom-labs/paraloom-core#1218`, `aukilabs/splatter-server#5`) |

> [!NOTE]
> **Honest External Caveats:** All 4 `bad-antics/lateralus-lang` candidates carry stale external merge history (last non-bot external PR merge `2026-04-23`; last bot/dependabot PR merge `2026-05-16`), were opened as claim-before-start issues or ask for maintainer confirmation before starting, and are capped at one bounty per person per quarter per `BOUNTIES.md`. No external GitHub comments or claims were posted during Wave 1.

---

## 2. Live 3-Substrate EV Triage Metrics

### Substrate Spend & Latency Summary

| Substrate | Model / Run ID | Calls / Minds | Input Tokens | Output Tokens | Total Tokens | Total Latency (ms) | Cost (USD) |
|---|---|---:|---:|---:|---:|---:|---:|
| **Jev System-1** | `jev-1.16.0` | `9/9` ok (`0` errors; `9` distinct call receipts) | `5,763` | `387` | `6,150` | `1,522` | `$0.00024205` |
| **Ephemeral Squad Minds** | `deepseek/deepseek-v4.1-flash-1214` (`squad-30bd11a3c816`) | `9/9` spawned & dissolved (max concurrency `9`) | `6,289` | `1,853` | `8,142` | `2,266.62` | `$0.00031108` |
| **Combined Live Triage** | — | `9` candidates triaged | `12,052` | `2,240` | `14,292` | — | **`$0.00055313`** |

**Jev System-1 Receipt Summary:** `9/9` successful hosted `jev-1.16.0` calls emitting `noul` probabilities (`tech_solvable` and `payout_realistic`), `0` errors. Verified call receipt IDs:
`01a2b8b6-d1cb-7000-929b-b427f9ab990d`, `01a2b8b6-d318-7000-ac6c-381329139e8f`, `01a2b8b6-d3d0-7000-b6ae-cd2646af2791`, `01a2b8b6-d481-7000-bec8-0bcc57a66330`, `01a2b8b6-d54e-7000-899c-2cfe1ea690e6`, `01a2b8b6-d613-7000-a44e-f6f62d160011`, `01a2b8b6-d6ba-7000-a037-cdce82ec75e5`, `01a2b8b6-d766-7000-90db-045271442494`, `01a2b8b6-d81d-7000-838c-6ec744515db2`.

### 9 Scored Candidates

| Candidate | Lang | Bounty | Comp. PRs | Jev Tech | Jev Payout | Jev Combined | Est. Solve Cost | Net EV (USD) | Recommended Action |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| [avajs/ava#2501](https://github.com/avajs/ava/issues/2501) | JS | `$220` | `2` | `0.26` | `0.27` | `0.2650` | `$0.2100` | `$58.0900` | `skip_competing_prs` |
| [paraloom-labs/paraloom-core#1218](https://github.com/paraloom-labs/paraloom-core/issues/1218) | Rust | `$150` | `3` | `0.57` | `0.21` | `0.3460` | `$0.1600` | `$51.7400` | `skip_competing_prs` |
| [Expensify/App#108736](https://github.com/Expensify/App/issues/108736) | TS | `$250` | `0`* | `0.23` | `0.13` | `0.1729` | `$0.2250` | `$43.0000` | `propose_first` |
| [Expensify/App#110658](https://github.com/Expensify/App/issues/110658) | TS | `$250` | `0`* | `0.22` | `0.11` | `0.1556` | `$0.2100` | `$38.6900` | `propose_first` |
| [aukilabs/splatter-server#5](https://github.com/aukilabs/splatter-server/issues/5) | Rust | `$50` | `3` | `0.54` | `0.17` | `0.3030` | `$0.1500` | `$15.0000` | `skip_competing_prs` |
| [bad-antics/lateralus-lang#3003](https://github.com/bad-antics/lateralus-lang/issues/3003) | Python | `$25` | `0` | `0.90` | `0.23` | `0.4550` | `$0.0900` | `$11.2850` | `confirm_maintainer_first` |
| [bad-antics/lateralus-lang#3130](https://github.com/bad-antics/lateralus-lang/issues/3130) | Python | `$25` | `0` | `0.93` | `0.20` | `0.4313` | `$0.0900` | `$10.6925` | `confirm_maintainer_first` |
| [bad-antics/lateralus-lang#3135](https://github.com/bad-antics/lateralus-lang/issues/3135) | Python | `$25` | `0` | `0.77` | `0.23` | `0.4208` | `$0.0175` | `$10.5025` | `confirm_maintainer_first` |
| [bad-antics/lateralus-lang#3157](https://github.com/bad-antics/lateralus-lang/issues/3157) | Python | `$25` | `0` | `0.88` | `0.13` | `0.3382` | `$0.0140` | `$8.4410` | `confirm_maintainer_first` |

*\*`Expensify/App` issues have `0` open timeline PRs but mandate a competitive Upwork/C+ proposal-first workflow (`130` and `71` comments respectively); unsolicited PRs are rejected.*

---

## 3. Verified Winner & Honest Rejection Strike Results

| Target | Status | Bounty | Comp. PRs | Fail-Before -> Pass-After | Perf / Runtime Evidence | Blind `gpt-6.3-astra` Final Verdict | Primary Caveat / Rejection Cause |
|---|---|---:|---:|---|---|---|---|
| [`bad-antics/lateralus-lang#3003`](https://github.com/bad-antics/lateralus-lang/issues/3003) | **`verified_winner`** | `$25` | `0` | exit `1` -> exit `0` (`6 passed`, `ruff` exit `0`) | **`86.42x`** C99 speedup vs Python (`13.69 ms` vs `1183.37 ms`; `198.97x` vs `lateralus run` `2724.48 ms`) | **Pass 3: PASS** (`0 P0 / 0 P1 / 0 slop`) | Stale external merges & claim-before-start opened by another user; verify before manual submission |
| [`bad-antics/lateralus-lang#3130`](https://github.com/bad-antics/lateralus-lang/issues/3130) | **`rejected`** | `$25` | `0` | exit `1` -> exit `0` (`38/38` diff, `161 passed / 3 skipped`, `ruff` exit `0`) | **`7.98x`** C99 speedup vs Python (`69.966 ms` vs `558.482 ms`) | **R3: FAIL** (`0 P0 / 1 P1 / 0 slop`) | Windows MSVC CRT text-mode `getchar()` treats Ctrl+Z (`0x1a`) as EOF; unconfirmed external claim |
| [`aukilabs/splatter-server#5`](https://github.com/aukilabs/splatter-server/issues/5) | **`rejected`** | `$50` | `3` (`#28`, `#40`, `#41`) | exit `1` -> exit `101` overall (Python `10/10 OK` exit `0`; Cargo exit `101`) | CPU preview renderer + contract tests OK; Cargo blocked | **Pass 3: PASS** (`0 P0 / 0 P1 / 0 slop` on Python patch) | Private `aukilabs/auki-sdk` HTTP `404` blocks `cargo test`; live GPU office-scene check required; 3 competing PRs |

### `bad-antics/lateralus-lang#3003` — `verified_winner`

- **Artifact:** Local branch `fix/issue-3003`, commit `2b470ee` (`2b470ee748fbbc1bebcd5ce69604ed1cb3c7d239`), DCO `Signed-off-by: true`, `4` new files / `845` insertions (`examples/isbn_issn/README.md`, `examples/isbn_issn/isbn_issn.ltl`, `examples/isbn_issn/isbn_issn.py`, `tests/test_isbn_issn_port.py`).
- **Verification:** Fail-before `pytest` exited `1` (`7 failed`: missing reference module). Post-fix stripped-env `pytest` exited `0` (`6 passed` in `12.72s`), `ruff` exited `0`. `lateralus run`, `lateralus c`, and `clang 22.1.8 -std=c99 -O2` all exited `0` with `0` warnings and zero edits to generated C. Output is byte-identical across all three backends (`bench_checksum=859971`).
- **Benchmark (`200,000` mixed iterations, `2` discarded warmups + `5` measured runs, full subprocess wall time):** Python median `1183.37 ms` (min `1095.91`, max `1223.34`) vs `lateralus run` `2724.48 ms` vs Lateralus-C99 `13.69 ms` (min `13.41`, max `19.68`) — **`86.42x`** speedup vs Python and **`198.97x`** vs `lateralus run`.
- **Blind Audit Convergence (`gpt-6.3-astra`):**
  - Pass 1 (`medium`): `FAIL` (`0 P0 / 1 P1 / 3 slop` — Unicode `isdigit()` edge cases, partial checksum assertions, warmup included in median, redundant test).
  - Pass 2 (`low`): `FAIL` (`0 P0 / 1 P1 / 1 slop` — space-bypassed hyphen placement, `rstrip` hiding trailing blank line).
  - Pass 3 (`low`): **`PASS` (`0 P0 / 0 P1 / 0 slop`)** on commit `2b470ee`.
- **Transparent ROI Ratios:**
  - Nominal bounty (`$25.00`) vs combined live triage spend (`$0.00055313`) = **`45,197x`**.
  - Nominal bounty (`$25.00`) vs estimated solve token cost (`$0.09`, `180,000` est. solve tokens) = **`277.8x`**.
  - *Note: ROI ratios are conditional on maintainer merge and payout; they are not realized cash.*
- **Honest Caveats:** Issue `#3003` was opened as a claim-before-start by an external contributor (`0` comments, `0` open PRs as of `2026-12-27`). Repository last merged a non-bot external PR on `2026-04-23` (dependabot bumps on `2026-05-16`). Full upstream pytest suite reports `16 failed, 2,050 passed, 3 skipped` — all `16` are pre-existing unrelated Windows non-editable checkout failures (`14` `PYTHONPATH` subprocess imports + `2` Linux-only `libc.so.6` FFI tests). `BOUNTIES.md` limits payouts to one bounty per person per quarter.

### `bad-antics/lateralus-lang#3130` — `rejected`

- **Artifact:** Local branch `fix/issue-3130`, commit `bc504b9` (`bc504b97ccd86e653087499824947d062523606b`), DCO `Signed-off-by: true`.
- **Verification:** Fail-before exited `1` (`5 failed`: missing module). Pass-after exited `0` (`38/38` differential tests, `161 passed, 3 skipped` across target suite, `ruff` exit `0`). Transpiled cleanly and compiled with `clang 22.1.8 -O2 -std=c99` (`0` errors, `12` warnings). Streaming stdin benchmark (`250,000` events -> `75,001` rows, `2` warmups + `7` measured runs, byte-identical output): Python median `558.482 ms` vs Lateralus-C99 `69.966 ms` (**`7.98x`** speedup).
- **Blind Audit Convergence (`gpt-6.3-astra`):** R1 `FAIL` (`1 P0 / 4 P1 / 3 slop`) -> R2 `FAIL` (`0 P0 / 1 P1 / 0 slop`) -> R3 **`FAIL` (`0 P0 / 1 P1 / 0 slop`)**.
- **Rejection Reason:** Remaining open P1 — on Windows, MSVC CRT text-mode `getchar()` treats Ctrl+Z (`0x1a`) as EOF while Python rejects it — plus issue `#3130` carries an unconfirmed external claim with `0` maintainer comments on topic availability or payout route. Recorded honestly as `rejected` (patch preserved locally pending founder decision).

### `aukilabs/splatter-server#5` — `rejected`

- **Artifact:** Local branch `fix/issue-5` on base `866d124` (CPU anisotropic preview renderer + Rust best-effort upload wiring adapted to the LichtFeld layout).
- **Verification:** Fail-before exited `1` (`6/6` failed: missing `preview_render` module). Pass-after exited `101` overall: Python checks exited `0` (`test_preview_render.py` `10/10 OK` in `1.440s`, plus `3/3`, `1/1`, `2/2` contract tests OK; `py_compile` exit `0`), while `cargo test --no-run` exited `101` due to HTTP `404` / authentication failure on private dependency `https://github.com/aukilabs/auki-sdk`. Pre-existing baseline gap: `tests/test_post_combine_rotation.py` fails on missing `plyfile` on unmodified `develop`.
- **Blind Audit Convergence (`gpt-6.3-astra`):** Pass 1 `FAIL` (`0 P0 / 8 P1 / 8 slop`) -> Pass 2 `FAIL` (`0 P0 / 1 P1 / 3 slop`) -> Pass 3 **`PASS` (`0 P0 / 0 P1 / 0 slop`)** on the Python patch with acknowledged private SDK blocker.
- **Rejection Reason:** Private `aukilabs/auki-sdk` blocks local workspace compilation/`cargo test`/TaskIo integration tests, maintainer requires live 4-scan office-domain (`+X`-up) GPU-trained scene acceptance and DDS upload verification, and `3` open competing PRs (`#28`, `#40`, `#41`) already target `#5`. Recorded honestly as `rejected`.

---

## 4. Battle-Forged `smartscript.v2` Portals Harvested

Three portable, zero-secret `smartscript.v2` DAG portals were harvested from the live strikes for deterministic reuse across future waves:

| Portal (`plan_id`) | Nodes | DAG Stage Flow (`topo_order`) | Purpose | Key Parameters & Timeout |
|---|---:|---|---|---|
| `maintainer_diff_slop_gate` | **`9`** | `det` (`collect_diff_stat`) -> `det`x4 (`scan_forbidden_and_temp_files`, `scan_diff_secrets`, `check_dco_signoff`, `scan_test_theater`) -> `seq` (`hygiene_gate_summary`) -> `jev_s1` (`triage_diff_hygiene`) -> `branch` (`route_maintainer_gate`) -> `escalate_s2` (`hostile_blind_peer_audit`) | Pre-PR maintainer-style diff hygiene & slop gate enforcing scope cap (`max_added_lines: 600`), forbidden/temp file checks, secret/path regex scan, DCO sign-off verification, test-theater heuristics, and read-only blind `peer_sniper` audit | `base_ref: origin/main`, `head_ref: HEAD`, `require_dco: true`, `timeout_s: 120`, `max_excerpt_bytes: 8192` |
| `py_stripped_env_bounty_runner` | **`7`** | `det` (`build_stripped_env`) -> `det`x2 (`run_pytest_stripped`, `run_benchmark_stripped`) -> `seq` (`receipt_summary`) -> `jev_s1` (`triage_verification_receipt`) -> `branch` (`escalate_on_anomaly`) -> `escalate_s2` (`peer_sniper_audit`) | Secret-stripped subprocess runner for external Python repo `pytest` and optional benchmark verification with bounded exit-code and log capture | `timeout_s: 300`, `max_excerpt_bytes: 8192`, optional benchmark command |
| `rust_stripped_env_cargo_runner` | **`6`** | `det` (`build_stripped_env_with_cargo_path`) -> `det` (`run_cargo_stripped`) -> `seq` (`receipt_summary`) -> `jev_s1` (`triage_cargo_receipt`) -> `branch` (`escalate_on_anomaly`) -> `escalate_s2` (`peer_sniper_audit`) | Secret-stripped Windows/POSIX runner for external Rust `cargo test`/`check` verification with explicit private-git-dependency auth-blocker detection (`private_dep_blocked`) | `cargo_subcommand: test`, `timeout_s: 300`, `max_excerpt_bytes: 8192`, `CARGO_TERM_COLOR=never` |

### Shared Security & Portability Guarantees

- **Zero-secret child environment:** Every portal strips exact keys (`OPENROUTER_API_KEY`, `JEV_API_KEY`, `GH_TOKEN`, `GITHUB_TOKEN`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) and prefixes (`AWS_`, `CLOUDFLARE_`) before invoking any external subprocess.
- **Hard rails:** `never_mutate_external_repo`, `never_leak_secrets_into_child_env` (and logs), `always_capture_exit_code_and_bounded_log_excerpt`; plus `never_emit_machine_local_paths_in_artifacts` (`maintainer_diff_slop_gate`) and `never_bypass_private_git_dependency_auth` (`rust_stripped_env_cargo_runner`).
- **Portability & audit routing:** `zero_secrets: true`, `portable_paths_only: true`, parameterized `<repo_root>` / `<workspace_manifest_dir>` placeholders, bounded `8192`-byte excerpts, and read-only `escalate_s2` (`tier: peer_sniper`, `ordering: size_before_cost`, `read_only: true`).

---

## 5. Tier-B Safety & Secret-Stripping Attestation

- **External GitHub Mutations:** `0` — no forks created, no branches pushed, no pull requests opened, no comments or claims posted on any external repository.
- **Subprocess Secret Stripping:** Verified active across all untrusted external Python, Rust, compiler, and diff-scan subprocess runs (exact API/token keys and `AWS_*` / `CLOUDFLARE_*` prefixes removed prior to execution).
- **Private Auth Integrity:** Private repository authentication (`aukilabs/auki-sdk`, HTTP `404`) was respected as a hard stop and never bypassed or probed.
- **Founder Submission Control:** All candidate patches, verification receipts, and caveats remain strictly local; the founder retains full manual decision and submission control (including claim verification prior to any external PR).
- **Public Hygiene:** This receipt contains zero machine-local paths, zero local usernames, zero private credentials/tokens, and zero raw capture assets.
