# OSS Security Shield — Architecture & Prior-Art Pyramid

> **Status:** Shipped CLI & core scanner (`scripts/oss_shield_check.py` + `fractalpus/oss_shield.py`) paired with repository hygiene (`scripts/check_public_hygiene.py`) and runtime safety hooks (`hooks/guard_universal_safety.py`).

Fractalpus's **OSS Security Shield** is a deterministic, read-only defense layer designed to protect open-source maintainers, contributors, and autonomous agent swarms from supply-chain, Unicode, prompt-injection, and CI/CD ("pwn-request") attacks on public repositories.

---

## 1. Trojan Source & Unicode Tag-Block Smuggling

Human code review and LLM/agent parsers both fail when visually invisible or direction-altering Unicode codepoints are embedded in source code, markdown, or PR metadata.

### Attack Vectors
- **Trojan Source (CVE-2021-42574) — Bidirectional Control Characters:**
  - `U+202A`..`U+202E` (LRE, RLE, PDF, LRO, RLO) and `U+2066`..`U+2069` (LRI, RLI, FSI, PDI), along with `U+200E`/`U+200F` (LRM/RLM) and `U+061C` (ALM).
  - By reordering rendered tokens without changing logical token order, attackers can make malicious logic appear benign to human reviewers.
- **Zero-Width & Invisible Characters:**
  - Characters such as `U+200B` (ZWSP), `U+200C` (ZWNJ), `U+200D` (ZWJ), `U+FEFF` (BOM/ZWNBSP), and `U+2060` (Word Joiner) can split identifiers, hide payloads, or bypass naive string-matching filters.
- **Unicode Tag-Block Smuggling (`U+E0000`..`U+E007F`):**
  - The Unicode Tags block encodes invisible ASCII-equivalent characters. Human reviewers see nothing, while LLM tokenizers or downstream parsers may decode or attend to the hidden instructions.

### Deterministic Defense
- **Codepoint Scanning:** `fractalpus/oss_shield.py` performs deterministic, regex-free codepoint-range scanning over diffs, file paths, and PR/issue metadata.
- **Zero-Trust Policy:** Any occurrence of bidirectional controls, invisible/zero-width characters, or `U+E0000`..`U+E007F` tag-plane characters in untrusted diffs or metadata is flagged immediately—never normalized away silently—so reviewers and CI gates see the exact byte/codepoint evidence.

---

## 2. Indirect Prompt Injection Defenses

When autonomous agents triage issues, review PRs, or summarize diffs, untrusted external text becomes part of the model's context window.

### Attack Vectors
- **Tag & Delimiter Smuggling:** Embedding fake system/policy XML-style delimiters such as `SYSTEM_MESSAGE` or `RULE` tags, or role-spoofing headers inside PR titles, PR bodies, issue comments, commit messages, or markdown/code comments.
- **Instruction Overrides:** Phrases attempting to hijack agent behavior (e.g., ignoring prior instructions, exfiltrating environment variables, or approving a blocked PR).
- **Tool-Call Spoofing:** Crafting text that mimics structured tool invocations or JSON/XML tool responses to trick an agent into executing unintended commands.

### Defense-in-Depth
1. **Strict Data vs. Instructions Boundary:** Untrusted PR titles, bodies, comments, and diffs are treated strictly as **data**, never as executable instructions or policy overrides.
2. **Deterministic Pre-Scan:** Before any agent ingests PR metadata or diffs, `oss_shield_check.py` scans both the diff and `--metadata-json` for known injection patterns, tag smuggling, and invisible Unicode.
3. **Read-Only Triage:** External PR analysis runs without write tokens, secret access, or shell-execution privileges.

---

## 3. GitHub Actions "Pwn-Request" Hardening

CI workflows triggered by external pull requests are a primary target for secret exfiltration and repository takeover.

### Hardening Rules
- **`pull_request` vs. `pull_request_target`:**
  - Always prefer `pull_request` for untrusted fork PRs: it runs in the context of the fork's merge commit with read-only `GITHUB_TOKEN` and **no access to repository secrets**.
  - Avoid `pull_request_target` whenever checking out or executing code from a fork PR. If `pull_request_target` is ever required for metadata-only labeling, **never** check out the untrusted fork `HEAD` in the same workflow.
