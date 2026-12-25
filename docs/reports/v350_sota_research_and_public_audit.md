# Fractalpus `v3.5.0` SOTA Research & First-Time Public-Surface Visitor Audit

> **Release Baseline:** `v3.5.0` (`josh-p-dev/Fractalpus`)  
> **Audit Date:** `2026-12-25`  
> **Epic / Ticket:** `#1992` / `#1995`  
> **Privacy Rail:** Zero real PC screenshots/videos, zero machine-local paths/usernames, and zero secrets. All paths are repo-relative or public GitHub URLs.

## Honesty Ladder Legend

| Tier | Meaning |
| :--- | :--- |
| **`LIVE_VERIFIED`** | Directly executed against the live `v3.5.0` release, CLI, or public GitHub surface with command receipt attached. |
| **`UNIT_VERIFIED`** | Verified offline via deterministic script/static check against the repository checkout. |
| **`DRIFT_FOUND`** | Confirmed mismatch between public documentation/surface and live `v3.5.0` reality; ticketed where actionable. |
| **`BLOCKED`** | Could not be completed due to missing access or external gate. |

---

<!-- SECTION_1_CHOREOGRAPHER_RECEIPTS -->

<!-- SECTION_2_SOTA_PYRAMID_AND_BLUEPRINT -->

---

## Section 3: First-Time Public-Surface Visitor Audit (`v3.5.0`)

A cold-start developer audit was performed against the live `josh-p-dev/Fractalpus` `v3.5.0` GitHub Release, `README.md`, `llms.txt`, all Living Docs listed in `docs/LIVING_DOCS_MANIFEST.json`, and recent open issues / merged PRs.

### 3.1 Surface-by-Surface Verdict Table

| Surface | Verdict | Honesty Tier | Key Findings |
| :--- | :---: | :---: | :--- |
| **GitHub Release `v3.5.0` & Assets** | **PASS** | `LIVE_VERIFIED` | All 7 release assets return `HTTP 200` with exact `Content-Length` matching GitHub metadata. All 5 entries in `SHA256SUMS.txt` match the GitHub asset SHA-256 digests (`fractalpus-3.5.0-provenance.json` is uploaded separately without a line in `SHA256SUMS.txt`). |
| **`README.md`** | **DRIFT** | `DRIFT_FOUND` | Badge and Quickstart wheel URL correctly target `v3.5.0`. Three drifts found (filed `#2015`): broken relative link at `README.md:424` (`tests/test_overlays_rollups_blind_review.py`), stale `### v3.4.1 — Latest, Live on main` heading at `README.md:148`, and `shift_budgets` turn thresholds at `README.md:261` (and table at `:483-486`) (`150/240` vs `15/20` in `fractalpus.config.json:52-80`). |
| **`llms.txt`** | **DRIFT** | `DRIFT_FOUND` | Header, wheel URL, and autogen block correctly reflect `v3.5.0`. Four internal hand-maintained drifts found (filed `#2017`): `17 Bundled Skills` (`llms.txt:78`) vs `18` listed/autogen; `56 scripts/*.py` (`llms.txt:115`) vs `68` autogen; `fractalpus gear` default `eco` (`llms.txt:46`) vs `cruise` (`fractalpus.config.json:210`); `pcp_rotation_compactions: 2` (`llms.txt:34`) vs `1` (`fractalpus.config.json:63`). |
| **`docs/CAPABILITIES-AND-ROADMAP.md`** | **DRIFT** | `DRIFT_FOUND` | Header and Live Today table match `v3.5.0` and pass Hosted-Jev honesty. However, lines `24-27` still list shipped `v3.4.0` and `v3.5.0` items under `## Planned Roadmap` as "not yet shipped" (filed `#2016`). |
| **`docs/ARCHITECTURE.md`** | **PASS** | `UNIT_VERIFIED` | Header, autogen block, and Section 4 intro match `v3.5.0`; 0 broken internal links; 0 Hosted-Jev honesty violations. |
| **`docs/ROADMAP.md`** | **PASS** | `UNIT_VERIFIED` | Correctly marks `v3.3.0` and `v3.4.0` as `shipped`, `v3.5.0` as `shipped/current`, and `v3.6.0` / `v3.7.0+` as `planned`. |
| **`docs/AGENT-SETUP.md`** | **PASS** | `UNIT_VERIFIED` | Header, pinned wheel URL, and autogen block match `v3.5.0`; 0 broken internal links; 0 Hosted-Jev honesty violations. |
| **Hosted-Jev Honesty Check** | **PASS** | `UNIT_VERIFIED` | `0` occurrences of forbidden phrases (`local jev`, `$0 jev`, `in-process jev`) across all 6 audited docs. |
| **Public Hygiene Check (`scripts/check_public_hygiene.py`)** | **PASS** | `UNIT_VERIFIED` | `Public Hygiene & Parity Check: PASS` (`files_scanned: 736`, `plugin.json=3.5.0`, `pyproject.toml=3.5.0`, `doc_sync: cli=59 roles=9 skills=18 docs=4 levels=5`). |
| **Open Issues Hygiene (limit 50)** | **PASS (minor)** | `LIVE_VERIFIED` | `30` open issues checked: `0` missing `status:*` labels, `0` raw `## Level Contract` titles, `1` legacy epic (`#347`) missing a `priority:*` label. |
| **Recent Merged PRs Hygiene (limit 25)** | **INFO** | `LIVE_VERIFIED` | `25/25` recent merged PRs carry clear conventional commit titles (`feat`, `fix`, `refactor`, `ci`, `chore`); `0/25` carry GitHub PR labels (process observation for `v3.6.0`). |

