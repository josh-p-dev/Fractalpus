# Guard Parity Fixes (`#1299`)

Fixes reported from `josh-p-dev/LithicLife_Dev` (`v2.11.0`) in `hooks/fractal_topology_guard.py`:

1. **L2 read-only exemption:** Added `and not is_exempt_readonly` to the L2 `track_unbranched` check so read-only commands do not consume L2's 8-step cap.
2. **L0 `bus retire --archive` & per-pattern counters:** Exempted `bus retire --archive` from `_L0_OPS_PATTERNS` to align with `rules/AGENTS.md` auto-archive hygiene, and keyed `_record_l0_ops_hit` by `(session_id, pattern_label)`.
3. **PowerShell continuations & `.local/` redirects:** Updated `_is_exempt_readonly_meta_cmd` to normalize PowerShell backtick line continuations (`` `\n ``) and allow safe redirects strictly under `.local/` (without `..` traversal), while still blocking `$(`, inline backticks, and arbitrary redirects.
4. **L2 denial message:** Updated the L2 unbranched step-cap denial text to reference `fractalpus bus launch-one --level L3` and sniper mode for `< 4`-file hotfixes.