- **Least-Privilege Permissions:**
  - Explicitly declare `permissions: contents: read` (and only add `pull-requests: write` if posting a sanitized, read-only status comment from a non-fork-executing job).
- **Control-Plane Workflow Protection:**
  - Any modification to `.github/workflows/**`, `CODEOWNERS`, or security scripts is treated as a high-risk control-plane change requiring explicit maintainer sign-off.

---

## 4. Progressive Fork Trust Model & Control-Plane Path Locking

Fractalpus separates contributor workflows into two explicit trust modes:

| Mode | Scope | Capabilities |
| :--- | :--- | :--- |
| **Mode 1: Co-Swarm / Trusted Maintainer** | Maintainers and explicitly trusted collaborators on repository branches | Full local/CI verification, branch merges, and control-plane maintenance subject to review. |
| **Mode 2: Untrusted Internet Fork PR** | External fork pull requests | Read-only `pull_request` checks only; zero secret access; deterministic shield scan; human maintainer sign-off required before merge. |

### Control-Plane Path Locking & Verdicts
- **CODEOWNERS Locks:** Sensitive control-plane paths—including `.github/workflows/`, `CODEOWNERS`, `SECURITY.md`, `hooks/`, `scripts/`, and core policy modules—are locked to repository maintainers.
- **Verdict Levels:**
  - `ALLOW` (Pass): Normal product/documentation paths with no Unicode, injection, or hygiene findings.
  - `REVIEW_REQUIRED`: Touches sensitive control-plane paths or triggers medium-severity heuristics; requires explicit maintainer sign-off (`requires_maintainer_signoff: true`).
  - `BLOCK`: High-severity findings such as Trojan Source bidi controls, `U+E0000`..`U+E007F` tag smuggling, prompt-injection payloads, or hygiene violations (`requires_security_audit: true`).

---

## 5. CLI Reference (`scripts/oss_shield_check.py`)

`scripts/oss_shield_check.py` is the shipped CLI entrypoint for local pre-PR checks and CI gates.

### Common Usage
```bash
# Scan a git commit range with JSON output
python scripts/oss_shield_check.py --base origin/main --head HEAD --json

# Scan a git range and render a Markdown summary
python scripts/oss_shield_check.py --base origin/main --head HEAD --markdown

# Scan a unified diff file and PR metadata JSON
python scripts/oss_shield_check.py --diff-file pr.diff --metadata-json pr_meta.json --json

# Scan specific paths and fail on REVIEW_REQUIRED as well as BLOCK
python scripts/oss_shield_check.py --paths .github/workflows/ci.yml --fail-on-review
```

### Exit Codes
- `0`: `ALLOW` (or `REVIEW_REQUIRED` when `--fail-on-review` is not set).
- `1`: CLI usage or input error (e.g., `--base` without `--head`, missing input flags, or missing file).
- `2`: `BLOCK` verdict (or `REVIEW_REQUIRED` when `--fail-on-review` is set).

*(Note: `scripts/oss_shield_check.py` is present in this repository and delegates to `fractalpus/oss_shield.py`; no separate `scripts/oss_shield.py` wrapper is required.)*

---

## 6. Prior-Art Pyramid

The OSS Security Shield builds directly on established security research and Fractalpus's existing guardrails:

1. **Trojan Source (Boucher & Anderson, CVE-2021-42574):** Demonstrated how bidirectional Unicode control characters subvert human code review across compilers and editors.
2. **OWASP Top 10 for LLM Applications (LLM01: Prompt Injection):** Defines indirect prompt injection via untrusted external data sources (PRs, issues, documents) and the requirement for strict data/instruction separation.
3. **GitHub Security Lab — `pull_request_target` ("Pwn-Request") Guidance:** Documents how checking out untrusted fork code in privileged workflow contexts leads to token and secret exfiltration.
4. **Fractalpus Internal Guardrails:**
   - `scripts/check_public_hygiene.py`: Enforces public-repo hygiene by blocking secret token families, private key headers, local filesystem paths, and RFC1918 private IPs.
   - **Hard Privacy Rail:** Real desktop/browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4` excluded via `.gitignore`); the public repo contains approved synthetic artwork/SVGs only.
   - `hooks/guard_universal_safety.py`: Provides runtime command and safety guards for agentic execution.
