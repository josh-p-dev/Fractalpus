# Cross-Family Peer Reviewers (`v3.6.0`)

**Run fast Helium/Neon models for high-throughput Fractalpus orchestration — and optionally consult external expert models (canonical `models.peer_sniper: "gpt-6.3-astra"`, opt-in via `models.peer_sniper_enabled: true`) at key architectural, PR review, security/concurrency, and root-cause forensics boundaries.**

> **Canonical `v3.6.0` Default Policy (Strictly Opt-In):**
> - `models.peer_sniper`: `"gpt-6.3-astra"`
> - `models.peer_sniper_enabled`: `false` (disabled by default; zero silent external API calls)
> - `peer_reviewers.codex.enabled`: `false` · `peer_reviewers.claude_code.enabled`: `false`
> - **Orchestration Ban Separation:** Substrings `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, and `hydrogen` are in `banned_models.universal_substrings` and are **never** used or recommended as active/default internal orchestration tiers.

---

## The Multiplier Effect

Single-family swarms can share blind spots. Pairing **high-throughput Fractalpus orchestration** (fast, inexpensive subscription models doing parallel implementation, testing, and coordination) with **targeted cross-family expert consultation** gives you a result that is far greater than the sum of its parts:

- **High-throughput execution:** Your `L0`–`L3` and worker lanes stay fast, cheap, and parallel.
- **Independent second opinion:** At high-leverage boundaries — non-trivial PRs, architectural shifts, security/concurrency-sensitive changes, and root-cause forensics — Fractalpus programmatically consults an external model family (such as Claude Code or ChatGPT Codex CLI) to catch blind spots before code lands.

---

## Dead-Simple Enablement

You can enable a cross-family peer reviewer in either of two ways:

1. **Tell your agent:**
   - `"enable Claude Code peer review"`
   - `"enable Codex peer review"`
2. **Run one CLI command:**
   ```bash
   fractalpus peer-review enable claude-code
   # or:
   fractalpus peer-review enable codex
   ```

### Managing & Running Peer Review

```bash
# Check configured providers, availability, and policy caps
fractalpus peer-review status

# Run an on-demand peer review against the current PR scope
fractalpus peer-review run --scope pr

# Disable a provider cleanly
fractalpus peer-review disable claude-code
# or:
fractalpus peer-review disable codex
```

---

## Key Guarantees

- **100% optional:** Strongly recommended if you already have Claude Code or ChatGPT Codex subscriptions, but **never required**. If a provider is not enabled or its CLI is unavailable, Fractalpus gracefully degrades to same-harness independent verification.
- **Zero reminders needed:** Once enabled, Fractalpus automatically surfaces the peer reviewer at key decision boundaries via `capabilities --json` and action-time discovery — no manual prompting or babysitting required.
- **Hard anti-slop cap:** Enforces `max_passes_per_pr = 1` and automatically skips trivial `< 4`-file or doc-only diffs so cross-family consultation never turns into infinite review-loop slop.
- **Clean config separation:** `peer_reviewers` in `.ops/fractalpus.json` is strictly for external cross-family consultation and is completely separate from local orchestration `banned_models`.