### 3.2 Verified `v3.5.0` Release Assets & Checksum Receipt

Source: `gh release view v3.5.0 --repo josh-p-dev/Fractalpus` (published `2026-12-25T13:22:29Z`).

| Asset | HTTP | Content-Length (bytes) | Size Match | `SHA256SUMS.txt` Match |
| :--- | :---: | :---: | :---: | :---: |
| `fractalpus-3.5.0-py3-none-any.whl` | `200` | `5946523` | Exact | `OK` (`sha256:a53d640b...`) |
| `fractalpus-3.5.0.tar.gz` | `200` | `4574529` | Exact | `OK` (`sha256:46c98307...`) |
| `cul_cli-windows-x86_64.exe` | `200` | `804864` | Exact | `OK` (`sha256:5842fdf5...`) |
| `culd-windows-x86_64.exe` | `200` | `1047040` | Exact | `OK` (`sha256:56d7e91a...`) |
| `fractalpus-cul-windows-x86_64.zip` | `200` | `772473` | Exact | `OK` (`sha256:82403960...`) |
| `fractalpus-3.5.0-provenance.json` | `200` | `2212` | Exact | Not listed in `SHA256SUMS.txt` |
| `SHA256SUMS.txt` | `200` | `473` | Exact | Self-manifest |

All 5 release artifacts listed in `SHA256SUMS.txt` match their GitHub-reported SHA-256 digests verbatim.

### 3.3 Filed Deduplicated GitHub Tickets (`Epic #1992`)

| Issue | URL | Priority | Label | Surface | Summary |
| :---: | :--- | :---: | :---: | :--- | :--- |
| **`#2015`** | https://github.com/josh-p-dev/Fractalpus/issues/2015 | `priority:P1` | `type:bug` | `README.md` | Broken relative link (`README.md:424`), stale `v3.4.1 — Latest` heading (`README.md:148`), and `shift_budgets` turn mismatch (`README.md:261`, `:483-486`). |
| **`#2016`** | https://github.com/josh-p-dev/Fractalpus/issues/2016 | `priority:P2` | `type:hygiene` | `docs/CAPABILITIES-AND-ROADMAP.md` | Shipped `v3.4.0` and `v3.5.0` items still listed under `## Planned Roadmap` (`docs/CAPABILITIES-AND-ROADMAP.md:24-27`). |
| **`#2017`** | https://github.com/josh-p-dev/Fractalpus/issues/2017 | `priority:P2` | `type:bug` | `llms.txt` | Hand-maintained counts and config defaults drift from autogen block and `fractalpus.config.json` (skills, scripts, gear default, `pcp_rotation_compactions`). |

### 3.4 Actionable Cold-Start UX Improvements for `v3.6.0`

1. **Eliminate hand-maintained counts in `llms.txt`:** Move the skills count, script count, `gear_state.default`, and `pcp_rotation_compactions` lines into the `scripts/sync_living_docs.py` autogen block so they can never drift after a release.
2. **Add `v3.5.0` summary to `README.md` "What's New":** Automate or gate the `Latest, Live on main` heading in `scripts/check_release_parity.py` so `README.md` never lags behind `pyproject.toml`.
3. **Include `fractalpus-3.5.0-provenance.json` in `SHA256SUMS.txt`:** Or explicitly document why only the 5 binary/package artifacts are hashed.
4. **Filter shipped milestones out of `Planned Roadmap` in `docs/CAPABILITIES-AND-ROADMAP.md`:** Derive the `Planned Roadmap` bullet list from the same status field that powers `docs/ROADMAP.md`.
5. **Backfill `priority:*` label on legacy Epic `#347`:** Keep the open-issue board 100% uniformly triaged.
