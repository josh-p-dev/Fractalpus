#!/usr/bin/env python3
"""Live Metabolic Bounty Hunt CLI (Tier-B Safe, Read-Only Discovery).

Discovers open-source software bounties across GitHub (Algora, Polar, Opire,
and generic USD-denominated bounty issues), computes calibrated Net Expected
Value (Net EV), renders a standalone Dad-Proof R7 submission queue HTML report
with copy-ready commands, and harvests reusable ``smartscript.v2`` portals.

Safety invariants (Tier-B rail):
- Strict read-only ``gh`` command guard (``assert_read_only_gh_command``).
- Never auto-forks, auto-comments, auto-reviews, or auto-opens PRs.
- Strips secrets/tokens/keys from subprocess environments via
  ``build_sanitized_subprocess_env``.
- Validates harvested ``smartscript.v2`` portals against secret and
  machine-local path leaks.
- Zero invented hard caps on concurrency, queries, or candidate counts.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import html
import json
import math
import os
from pathlib import Path
import re
import tempfile
import subprocess
from typing import Any
from urllib.parse import quote, urlparse

SCHEMA_VERSION = "live_metabolic_hunt.v1"
PORTAL_SCHEMA_VERSION = "smartscript.v2"

DEFAULT_QUERIES: tuple[str, ...] = (
    'is:issue is:open is:public "algora" "$" language:python',
    'is:issue is:open is:public "polar" "$" language:typescript',
    'is:issue is:open is:public "opire" "$" language:rust',
    'is:issue is:open is:public label:bounty "$" language:go',
    'is:issue is:open is:public "/bounty" "$" language:python',
    'is:issue is:open is:public label:bounty "algora" language:rust',
)

FORBIDDEN_GH_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("pr", "create"),
        ("pr", "merge"),
        ("pr", "comment"),
        ("pr", "close"),
        ("pr", "edit"),
        ("pr", "review"),
        ("pr", "reopen"),
        ("pr", "ready"),
        ("repo", "fork"),
        ("repo", "create"),
        ("repo", "delete"),
        ("repo", "edit"),
        ("repo", "rename"),
        ("repo", "archive"),
        ("issue", "create"),
        ("issue", "comment"),
        ("issue", "close"),
        ("issue", "edit"),
        ("issue", "reopen"),
        ("issue", "transfer"),
        ("issue", "pin"),
        ("issue", "unpin"),
        ("gist", "create"),
        ("gist", "edit"),
        ("gist", "delete"),
        ("release", "create"),
        ("release", "edit"),
        ("release", "delete"),
        ("label", "create"),
        ("label", "edit"),
        ("label", "delete"),
    }
)

_ALLOWED_READONLY_GH_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("search", "issues"),
        ("search", "prs"),
        ("issue", "list"),
        ("issue", "view"),
        ("pr", "list"),
        ("pr", "view"),
    }
)

_GH_API_WRITE_FLAGS: frozenset[str] = frozenset(
    {"-f", "-F", "--field", "--raw-field", "--input"}
)

_GH_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"-R", "--repo", "--hostname"})

_USD_DOLLAR_RE = re.compile(
    r"(?<!-)(?:US)?\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_USD_PREFIX_RE = re.compile(
    r"(?<![A-Za-z-])USD\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_USD_SUFFIX_RE = re.compile(
    r"(?<![0-9A-Za-z-])([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*USD(?![A-Za-z])",
    re.IGNORECASE,
)
_BOUNTY_SLASH_RE = re.compile(
    r"/bounty\s+\$?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_BOUNTY_SLASH_CUE_RE = re.compile(r"/bounty\s+\$?\s*[1-9]", re.IGNORECASE)
_BOUNTY_CONTEXT_CUE_RE = re.compile(
    r"(?i)(?:\b(?:bounty|reward|algora|polar|opire|pledge|prize|payout|paid|grant|sponsor(?:ed)?)\b|💎|💰)"
)
_NON_BOUNTY_MONEY_CONTEXT_RE = re.compile(
    r"(?i)\b(?:sales|revenue|arr|mrr|loss(?:es)?|lost|damage(?:s)?|budget|invoice(?:s)?|"
    r"billing|funding|valuation|market|worth|savings?|spend(?:ing)?|fee(?:s)?|"
    r"transaction(?:s)?|volume|affected|turnover|profit|cost(?:s|ing)?)\b"
)
_PUBLIC_QUALIFIER_RE = re.compile(r"(?i)(?:^|\s)is:public(?:\s|$)")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?i)(?<![A-Za-z])[a-z]:[\\/][^\s\"'<>|]+")
_REPO_FROM_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/(\d+)",
    re.IGNORECASE,
)
_REPO_FROM_API_URL_RE = re.compile(
    r"https?://api\.github\.com/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PORTAL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_SECRET_EXACT_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "OPENROUTER_API_KEY",
        "JEV_API_KEY",
        "SYSTEMONE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DATABASE_URL",
        "REDIS_URL",
        "MONGO_URL",
        "MONGODB_URI",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "TWINE_PASSWORD",
        "CARGO_REGISTRY_TOKEN",
        "HF_TOKEN",
        "HUGGINGFACE_TOKEN",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
        "NETRC",
        "DOCKER_AUTH_CONFIG",
    }
)
_SECRET_ENV_SUFFIXES: tuple[str, ...] = (
    "_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASS",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_DSN",
    "_AUTH",
    "_COOKIE",
    "_PRIVATE_KEY",
    "_APIKEY",
)
_SECRET_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_",
    "SLACK_",
    "DISCORD_",
    "STRIPE_",
    "TWILIO_",
    "SENDGRID_",
    "CLOUDFLARE_",
    "SUPABASE_",
    "VERCEL_",
    "NETLIFY_",
    "COOKIE",
    "AUTH_",
    "SECRET_",
    "PRIVATE_",
    "OPENAI_",
    "ANTHROPIC_",
    "OPENROUTER_",
    "JEV_",
    "SYSTEMONE_",
)
_SECRET_ENV_CONTAINS: tuple[str, ...] = (
    "CREDENTIAL",
    "PASSWORD",
    "SECRET",
    "_TOKEN_",
    "_KEY_",
)
_SAFE_EXACT_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "COMSPEC",
        "WINDIR",
        "PATHEXT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONDONTWRITEBYTECODE",
        "CARGO_HOME",
        "CARGO_TARGET_DIR",
        "RUSTUP_HOME",
        "GOPATH",
        "GOROOT",
        "GOMODCACHE",
        "GOCACHE",
        "NODE_ENV",
        "NPM_CONFIG_CACHE",
        "CI",
        "TERM",
        "COLORTERM",
        "TZ",
        "SHELL",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "APPDATA",
        "LOCALAPPDATA",
    }
)
_SAFE_ENV_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")

# Leak detection patterns (assembled dynamically to avoid embedding local path literals).
_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_sk", re.compile(r"\b" + "sk-" + r"[A-Za-z0-9_-]{8,}")),
    ("github_pat_classic", re.compile(r"\b" + "ghp_" + r"[A-Za-z0-9]{10,}")),
    ("github_token_prefix", re.compile(r"\b" + "gh[ousr]_" + r"[A-Za-z0-9]{10,}")),
    ("github_pat_fine", re.compile(r"\b" + "github_pat_" + r"[A-Za-z0-9_]{10,}")),
    ("aws_access_key", re.compile(r"\b" + "AKIA" + r"[0-9A-Z]{8,}")),
    ("bearer_header", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{20,}")),
    (
        "private_key_block",
        re.compile(r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY-----"),
    ),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{10,}")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}")),
)
_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows_user_path",
        re.compile(r"(?i)(?<![A-Za-z])[a-z]:[\\/]+" + "use" + r"rs[\\/]+[^\\/\s\"']+"),
    ),
    (
        "windows_repo_drive_path",
        re.compile(r"(?i)(?<![A-Za-z])[c-z]:[\\/]+" + "fracta" + r"lpus"),
    ),
    (
        "posix_user_path",
        re.compile(r"/(?:ho" + "me|Us" + r"ers)/[^/\s\"']+"),
    ),
)


class TierBViolationError(ValueError):
    """Raised when a command attempts to bypass the Tier-B read-only safety rail."""


def _import_repo_modules() -> dict[str, Any]:
    """Optionally load Fractalpus modules without clobbering ``sys.modules``."""
    loaded: dict[str, Any] = {}
    try:
        from fractalpus.sovereign import squad_process as _sp

        loaded["compute_adaptive_concurrency"] = _sp.compute_adaptive_concurrency
        loaded["AutonomicProcessRunner"] = _sp.AutonomicProcessRunner
        loaded["SquadTopology"] = _sp.SquadTopology
        loaded["SquadMemberSlot"] = _sp.SquadMemberSlot
    except Exception:
        pass

    try:
        from fractalpus.sovereign import ephemeral_mind as _em

        loaded["IndividualCartridge"] = _em.IndividualCartridge
    except Exception:
        pass

    try:
        from fractalpus.budget import ledger as _bl

        loaded["OPENROUTER_DEEPSEEK_V41_1214_MODEL"] = (
            _bl.OPENROUTER_DEEPSEEK_V41_1214_MODEL
        )
        loaded["HOSTED_JEV_MODEL_ID"] = _bl.HOSTED_JEV_MODEL_ID
    except Exception:
        pass

    try:
        from fractalpus import jev_adapter as _ja

        loaded["jev_ask_pack"] = _ja.ask_pack
        loaded["jev_is_configured"] = _ja.is_configured
        loaded["jev_default_model"] = _ja.DEFAULT_MODEL
    except Exception:
        pass

    try:
        from fractalpus.smartscripts import dag as _dag

        loaded["DagPlan"] = _dag.DagPlan
        loaded["lift_plan"] = _dag.lift_plan
    except Exception:
        pass
    return loaded


def _fallback_adaptive_concurrency(task_count: int) -> int:
    """Pure-stdlib CPU-adaptive fallback when ``squad_process`` is unavailable."""
    if task_count <= 1:
        return max(1, task_count)
    cpus = max(1, int(os.cpu_count() or 4))
    return max(1, min(task_count, cpus * 4))


def _resolve_concurrency(task_count: int, repo_mods: Mapping[str, Any]) -> int:
    fn = repo_mods.get("compute_adaptive_concurrency")
    if callable(fn):
        try:
            return max(1, int(fn(task_count)))
        except Exception:
            pass
    return _fallback_adaptive_concurrency(task_count)


def _extract_usd_matches(text: str) -> list[tuple[float, int, int]]:
    """Extract positive USD amounts with their character spans from ``text``."""
    matches: list[tuple[float, int, int]] = []
    for pattern in (_USD_DOLLAR_RE, _USD_PREFIX_RE, _USD_SUFFIX_RE):
        for match in pattern.finditer(text):
            raw_num = match.group(1).replace(",", "")
            try:
                value = float(raw_num)
            except ValueError:
                continue
            if value > 0.0:
                matches.append((round(value, 2), match.start(), match.end()))
    return matches


def _is_non_bounty_money_window(text: str, start: int, end: int) -> bool:
    """Return True when a dollar figure appears in non-bounty financial context."""
    window = text[max(0, start - 32) : min(len(text), end + 40)]
    return bool(_NON_BOUNTY_MONEY_CONTEXT_RE.search(window))


def _has_bounty_cue_window(text: str, start: int, end: int) -> bool:
    """Return True when a dollar figure appears near explicit bounty/reward cues."""
    window = text[max(0, start - 48) : min(len(text), end + 48)]
    return bool(_BOUNTY_CONTEXT_CUE_RE.search(window))


def parse_bounty_usd(
    text: str,
    *,
    title: str = "",
    labels: Sequence[str] = (),
) -> float | None:
    """Parse a positive USD bounty amount with contextual reward attribution.

    Prioritizes explicit ``/bounty`` commands, bounty labels, issue titles, and
    reward-attributed lines over unrelated dollar amounts (e.g. affected sales).
    """
    body_text = text if isinstance(text, str) else ""
    title_text = title if isinstance(title, str) else ""
    combined_slash = f"{title_text}\n{body_text}"

    # 1. Explicit /bounty slash command has highest authority.
    slash_amounts: list[float] = []
    for match in _BOUNTY_SLASH_RE.finditer(combined_slash):
        raw_num = match.group(1).replace(",", "")
        try:
            value = float(raw_num)
        except ValueError:
            continue
        if value > 0.0:
            slash_amounts.append(round(value, 2))
    if slash_amounts:
        return max(slash_amounts)

    # 2. Explicit USD amount carried in issue labels (e.g. "💎 $25", "bounty: $100").
    label_amounts: list[float] = []
    for raw_label in labels:
        lbl = str(raw_label or "").strip()
        if not lbl:
            continue
        for val, _, _ in _extract_usd_matches(lbl):
            label_amounts.append(val)
    if label_amounts:
        return max(label_amounts)

    # 3. Title-level bounty attribution.
    if title_text.strip():
        title_contextual: list[float] = []
        title_clean: list[float] = []
        for val, start, end in _extract_usd_matches(title_text):
            if _is_non_bounty_money_window(title_text, start, end):
                continue
            if _has_bounty_cue_window(title_text, start, end):
                title_contextual.append(val)
            else:
                title_clean.append(val)
        if title_contextual:
            return max(title_contextual)
        if title_clean:
            return max(title_clean)

    if not body_text.strip():
        return None

    # 4. Contextual bounty/reward attribution in body text (ignoring sales/revenue figures).
    contextual_amounts: list[float] = []
    neutral_amounts: list[float] = []
    for line in body_text.splitlines():
        if not line.strip():
            continue
        for val, start, end in _extract_usd_matches(line):
            if _is_non_bounty_money_window(line, start, end):
                continue
            if _has_bounty_cue_window(line, start, end):
                contextual_amounts.append(val)
            else:
                neutral_amounts.append(val)

    if contextual_amounts:
        return max(contextual_amounts)
    if neutral_amounts:
        return max(neutral_amounts)
    return None


def detect_bounty_platform(text: str, labels: Sequence[str] = ()) -> str:
    """Detect the bounty platform from issue text and labels."""
    parts = [text if isinstance(text, str) else ""]
    parts.extend(str(lbl) for lbl in labels if lbl is not None)
    blob = " ".join(parts).lower()
    if not blob.strip():
        return "unknown"

    if "algora" in blob:
        return "algora"
    if "polar.sh" in blob or re.search(r"\bpolar\b", blob):
        return "polar"
    if "opire.dev" in blob or re.search(r"\bopire\b", blob):
        return "opire"
    if _BOUNTY_SLASH_CUE_RE.search(blob):
        return "algora"
    if re.search(r"\b(?:bounty|reward)\b", blob) or parse_bounty_usd(text) is not None:
        return "github"
    return "unknown"


def compute_net_ev_usd(
    bounty_usd: float,
    solvability: float,
    token_cost_usd: float = 0.0,
) -> float:
    """Compute Net Expected Value in USD for a bounty candidate."""
    clamped_solv = max(0.0, min(1.0, float(solvability)))
    non_neg_cost = max(0.0, float(token_cost_usd))
    return round(float(bounty_usd) * clamped_solv - non_neg_cost, 4)


def rank_and_filter_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    max_competing_prs: int | None = None,
    top: int | None = None,
) -> list[dict[str, Any]]:
    """Compute ``net_ev_usd``, apply optional filters, and sort descending by EV.

    Fail-closed competition gate: candidates with unknown ``open_competing_prs``
    (``None``) are preserved as ``None`` and excluded whenever
    ``max_competing_prs`` is set.
    """
    enriched: list[dict[str, Any]] = []
    for raw in candidates:
        item = dict(raw)
        bounty_usd = float(item.get("bounty_usd", 0.0) or 0.0)
        solvability = float(item.get("solvability", 0.0) or 0.0)
        token_cost_usd = float(item.get("token_cost_usd", 0.0) or 0.0)
        raw_competing = item.get("open_competing_prs")
        if raw_competing is None:
            competing: int | None = None
        else:
            try:
                competing = max(0, int(raw_competing))
            except (TypeError, ValueError):
                competing = None
        item["bounty_usd"] = round(bounty_usd, 2)
        item["solvability"] = round(max(0.0, min(1.0, solvability)), 4)
        item["token_cost_usd"] = round(max(0.0, token_cost_usd), 4)
        item["open_competing_prs"] = competing
        item["net_ev_usd"] = compute_net_ev_usd(
            item["bounty_usd"],
            item["solvability"],
            item["token_cost_usd"],
        )
        if max_competing_prs is not None:
            if competing is None or competing > max_competing_prs:
                continue
        enriched.append(item)

    enriched.sort(
        key=lambda c: (
            -float(c["net_ev_usd"]),
            -float(c["bounty_usd"]),
            int(c["open_competing_prs"]) if c["open_competing_prs"] is not None else 10**9,
            str(c.get("issue_url", "")),
        )
    )
    if top is not None:
        return enriched[: max(0, int(top))]
    return enriched


def _extract_gh_positionals(tokens: Sequence[str]) -> list[str]:
    """Extract non-flag positional tokens while respecting global ``gh`` flags."""
    positionals: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            positionals.extend(tokens[i + 1 :])
            break
        if tok in _GH_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f"{flag}=") for flag in _GH_GLOBAL_VALUE_FLAGS):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok.lower())
        i += 1
    return positionals


_GH_API_SAFE_LONG_VALUE_FLAGS: frozenset[str] = frozenset(
    {"--header", "--jq", "--template", "--cache", "--preview", "--hostname"}
)
_GH_API_SAFE_LONG_BOOL_FLAGS: frozenset[str] = frozenset(
    {"--include", "--paginate", "--slurp", "--verbose", "--silent", "--help"}
)


def _validate_gh_api_args(tokens: Sequence[str]) -> None:
    """Ensure ``gh api`` invocations are strictly read-only HTTP GET calls."""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in _GH_API_WRITE_FLAGS:
            raise TierBViolationError(
                f"Tier-B violation: forbidden gh api write flag {tok!r}"
            )
        if tok.startswith("--"):
            flag_name, has_eq, flag_val = tok.partition("=")
            if flag_name in ("--field", "--raw-field", "--input"):
                raise TierBViolationError(
                    f"Tier-B violation: forbidden gh api write flag {tok!r}"
                )
            if flag_name == "--method":
                if has_eq:
                    method = flag_val.strip().upper()
                else:
                    if i + 1 >= len(tokens):
                        raise TierBViolationError(
                            "Tier-B violation: gh api method flag missing value"
                        )
                    method = tokens[i + 1].strip().upper()
                    i += 1
                if method != "GET":
                    raise TierBViolationError(
                        f"Tier-B violation: gh api HTTP method {method!r} is forbidden (GET only)"
                    )
                i += 1
                continue
            if flag_name in _GH_API_SAFE_LONG_VALUE_FLAGS:
                i += 1 if has_eq else 2
                continue
            if flag_name in _GH_API_SAFE_LONG_BOOL_FLAGS:
                i += 1
                continue
            raise TierBViolationError(
                f"Tier-B violation: disallowed gh api flag {tok!r}"
            )
        if tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            consumed_next = False
            for pos, ch in enumerate(cluster):
                if ch in ("f", "F"):
                    raise TierBViolationError(
                        f"Tier-B violation: forbidden gh api write flag in {tok!r}"
                    )
                if ch == "X":
                    rest_val = cluster[pos + 1 :]
                    if rest_val.startswith("="):
                        rest_val = rest_val[1:]
                    if rest_val:
                        method = rest_val.strip().upper()
                    else:
                        if i + 1 >= len(tokens):
                            raise TierBViolationError(
                                "Tier-B violation: gh api method flag missing value"
                            )
                        method = tokens[i + 1].strip().upper()
                        consumed_next = True
                    if method != "GET":
                        raise TierBViolationError(
                            f"Tier-B violation: gh api HTTP method {method!r} is forbidden (GET only)"
                        )
                    break
                if ch in ("H", "q", "t"):
                    rest_val = cluster[pos + 1 :]
                    if not rest_val:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        i += 1


def assert_read_only_gh_command(argv: Sequence[str]) -> None:
    """Enforce the Tier-B read-only rail on ``gh`` subprocess invocations."""
    if not argv:
        raise TierBViolationError("Tier-B violation: empty command argv")
    tokens = [str(part) for part in argv]
    exe = Path(tokens[0]).name.lower()
    if exe not in {"gh", "gh.exe"}:
        raise TierBViolationError(
            f"Tier-B violation: expected 'gh' executable, got {tokens[0]!r}"
        )

    rest = tokens[1:]
    if not rest:
        raise TierBViolationError("Tier-B violation: missing gh subcommand")

    # Reject any forbidden mutation pair appearing in positional tokens.
    positionals = _extract_gh_positionals(rest)
    if not positionals:
        raise TierBViolationError("Tier-B violation: no gh subcommand provided")

    if len(positionals) >= 2:
        pair = (positionals[0], positionals[1])
        if pair in FORBIDDEN_GH_SUBCOMMANDS:
            raise TierBViolationError(
                f"Tier-B violation: forbidden mutation command 'gh {pair[0]} {pair[1]}'"
            )

    if positionals[0] == "api":
        # Find the api token itself and validate all remaining arguments.
        api_idx = next(
            (idx for idx, t in enumerate(rest) if t.lower() == "api"),
            0,
        )
        _validate_gh_api_args(rest[api_idx + 1 :])
        return

    if len(positionals) < 2:
        raise TierBViolationError(
            f"Tier-B violation: incomplete or disallowed gh command 'gh {positionals[0]}'"
        )

    pair = (positionals[0], positionals[1])
    if pair not in _ALLOWED_READONLY_GH_SUBCOMMANDS:
        raise TierBViolationError(
            f"Tier-B violation: disallowed gh subcommand 'gh {pair[0]} {pair[1]}'"
        )


def _is_secret_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in _SECRET_EXACT_ENV_KEYS:
        return True
    if upper.startswith(_SECRET_ENV_PREFIXES):
        return True
    if upper.endswith(_SECRET_ENV_SUFFIXES):
        return True
    if any(marker in upper for marker in _SECRET_ENV_CONTAINS):
        return True
    return False


def _is_safe_toolchain_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in _SAFE_EXACT_ENV_KEYS:
        return True
    return upper.startswith(_SAFE_ENV_PREFIXES)


def build_sanitized_subprocess_env(
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copied environment dict with all secrets stripped and toolchain preserved."""
    source = os.environ if base_env is None else base_env
    sanitized: dict[str, str] = {}
    for raw_key, raw_val in source.items():
        key = str(raw_key)
        if _is_secret_env_key(key):
            continue
        if _is_safe_toolchain_env_key(key):
            sanitized[key] = str(raw_val)
    return sanitized


def _extract_repo_and_number(candidate: Mapping[str, Any]) -> tuple[str, int | None]:
    repo = str(candidate.get("repo", "") or "").strip()
    issue_num_raw = candidate.get("issue_number")
    issue_num: int | None = None
    if issue_num_raw is not None:
        try:
            issue_num = int(issue_num_raw)
        except (TypeError, ValueError):
            issue_num = None

    issue_url = str(candidate.get("issue_url", "") or "").strip()
    match = _REPO_FROM_URL_RE.search(issue_url)
    if match:
        if not repo:
            repo = match.group(1)
        if issue_num is None:
            issue_num = int(match.group(2))

    if not _SAFE_REPO_RE.match(repo):
        repo = "owner/repo"
    return repo, issue_num


def _sanitize_cmd_label(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    cleaned = cleaned.replace('"', "'")
    cleaned = re.sub(r"[$`\\]+", "", cleaned)
    return re.sub(r" {2,}", " ", cleaned).strip()


def _has_verified_local_test_receipts(candidate: Mapping[str, Any]) -> bool:
    """Return True only when real local fail-before/pass-after receipts exist."""
    receipts = candidate.get("verification_receipts")
    source = receipts if isinstance(receipts, Mapping) else candidate
    before = source.get("test_before_exit_code")
    after = source.get("test_after_exit_code")
    if isinstance(before, bool) or isinstance(after, bool):
        return False
    if not isinstance(before, int) or not isinstance(after, int):
        return False
    return before != 0 and after == 0


def build_copy_ready_commands(candidate: Mapping[str, Any]) -> dict[str, str]:
    """Build copy-ready human-executed GitHub commands without running them."""
    repo, issue_num = _extract_repo_and_number(candidate)
    raw_title = _sanitize_cmd_label(str(candidate.get("title", "") or "Fix bounty issue"))
    pr_title = f"Fix: {raw_title[:80]}" if raw_title else "Fix bounty issue"
    fixes_ref = f"Fixes #{issue_num}. " if issue_num is not None else ""
    if _has_verified_local_test_receipts(candidate):
        receipts = candidate.get("verification_receipts")
        source = receipts if isinstance(receipts, Mapping) else candidate
        before = int(source["test_before_exit_code"])
        pr_body = (
            f"{fixes_ref}Verified locally in an isolated sandbox "
            f"(before_exit={before}, after_exit=0)."
        )
    else:
        pr_body = f"{fixes_ref}Local sandbox verification: PENDING."

    return {
        "fork_cmd": f"gh repo fork {repo} --clone=false",
        "clone_cmd": f"git clone https://github.com/{repo}.git",
        "pr_create_cmd": (
            f'gh pr create --repo {repo} --title "{pr_title}" --body "{pr_body}"'
        ),
    }


def _redact_diagnostic_text(text: str) -> str:
    """Scrub secret tokens and machine-local paths from exported diagnostics."""
    cleaned = str(text or "")
    for _, pattern in _SECRET_VALUE_PATTERNS:
        cleaned = pattern.sub("[REDACTED_SECRET]", cleaned)
    for _, pattern in _LOCAL_PATH_PATTERNS:
        cleaned = pattern.sub("<local_path>", cleaned)
    cleaned = _WINDOWS_DRIVE_PATH_RE.sub("<local_path>", cleaned)
    return cleaned


def _normalize_public_path_label(path: Path, *, fallback: str) -> str:
    """Return a portable relative path label with zero machine-local drive/user segments."""
    if not path.is_absolute():
        posix = path.as_posix()
        try:
            _scan_payload_for_leaks(posix, field_path="path_label")
            return posix
        except ValueError:
            return fallback
    return fallback


def _scan_payload_for_leaks(value: Any, *, field_path: str = "portal") -> None:
    """Recursively reject secret tokens or machine-local user/drive paths."""
    if isinstance(value, str):
        for label, pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                raise ValueError(
                    f"Portal hygiene violation ({label}) detected in {field_path}"
                )
        for label, pattern in _LOCAL_PATH_PATTERNS:
            if pattern.search(value):
                raise ValueError(
                    f"Portal hygiene violation ({label}) detected in {field_path}"
                )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _scan_payload_for_leaks(str(k), field_path=f"{field_path}.<key>")
            _scan_payload_for_leaks(v, field_path=f"{field_path}.{k}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for idx, item in enumerate(value):
            _scan_payload_for_leaks(item, field_path=f"{field_path}[{idx}]")


def harvest_battle_forged_portal(
    *,
    portal_id: str,
    name: str,
    description: str,
    stack: str,
    deterministic_command: Sequence[str],
    inputs: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
    jev_gate_question: Mapping[str, Any] | None = None,
    tags: Sequence[str] = (),
) -> dict[str, Any]:
    """Compile and leak-validate a canonical ``smartscript.v2`` Portal JSON dict."""
    norm_id = str(portal_id or "").strip()
    if not _PORTAL_ID_RE.match(norm_id):
        raise ValueError(
            f"portal_id must match {_PORTAL_ID_RE.pattern!r}, got {portal_id!r}"
        )
    if isinstance(deterministic_command, (str, bytes)):
        raise TypeError("deterministic_command must be a sequence of string tokens")
    cmd = [str(part) for part in deterministic_command if str(part).strip()]
    if not cmd:
        raise ValueError("deterministic_command must contain at least one non-empty token")

    nodes: list[dict[str, Any]] = [
        {
            "id": "s0_deterministic_exec",
            "kind": "det",
            "depends_on": [],
            "optional_stub": False,
            "spec": {
                "command": cmd,
                "effect_class": "pure",
                "idempotent": True,
                "sanitized_env": True,
                "read_only": True,
                "tier": "s0",
            },
        }
    ]
    tier = "s0"
    if jev_gate_question is not None:
        tier = "s0_plus_s1"
        raw_wire = str(
            jev_gate_question.get("wire_type")
            or jev_gate_question.get("type")
            or "noul"
        ).strip().lower()
        if raw_wire not in {"noul", "choice", "score", "box"}:
            raise ValueError(
                f"jev_gate_question wire_type must be one of noul/choice/score/box, got {raw_wire!r}"
            )
        nodes.append(
            {
                "id": "s1_jev_gate",
                "kind": "jev_s1",
                "depends_on": ["s0_deterministic_exec"],
                "optional_stub": False,
                "spec": {
                    "wire_type": raw_wire,
                    "model_family": "jev-1.16.0",
                    "trigger": "on_artifact_ready",
                    "question": dict(jev_gate_question),
                    "tier": "s1",
                },
            }
        )

    portal: dict[str, Any] = {
        "schema_version": PORTAL_SCHEMA_VERSION,
        "plan_id": norm_id,
        "metadata": {
            "name": str(name).strip(),
            "description": str(description).strip(),
            "stack": str(stack).strip().lower(),
            "tier": tier,
            "inputs": dict(inputs or {}),
            "outputs": dict(outputs or {}),
            "tags": [str(tag).strip() for tag in tags if str(tag).strip()],
            "safety": {
                "tier_b_enforced": True,
                "sanitized_env": True,
                "read_only_default": True,
            },
        },
        "nodes": nodes,
        "topo_order": [node["id"] for node in nodes],
    }
    _scan_payload_for_leaks(portal, field_path=f"portal:{norm_id}")

    # Validate against canonical smartscript.v2 DAG loader when available.
    repo_mods = _import_repo_modules()
    dag_plan_cls = repo_mods.get("DagPlan")
    lift_plan_fn = repo_mods.get("lift_plan")
    if dag_plan_cls is not None and callable(lift_plan_fn):
        loaded = dag_plan_cls.from_dict(portal)
        lifted = lift_plan_fn(portal)
        portal = loaded.to_dict()
        if lifted.canonical_hash() != loaded.canonical_hash():
            raise ValueError(f"Canonical smartscript.v2 lift mismatch for portal {norm_id!r}")
    return portal


def _safe_href(raw_url: Any) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return "#"
    parsed = urlparse(url)
    if parsed.scheme in {"https", "http"} and parsed.netloc:
        return html.escape(url, quote=True)
    return "#"


def render_submission_queue_html(manifest: Mapping[str, Any]) -> str:
    """Render a standalone Dad-Proof R7 HTML submission queue report."""
    mode = html.escape(str(manifest.get("mode", "dry-run")), quote=True)
    generated = html.escape(str(manifest.get("generated_at_utc", "")), quote=True)
    schema = html.escape(str(manifest.get("schema_version", SCHEMA_VERSION)), quote=True)
    tier_b_ok = bool(manifest.get("tier_b_rail_enforced", True))
    concurrency = int(manifest.get("concurrency_used", 1) or 1)
    stripped_count = int(manifest.get("sanitized_env_stripped_count", 0) or 0)
    candidates = list(manifest.get("candidates") or ())
    portals = list(manifest.get("portals") or ())
    substrates = manifest.get("scoring_substrates") or {}
    discovery_status = str(manifest.get("discovery_status", "ok") or "ok")
    discovery_errors = list(manifest.get("discovery_errors") or ())

    total_bounty = sum(float(c.get("bounty_usd", 0.0) or 0.0) for c in candidates)
    top_ev = max((float(c.get("net_ev_usd", 0.0) or 0.0) for c in candidates), default=0.0)

    badge_text = (
        "TIER-B ENFORCED: READ-ONLY DISCOVERY"
        if tier_b_ok
        else "TIER-B WARNING: CHECK GUARD"
    )
    badge_cls = "badge-safe" if tier_b_ok else "badge-warn"

    substrate_pills = []
    if isinstance(substrates, Mapping):
        for name, meta in substrates.items():
            status = (
                meta.get("status", "unknown")
                if isinstance(meta, Mapping)
                else str(meta)
            )
            substrate_pills.append(
                f'<span class="pill">{html.escape(str(name), quote=True)}: '
                f'{html.escape(str(status), quote=True)}</span>'
            )
    substrate_html = "".join(substrate_pills) or '<span class="pill">deterministic_s0</span>'

    candidate_rows: list[str] = []
    for idx, cand in enumerate(candidates, start=1):
        title = html.escape(str(cand.get("title", "Untitled issue")), quote=True)
        repo = html.escape(str(cand.get("repo", "unknown/repo")), quote=True)
        platform = html.escape(str(cand.get("platform", "unknown")), quote=True)
        stack = html.escape(str(cand.get("stack", "multi")), quote=True)
        href = _safe_href(cand.get("issue_url", ""))
        bounty = float(cand.get("bounty_usd", 0.0) or 0.0)
        solv = float(cand.get("solvability", 0.0) or 0.0)
        raw_competing = cand.get("open_competing_prs")
        competing_display = (
            "unknown" if raw_competing is None else str(int(raw_competing))
        )
        cost = float(cand.get("token_cost_usd", 0.0) or 0.0)
        net_ev = float(cand.get("net_ev_usd", 0.0) or 0.0)
        cmds = cand.get("copy_ready_commands")
        if not isinstance(cmds, Mapping):
            cmds = build_copy_ready_commands(cand)
        fork_cmd = html.escape(str(cmds.get("fork_cmd", "")), quote=True)
        pr_cmd = html.escape(str(cmds.get("pr_create_cmd", "")), quote=True)
        clone_cmd = html.escape(str(cmds.get("clone_cmd", "")), quote=True)

        candidate_rows.append(
            f"""
            <tr>
              <td class="num">#{idx}</td>
              <td>
                <div class="repo">{repo}</div>
                <a class="issue-link" href="{href}" target="_blank" rel="noopener noreferrer">{title}</a>
                <div class="cmd-group">
                  <div class="cmd-row">
                    <code>{fork_cmd}</code>
                    <button type="button" class="copy-btn" data-cmd="{fork_cmd}">Copy fork</button>
                  </div>
                  <div class="cmd-row">
                    <code>{clone_cmd}</code>
                    <button type="button" class="copy-btn" data-cmd="{clone_cmd}">Copy clone</button>
                  </div>
                  <div class="cmd-row">
                    <code>{pr_cmd}</code>
                    <button type="button" class="copy-btn" data-cmd="{pr_cmd}">Copy PR</button>
                  </div>
                </div>
              </td>
              <td><span class="tag">{platform}</span></td>
              <td><span class="tag">{stack}</span></td>
              <td class="num">${bounty:,.2f}</td>
              <td class="num">{solv * 100:.0f}%</td>
              <td class="num">{competing_display}</td>
              <td class="num">${cost:.4f}</td>
              <td class="num ev">${net_ev:,.2f}</td>
            </tr>"""
        )

    rows_html = (
        "\n".join(candidate_rows)
        if candidate_rows
        else '<tr><td colspan="9" class="empty">No bounty candidates matched the current filters.</td></tr>'
    )

    portal_cards: list[str] = []
    for portal in portals:
        meta = portal.get("metadata") if isinstance(portal.get("metadata"), Mapping) else {}
        pid = html.escape(str(portal.get("plan_id") or portal.get("portal_id", "")), quote=True)
        pname = html.escape(str(meta.get("name") or portal.get("name", pid)), quote=True)
        pdesc = html.escape(str(meta.get("description") or portal.get("description", "")), quote=True)
        pstack = html.escape(str(meta.get("stack") or portal.get("stack", "multi")), quote=True)
        ptier = html.escape(str(meta.get("tier") or portal.get("tier", "s0")), quote=True)
        pschema = html.escape(str(portal.get("schema_version", PORTAL_SCHEMA_VERSION)), quote=True)
        raw_tags = meta.get("tags") if "tags" in meta else (portal.get("tags") or ())
        tags_html = "".join(
            f'<span class="tag">{html.escape(str(t), quote=True)}</span>'
            for t in (raw_tags or ())
        )
        cmd_preview = ""
        nodes = portal.get("nodes") or portal.get("steps") or ()
        if isinstance(nodes, Sequence) and nodes and isinstance(nodes[0], Mapping):
            spec = nodes[0].get("spec") if isinstance(nodes[0].get("spec"), Mapping) else nodes[0]
            cmd_tokens = spec.get("command") or ()
            if isinstance(cmd_tokens, str):
                cmd_preview = cmd_tokens
            else:
                cmd_preview = " ".join(str(tok) for tok in cmd_tokens)
        cmd_html = html.escape(cmd_preview, quote=True)
        portal_cards.append(
            f"""
            <article class="portal-card">
              <div class="portal-head">
                <strong>{pname}</strong>
                <span class="pill">{pschema}</span>
              </div>
              <div class="portal-meta">
                <span class="tag">{pid}</span>
                <span class="tag">{pstack}</span>
                <span class="tag">{ptier}</span>
                {tags_html}
              </div>
              <p class="portal-desc">{pdesc}</p>
              <code class="portal-cmd">{cmd_html}</code>
            </article>"""
        )

    portals_html = (
        "\n".join(portal_cards)
        if portal_cards
        else '<p class="empty">No portals harvested in this run.</p>'
    )

    alert_html = ""
    if discovery_status == "failed" or discovery_errors:
        err_items = "".join(
            f"<li>{html.escape(_redact_diagnostic_text(str(e)), quote=True)}</li>"
            for e in discovery_errors
        )
        banner_title = (
            "LIVE DISCOVERY FAILED — ZERO QUERIES SUCCEEDED"
            if discovery_status == "failed"
            else "Discovery Diagnostics / Warnings"
        )
        alert_cls = "alert-fail" if discovery_status == "failed" else "alert-warn"
        alert_html = (
            f'<section class="{alert_cls}">'
            f"<h2>{html.escape(banner_title, quote=True)}</h2>"
            f"<ul>{err_items or '<li>No additional diagnostics reported.</li>'}</ul>"
            "</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Metabolic Bounty Hunt — Submission Queue ({mode})</title>
  <style>
    :root {{
      --bg: #0b1020;
      --panel: #131b33;
      --panel-2: #192442;
      --text: #e7ecf7;
      --muted: #9aa7c7;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --border: #253359;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
      padding: 24px;
    }}
    .wrap {{ max-width: 1280px; margin: 0 auto; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 20px;
      padding: 18px 22px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
    }}
    h1 {{ margin: 0; font-size: 1.4rem; }}
    .sub {{ color: var(--muted); font-size: 0.9rem; margin-top: 4px; }}
    .badge-safe, .badge-warn {{
      display: inline-block;
      padding: 6px 12px;
      border-radius: 999px;
      font-weight: 700;
      font-size: 0.78rem;
      letter-spacing: 0.04em;
    }}
    .badge-safe {{ background: rgba(34,197,94,0.16); color: #86efac; border: 1px solid rgba(34,197,94,0.5); }}
    .badge-warn {{ background: rgba(245,158,11,0.16); color: #fde68a; border: 1px solid rgba(245,158,11,0.5); }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
      margin-bottom: 20px;
    }}
    .stat {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
    }}
    .stat .label {{ color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em; }}
    .stat .val {{ font-size: 1.35rem; font-weight: 700; margin-top: 4px; }}
    .substrates {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }}
    .pill {{
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 3px 10px;
      font-size: 0.76rem;
      color: #cbd5f5;
    }}
    section {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
      margin-bottom: 20px;
    }}
    h2 {{ margin: 0 0 12px; font-size: 1.15rem; }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
    th, td {{ padding: 12px 10px; border-bottom: 1px solid var(--border); vertical-align: top; text-align: left; }}
    th {{ color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    td.num, th.num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
    td.ev {{ color: #86efac; font-weight: 700; }}
    .repo {{ font-size: 0.78rem; color: var(--muted); }}
    .issue-link {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
    .issue-link:hover {{ text-decoration: underline; }}
    .tag {{
      display: inline-block;
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 2px 7px;
      font-size: 0.75rem;
      margin: 2px 4px 2px 0;
    }}
    .cmd-group {{ margin-top: 8px; display: grid; gap: 5px; }}
    .cmd-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
    code {{
      background: #090e1a;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 3px 7px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.76rem;
      color: #dbeafe;
      word-break: break-all;
    }}
    .copy-btn {{
      background: #1e3a5f;
      color: #e0f2fe;
      border: 1px solid #2b5485;
      border-radius: 6px;
      padding: 3px 9px;
      font-size: 0.74rem;
      cursor: pointer;
    }}
    .copy-btn:hover {{ background: #264c7c; }}
    .portal-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
      gap: 12px;
    }}
    .portal-card {{
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      display: grid;
      gap: 8px;
    }}
    .portal-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
    .portal-desc {{ margin: 0; font-size: 0.85rem; color: #cbd5e1; }}
    .portal-cmd {{ display: block; padding: 6px 8px; }}
    .empty {{ color: var(--muted); font-style: italic; }}
    .alert-fail {{ border: 1px solid rgba(239,68,68,0.65); background: rgba(127,29,29,0.28); }}
    .alert-warn {{ border: 1px solid rgba(245,158,11,0.55); background: rgba(120,53,15,0.22); }}
    .alert-fail h2 {{ color: #fca5a5; }}
    .alert-warn h2 {{ color: #fde68a; }}
    footer {{ color: var(--muted); font-size: 0.8rem; text-align: center; padding: 8px 0 20px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>Metabolic Bounty Hunt — Submission Queue</h1>
        <div class="sub">Schema: {schema} · Mode: {mode} · Generated: {generated}</div>
      </div>
      <span class="{badge_cls}">{badge_text}</span>
    </header>

    <div class="stats">
      <div class="stat"><div class="label">Ranked Candidates</div><div class="val">{len(candidates)}</div></div>
      <div class="stat"><div class="label">Total Pool (USD)</div><div class="val">${total_bounty:,.2f}</div></div>
      <div class="stat"><div class="label">Top Net EV (USD)</div><div class="val">${top_ev:,.2f}</div></div>
      <div class="stat"><div class="label">Adaptive Concurrency</div><div class="val">{concurrency}</div></div>
      <div class="stat"><div class="label">Secrets Stripped</div><div class="val">{stripped_count}</div></div>
      <div class="stat"><div class="label">Portals Harvested</div><div class="val">{len(portals)}</div></div>
    </div>

    <div class="substrates">{substrate_html}</div>
    {alert_html}

    <section>
      <h2>EV-Ranked Bounty Candidates (Human-Approved Submission Queue)</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th class="num">Rank</th>
              <th>Repository / Issue &amp; Copy-Ready Commands</th>
              <th>Platform</th>
              <th>Stack</th>
              <th class="num">Bounty</th>
              <th class="num">Solv.</th>
              <th class="num">Competing PRs</th>
              <th class="num">Token Cost</th>
              <th class="num">Net EV</th>
            </tr>
          </thead>
          <tbody>
            {rows_html}
          </tbody>
        </table>
      </div>
    </section>

    <section>
      <h2>Battle-Forged Portals Harvested</h2>
      <div class="portal-grid">
        {portals_html}
      </div>
    </section>

    <footer>
      Zero auto-fork · Zero auto-PR · Zero auto-comment · All mutations remain human-executed.
    </footer>
  </div>
  <script>
    document.querySelectorAll('.copy-btn').forEach(function (btn) {{
      btn.addEventListener('click', function () {{
        var cmd = btn.getAttribute('data-cmd') || '';
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(cmd).then(function () {{
            var prev = btn.textContent;
            btn.textContent = 'Copied';
            setTimeout(function () {{ btn.textContent = prev; }}, 1200);
          }}).catch(function () {{}});
        }}
      }});
    }});
  </script>
</body>
</html>
"""


def _default_dry_run_candidates() -> list[dict[str, Any]]:
    """Deterministic multi-language sample bounty candidates for offline dry-runs."""
    return [
        {
            "repo": "example-org/py-async-cache",
            "issue_number": 412,
            "issue_url": "https://github.com/example-org/py-async-cache/issues/412",
            "title": "Fix TTL eviction race under concurrent asyncio.gather",
            "platform": "algora",
            "stack": "python",
            "bounty_usd": 750.0,
            "solvability": 0.82,
            "token_cost_usd": 0.04,
            "open_competing_prs": 1,
            "labels": ["bounty", "algora", "bug"],
        },
        {
            "repo": "example-org/rs-parquet-lite",
            "issue_number": 188,
            "issue_url": "https://github.com/example-org/rs-parquet-lite/issues/188",
            "title": "Handle empty dictionary page without panic during decode",
            "platform": "opire",
            "stack": "rust",
            "bounty_usd": 1200.0,
            "solvability": 0.64,
            "token_cost_usd": 0.08,
            "open_competing_prs": 2,
            "labels": ["opire", "bounty", "rust"],
        },
        {
            "repo": "example-org/ts-schema-kit",
            "issue_number": 904,
            "issue_url": "https://github.com/example-org/ts-schema-kit/issues/904",
            "title": "Preserve literal union narrowing in recursive validator",
            "platform": "polar",
            "stack": "typescript",
            "bounty_usd": 500.0,
            "solvability": 0.78,
            "token_cost_usd": 0.03,
            "open_competing_prs": 0,
            "labels": ["polar", "bounty"],
        },
        {
            "repo": "example-org/go-metrics-pipe",
            "issue_number": 73,
            "issue_url": "https://github.com/example-org/go-metrics-pipe/issues/73",
            "title": "Prevent histogram bucket overflow when flushing zero-width span",
            "platform": "github",
            "stack": "go",
            "bounty_usd": 450.0,
            "solvability": 0.71,
            "token_cost_usd": 0.02,
            "open_competing_prs": 1,
            "labels": ["bounty", "go"],
        },
    ]


def _default_battle_forged_portals() -> list[dict[str, Any]]:
    """Harvest reusable ``smartscript.v2`` portals forged for bounty verification."""
    return [
        harvest_battle_forged_portal(
            portal_id="stack-test-runner-isolation",
            name="Stack-Specific Test Runner Isolation",
            description=(
                "Executes targeted test suites with a secret-stripped subprocess "
                "environment inside an isolated temporary sandbox."
            ),
            stack="multi",
            deterministic_command=[
                "python",
                "-m",
                "pytest",
                "-q",
                "--maxfail=1",
                "--disable-warnings",
            ],
            inputs={"sandbox_dir": "path", "test_selector": "str"},
            outputs={"exit_code": "int", "stdout_digest": "str"},
            tags=["sandbox", "isolation", "s0", "tier-b"],
        ),
        harvest_battle_forged_portal(
            portal_id="minimal-reproducer-harness",
            name="Minimal Reproducer Harness",
            description=(
                "Runs a single-file deterministic bug reproducer verifying failure "
                "before the patch and clean pass after the patch."
            ),
            stack="python",
            deterministic_command=[
                "python",
                "-I",
                "-S",
                "repro.py",
            ],
            inputs={"repro_script": "path", "expected_exit_code": "int"},
            outputs={"reproduced": "bool", "elapsed_ms": "float"},
            tags=["reproducer", "verification", "s0"],
        ),
        harvest_battle_forged_portal(
            portal_id="invariant-property-fuzzer",
            name="Invariant Property Fuzzer",
            description=(
                "Exercises boundary inputs and randomized edge cases against patched "
                "parsers or decoders with a Jev S1 regression gate."
            ),
            stack="rust",
            deterministic_command=[
                "cargo",
                "test",
                "--release",
                "--",
                "--nocapture",
            ],
            inputs={"crate_dir": "path", "seed": "int"},
            outputs={"cases_passed": "int", "counterexample": "str|null"},
            jev_gate_question={
                "id": "invariant_holds",
                "type": "noul",
                "instructions": (
                    "Do the property test outputs confirm zero panics, overflows, or "
                    "contract regressions on edge-case inputs?"
                ),
            },
            tags=["fuzzer", "invariants", "s0_plus_s1", "rust"],
        ),
        harvest_battle_forged_portal(
            portal_id="maintainer-style-diff-checker",
            name="Maintainer-Style Diff Checker",
            description=(
                "Checks patch minimality, formatting, and upstream convention fidelity "
                "before handing copy-ready commands to the human operator."
            ),
            stack="typescript",
            deterministic_command=[
                "git",
                "diff",
                "--stat",
                "--check",
            ],
            inputs={"base_ref": "str", "head_ref": "str"},
            outputs={"changed_files": "int", "whitespace_clean": "bool"},
            jev_gate_question={
                "id": "diff_is_minimal",
                "type": "noul",
                "instructions": (
                    "Is the candidate diff tightly scoped to the bounty issue with no "
                    "unrelated refactors or style drift?"
                ),
            },
            tags=["diff", "review", "s0_plus_s1", "tier-b"],
        ),
    ]


def _run_readonly_gh(
    argv: Sequence[str],
    *,
    sanitized_env: Mapping[str, str],
    timeout_s: float = 20.0,
) -> tuple[bool, str, str]:
    """Run a strictly read-only ``gh`` command guarded by Tier-B checks."""
    assert_read_only_gh_command(argv)
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            env=dict(sanitized_env),
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, proc.stdout, proc.stderr.strip()


def _infer_stack_from_query_or_labels(query: str, labels: Sequence[str], body: str) -> str:
    blob = f"{query} {' '.join(labels)} {body[:400]}".lower()
    for lang in ("python", "rust", "typescript", "go"):
        if f"language:{lang}" in blob or re.search(rf"\b{lang}\b", blob):
            return lang
    return "multi"


def _fetch_competing_pr_count(
    repo: str,
    issue_number: int,
    *,
    sanitized_env: Mapping[str, str],
    gh_runner: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[int | None, str | None]:
    """Read-only GET check for open PRs referencing ``issue_number`` (fail-closed)."""
    if not _SAFE_REPO_RE.match(repo):
        return None, f"competing PR check skipped for invalid repo ({repo})"
    encoded_q = quote(f"repo:{repo} is:pr is:open {issue_number}", safe="")
    argv = ["gh", "api", f"search/issues?q={encoded_q}&per_page=1"]
    runner = gh_runner or _run_readonly_gh
    ok, stdout, stderr = runner(argv, sanitized_env=sanitized_env, timeout_s=12.0)
    if not ok:
        detail = _redact_diagnostic_text(stderr or "non-zero exit")[:160]
        return None, f"competing PR lookup failed ({repo}#{issue_number}): {detail}"
    if not stdout.strip():
        return None, f"competing PR lookup returned empty body ({repo}#{issue_number})"
    try:
        payload = json.loads(stdout)
        if isinstance(payload, Mapping) and "total_count" in payload:
            return max(0, int(payload["total_count"])), None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None, f"competing PR lookup returned invalid JSON ({repo}#{issue_number})"
    return None, f"competing PR lookup missing total_count ({repo}#{issue_number})"


def _candidate_visibility_is_public(candidate: Mapping[str, Any]) -> bool:
    """Strictly verify a candidate is explicitly marked public before hosted scoring."""
    if candidate.get("is_public") is False or candidate.get("private") is True:
        return False
    vis = str(candidate.get("repository_visibility") or candidate.get("visibility") or "").strip().lower()
    if vis and vis != "public":
        return False
    repo_obj = candidate.get("repository")
    if isinstance(repo_obj, Mapping):
        if repo_obj.get("private") is True or repo_obj.get("isPrivate") is True:
            return False
        repo_vis = str(repo_obj.get("visibility") or "").strip().lower()
        if repo_vis and repo_vis != "public":
            return False
        if repo_obj.get("private") is False or repo_obj.get("isPrivate") is False or repo_vis == "public":
            return True
    if candidate.get("is_public") is True or vis == "public":
        return True
    return False


def _verify_repo_is_public(
    repo: str,
    raw_item: Mapping[str, Any],
    *,
    sanitized_env: Mapping[str, str],
    repo_visibility_cache: dict[str, bool],
    gh_runner: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[bool, str | None]:
    """Verify repository visibility is public (fail-closed) before hosted scoring."""
    repo_obj = raw_item.get("repository")
    if isinstance(repo_obj, Mapping):
        if repo_obj.get("private") is True or repo_obj.get("isPrivate") is True:
            return False, None
        vis = str(repo_obj.get("visibility") or "").strip().lower()
        if vis and vis != "public":
            return False, None
        if repo_obj.get("private") is False or repo_obj.get("isPrivate") is False or vis == "public":
            if repo:
                repo_visibility_cache[repo] = True
            return True, None

    if raw_item.get("private") is True or raw_item.get("is_public") is False:
        return False, None
    raw_vis = str(raw_item.get("visibility") or "").strip().lower()
    if raw_vis and raw_vis != "public":
        return False, None
    if raw_item.get("is_public") is True or raw_vis == "public":
        if repo:
            repo_visibility_cache[repo] = True
        return True, None

    if not _SAFE_REPO_RE.match(repo):
        return False, f"visibility check skipped for invalid repo ({repo})"
    if repo in repo_visibility_cache:
        return repo_visibility_cache[repo], None

    runner = gh_runner or _run_readonly_gh
    ok, stdout, stderr = runner(
        ["gh", "api", f"repos/{repo}"],
        sanitized_env=sanitized_env,
        timeout_s=12.0,
    )
    if not ok or not stdout.strip():
        repo_visibility_cache[repo] = False
        detail = _redact_diagnostic_text(stderr or "non-zero exit")[:160]
        return False, f"visibility lookup failed ({repo}): {detail}"
    try:
        meta = json.loads(stdout)
    except json.JSONDecodeError:
        repo_visibility_cache[repo] = False
        return False, f"visibility lookup returned invalid JSON ({repo})"
    if not isinstance(meta, Mapping):
        repo_visibility_cache[repo] = False
        return False, f"visibility lookup returned unexpected payload ({repo})"
    is_priv = meta.get("private")
    vis_val = str(meta.get("visibility") or "").strip().lower()
    is_pub = (is_priv is False) and (not vis_val or vis_val == "public")
    repo_visibility_cache[repo] = is_pub
    return is_pub, None


def _extract_jev_solvability_score(
    answer: Any,
    *,
    question_id: str = "solvable_cleanly",
) -> float | None:
    """Extract a calibrated probability in [0, 1] from Jev ``ask_pack`` answers."""
    if not isinstance(answer, Mapping):
        return None

    answers_node = answer.get("answers")
    containers: list[Mapping[str, Any]] = []
    if isinstance(answers_node, Mapping):
        containers.append(answers_node)
    containers.append(answer)

    raw_prob: Any = None
    for container in containers:
        if question_id in container:
            raw_prob = container[question_id]
            break
    if raw_prob is None:
        for fallback_key in ("p_yes", "noul", "probability", "value"):
            if fallback_key in answer:
                raw_prob = answer[fallback_key]
                break

    if isinstance(raw_prob, Mapping):
        for key in ("noul", "p_yes", "probability", "value", "yes"):
            if key in raw_prob:
                raw_prob = raw_prob[key]
                break

    if isinstance(raw_prob, (int, float)) and not isinstance(raw_prob, bool):
        fval = float(raw_prob)
        if math.isfinite(fval):
            return round(max(0.0, min(1.0, fval)), 4)
    return None


def _extract_squad_solvability_overrides(final_out: Any) -> tuple[dict[str, float], Any]:
    """Parse ``solvability_by_issue`` and ``notes`` from SquadProcess ``final_output``."""
    payload: Mapping[str, Any] | None = None
    if isinstance(final_out, Mapping):
        payload = final_out
    elif isinstance(final_out, str) and final_out.strip():
        try:
            parsed = json.loads(final_out)
            if isinstance(parsed, Mapping):
                payload = parsed
        except json.JSONDecodeError:
            payload = None

    if payload is None:
        return {}, None

    notes = payload.get("notes")
    raw_overrides = payload.get("solvability_by_issue")
    if raw_overrides is None and isinstance(payload.get("output"), Mapping):
        raw_overrides = payload["output"].get("solvability_by_issue")
        if notes is None:
            notes = payload["output"].get("notes")

    overrides: dict[str, float] = {}
    if isinstance(raw_overrides, Mapping):
        for k, raw_val in raw_overrides.items():
            val = raw_val
            if isinstance(val, Mapping):
                for sub_key in ("solvability", "score", "probability", "value"):
                    if sub_key in val:
                        val = val[sub_key]
                        break
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if math.isfinite(fval):
                    overrides[str(k)] = round(max(0.0, min(1.0, fval)), 4)
    return overrides, notes


def _score_with_jev_and_openrouter(
    candidates: list[dict[str, Any]],
    repo_mods: Mapping[str, Any],
) -> dict[str, Any]:
    """Optionally enrich public candidate solvability via Jev 1.16.0 and DeepSeek V4.1-1214."""
    substrates: dict[str, Any] = {
        "deterministic_s0": {"status": "executed", "method": "regex_ev_heuristic"},
        "hosted_jev": {"status": "unavailable", "model": "jev-1.16.0"},
        "openrouter_squad": {
            "status": "unavailable",
            "model": repo_mods.get(
                "OPENROUTER_DEEPSEEK_V41_1214_MODEL",
                "deepseek/deepseek-v4.1-flash-1214",
            ),
        },
    }

    # Public-only boundary: never transmit private or unverified-visibility repos to hosted scorers.
    public_candidates = [c for c in candidates if _candidate_visibility_is_public(c)]
    skipped_non_public = len(candidates) - len(public_candidates)
    if skipped_non_public > 0:
        substrates["public_visibility_guard"] = {
            "status": "enforced",
            "skipped_non_public": skipped_non_public,
        }

    jev_ask_pack = repo_mods.get("jev_ask_pack")
    jev_is_configured = repo_mods.get("jev_is_configured")
    jev_model = str(repo_mods.get("jev_default_model", "jev-1.16.0"))
    substrates["hosted_jev"]["model"] = jev_model

    if callable(jev_ask_pack) and callable(jev_is_configured):
        try:
            configured = bool(jev_is_configured())
        except Exception:
            configured = False
        if not configured:
            substrates["hosted_jev"]["status"] = "skipped_unconfigured"
        elif not public_candidates:
            substrates["hosted_jev"]["status"] = "skipped_no_public_candidates"
            substrates["hosted_jev"]["scored_candidates"] = 0
        else:
            scored_count = 0
            for cand in public_candidates:
                state = {
                    "repo": cand.get("repo", ""),
                    "title": cand.get("title", ""),
                    "platform": cand.get("platform", "unknown"),
                    "bounty_usd": cand.get("bounty_usd", 0.0),
                    "open_competing_prs": cand.get("open_competing_prs"),
                    "stack": cand.get("stack", "multi"),
                }
                questions = [
                    {
                        "id": "solvable_cleanly",
                        "type": "noul",
                        "instructions": (
                            "Is this open-source bounty issue likely cleanly solvable "
                            "by a focused, tested pull request with low scope ambiguity?"
                        ),
                    }
                ]
                try:
                    decision = jev_ask_pack(
                        state,
                        questions,
                        model=jev_model,
                        caller_scope="metabolic_hunt.live_triage",
                        emit_receipt=True,
                        enforce_budget=True,
                        timeout_s=8.0,
                    )
                    if getattr(decision, "status", None) == "ok":
                        prob = _extract_jev_solvability_score(
                            getattr(decision, "answer", None),
                            question_id="solvable_cleanly",
                        )
                        if prob is not None:
                            cand["jev_solvability_score"] = prob
                            cand["solvability"] = prob
                            scored_count += 1
                except Exception:
                    continue
            substrates["hosted_jev"]["status"] = (
                "executed" if scored_count > 0 else "fallback_offline"
            )
            substrates["hosted_jev"]["scored_candidates"] = scored_count

    has_openrouter_key = bool((os.environ.get("OPENROUTER_API_KEY") or "").strip())
    runner_cls = repo_mods.get("AutonomicProcessRunner")
    topology_cls = repo_mods.get("SquadTopology")
    slot_cls = repo_mods.get("SquadMemberSlot")
    cartridge_cls = repo_mods.get("IndividualCartridge")
    if all((runner_cls, topology_cls, slot_cls, cartridge_cls)):
        if not has_openrouter_key:
            substrates["openrouter_squad"]["status"] = "skipped_unconfigured"
        elif not public_candidates:
            substrates["openrouter_squad"]["status"] = "skipped_no_public_candidates"
            substrates["openrouter_squad"]["calibrated_candidates"] = 0
        else:
            try:
                model_id = str(substrates["openrouter_squad"]["model"])
                cartridge = cartridge_cls(
                    cartridge_id="bounty-triage-estimator",
                    specialty="OSS bounty scope and solvability estimation",
                    system_prompt=(
                        "Estimate calibrated solvability probabilities (0.0 to 1.0) and concise "
                        "risk factors for public open-source bounty issues. Return strict JSON "
                        "with keys 'solvability_by_issue' (object mapping each 'owner/repo#number' "
                        "issue_key to a float in [0.0, 1.0]) and 'notes' (concise string)."
                    ),
                )
                topology = topology_cls(
                    topology_id="metabolic-hunt-triage",
                    name="Metabolic Bounty Hunt Triage",
                    slots=(
                        slot_cls(
                            slot_id="triage-0",
                            role="solvability_estimator",
                            cartridge=cartridge,
                            stage=0,
                        ),
                    ),
                )
                runner = runner_cls(model=model_id, telemetry_path=None)
                res = runner.run(
                    topology,
                    {
                        "candidate_count": len(public_candidates),
                        "candidates": [
                            {
                                "issue_key": f"{c.get('repo')}#{c.get('issue_number')}",
                                "repo": c.get("repo"),
                                "issue_number": c.get("issue_number"),
                                "title": c.get("title"),
                                "bounty_usd": c.get("bounty_usd"),
                            }
                            for c in public_candidates
                        ],
                    },
                )
                if getattr(res, "ok", False):
                    substrates["openrouter_squad"]["status"] = "executed"
                    overrides, notes = _extract_squad_solvability_overrides(
                        getattr(res, "final_output", None)
                    )
                    if notes is not None:
                        substrates["openrouter_squad"]["notes"] = notes
                    applied = 0
                    for cand in public_candidates:
                        key = f"{cand.get('repo')}#{cand.get('issue_number')}"
                        if key in overrides:
                            clamped = overrides[key]
                            base_solv = float(cand.get("solvability", 0.55) or 0.55)
                            cand["squad_solvability_score"] = clamped
                            cand["solvability"] = round(0.5 * base_solv + 0.5 * clamped, 4)
                            applied += 1
                    substrates["openrouter_squad"]["calibrated_candidates"] = applied
                else:
                    substrates["openrouter_squad"]["status"] = "fallback_offline"
            except Exception as exc:
                substrates["openrouter_squad"]["status"] = (
                    f"fallback_offline:{type(exc).__name__}"
                )
    return substrates


def _ensure_public_query(query: str) -> str:
    """Guarantee a GitHub search query explicitly restricts to public repositories."""
    stripped = str(query or "").strip()
    if _PUBLIC_QUALIFIER_RE.search(stripped):
        return stripped
    return f"{stripped} is:public".strip()


def _parse_search_issue_pages(stdout: str) -> list[Mapping[str, Any]]:
    """Parse ``gh api --paginate --slurp search/issues`` or plain JSON list output."""
    parsed = json.loads(stdout)
    if isinstance(parsed, Mapping):
        raw_items = parsed.get("items")
        if isinstance(raw_items, list):
            return [it for it in raw_items if isinstance(it, Mapping)]
        return []
    if isinstance(parsed, list):
        items: list[Mapping[str, Any]] = []
        for entry in parsed:
            if isinstance(entry, Mapping) and isinstance(entry.get("items"), list):
                items.extend(it for it in entry["items"] if isinstance(it, Mapping))
            elif isinstance(entry, Mapping):
                items.append(entry)
        return items
    return []


def _discover_live_candidates(
    queries: Sequence[str],
    *,
    sanitized_env: Mapping[str, str],
    repo_mods: Mapping[str, Any],
    gh_runner: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Discover real public OSS bounty issues via paginated read-only ``gh api`` calls."""
    seen_urls: set[str] = set()
    discovered: list[dict[str, Any]] = []
    errors: list[str] = []
    repo_visibility_cache: dict[str, bool] = {}
    runner = gh_runner or _run_readonly_gh

    def _run_query(q: str) -> tuple[str, bool, str, str]:
        public_q = _ensure_public_query(q)
        encoded_q = quote(public_q, safe="")
        argv = [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"search/issues?q={encoded_q}&per_page=100",
        ]
        ok, out, err = runner(argv, sanitized_env=sanitized_env, timeout_s=20.0)
        return public_q, ok, out, err

    query_workers = _resolve_concurrency(len(queries), repo_mods)
    if query_workers <= 1 or len(queries) <= 1:
        query_results = [_run_query(q) for q in queries]
    else:
        with ThreadPoolExecutor(max_workers=query_workers) as pool:
            query_results = list(pool.map(_run_query, queries))

    failed_queries = 0
    rejected_non_public = 0
    for q, ok, stdout, stderr in query_results:
        if not ok:
            failed_queries += 1
            detail = _redact_diagnostic_text(stderr or "non-zero exit")[:160]
            errors.append(f"query failed ({q}): {detail}")
            continue
        try:
            items = _parse_search_issue_pages(stdout)
        except json.JSONDecodeError:
            failed_queries += 1
            errors.append(f"query returned non-JSON ({q})")
            continue
        for raw in items:
            url = str(raw.get("html_url") or raw.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = str(raw.get("title", "") or "").strip()
            body = str(raw.get("body", "") or "")
            raw_labels = raw.get("labels") or ()
            labels = [
                str(lbl.get("name", "")) if isinstance(lbl, Mapping) else str(lbl)
                for lbl in raw_labels
            ]
            bounty = parse_bounty_usd(body, title=title, labels=labels)
            if bounty is None:
                continue

            repo_obj = raw.get("repository")
            repo = ""
            if isinstance(repo_obj, Mapping):
                repo = str(
                    repo_obj.get("nameWithOwner") or repo_obj.get("full_name") or ""
                ).strip()
            if not repo:
                api_repo_url = str(raw.get("repository_url") or "").strip()
                api_match = _REPO_FROM_API_URL_RE.search(api_repo_url)
                if api_match:
                    repo = api_match.group(1)
            if not repo:
                repo, _ = _extract_repo_and_number({"issue_url": url})

            is_pub, vis_err = _verify_repo_is_public(
                repo,
                raw,
                sanitized_env=sanitized_env,
                repo_visibility_cache=repo_visibility_cache,
                gh_runner=runner,
            )
            if vis_err:
                errors.append(vis_err)
            if not is_pub:
                rejected_non_public += 1
                continue

            issue_num = int(raw.get("number", 0) or 0)
            combined_text = f"{title}\n{body}"
            discovered.append(
                {
                    "repo": repo,
                    "issue_number": issue_num,
                    "issue_url": url,
                    "title": title,
                    "platform": detect_bounty_platform(combined_text, labels),
                    "stack": _infer_stack_from_query_or_labels(q, labels, body),
                    "bounty_usd": bounty,
                    "solvability": 0.55,
                    "token_cost_usd": 0.05,
                    "open_competing_prs": None,
                    "is_public": True,
                    "repository_visibility": "public",
                    "labels": labels,
                }
            )

    pr_workers = 1
    if discovered:
        pr_workers = _resolve_concurrency(len(discovered), repo_mods)

        def _enrich_pr_count(cand: dict[str, Any]) -> str | None:
            count, pr_err = _fetch_competing_pr_count(
                str(cand["repo"]),
                int(cand["issue_number"]),
                sanitized_env=sanitized_env,
                gh_runner=runner,
            )
            cand["open_competing_prs"] = count
            return pr_err

        if pr_workers <= 1 or len(discovered) <= 1:
            pr_errors = [_enrich_pr_count(cand) for cand in discovered]
        else:
            with ThreadPoolExecutor(max_workers=pr_workers) as pool:
                pr_errors = list(pool.map(_enrich_pr_count, discovered))
        errors.extend(err for err in pr_errors if err)

    meta = {
        "queries_total": len(queries),
        "queries_failed": failed_queries,
        "rejected_non_public": rejected_non_public,
        "concurrency_used": max(query_workers, pr_workers),
    }
    return discovered, errors, meta


def _resolve_sandbox_dir(sandbox_dir: Path | None) -> Path:
    if sandbox_dir is not None:
        return Path(sandbox_dir)
    env_dir = (os.environ.get("METABOLIC_HUNT_SANDBOX_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(tempfile.gettempdir()) / "fractalpus-metabolic-hunt"


def run_hunt(
    *,
    mode: str,
    sandbox_dir: Path | None = None,
    out_queue: Path,
    out_json: Path,
    out_portals_dir: Path,
    queries: Sequence[str] | None = None,
    top: int | None = None,
    max_competing_prs: int | None = None,
    gh_runner: Callable[..., tuple[bool, str, str]] | None = None,
) -> dict[str, Any]:
    """Execute a dry-run or live read-only metabolic bounty hunt."""
    norm_mode = str(mode).strip().lower()
    if norm_mode not in {"dry-run", "live"}:
        raise ValueError(f"mode must be 'dry-run' or 'live', got {mode!r}")

    effective_queries = tuple(queries) if queries else DEFAULT_QUERIES
    effective_sandbox = _resolve_sandbox_dir(sandbox_dir)
    out_queue_path = Path(out_queue)
    out_json_path = Path(out_json)
    portals_dir = Path(out_portals_dir)

    repo_mods = _import_repo_modules()
    sanitized_env = build_sanitized_subprocess_env(os.environ)
    secret_stripped_count = sum(1 for k in os.environ if _is_secret_env_key(str(k)))
    non_allowlisted_dropped_count = max(
        0, len(os.environ) - len(sanitized_env) - secret_stripped_count
    )

    discovery_errors: list[str] = []
    discovery_status = "dry_run"
    if norm_mode == "dry-run":
        raw_candidates = _default_dry_run_candidates()
        concurrency_used = _resolve_concurrency(
            max(1, len(raw_candidates) if raw_candidates else len(effective_queries)),
            repo_mods,
        )
        scoring_substrates: dict[str, Any] = {
            "deterministic_s0": {"status": "executed", "method": "offline_dry_run"},
            "hosted_jev": {"status": "skipped_dry_run", "model": "jev-1.16.0"},
            "openrouter_squad": {
                "status": "skipped_dry_run",
                "model": repo_mods.get(
                    "OPENROUTER_DEEPSEEK_V41_1214_MODEL",
                    "deepseek/deepseek-v4.1-flash-1214",
                ),
            },
        }
    else:
        raw_candidates, discovery_errors, discovery_meta = _discover_live_candidates(
            effective_queries,
            sanitized_env=sanitized_env,
            repo_mods=repo_mods,
            gh_runner=gh_runner,
        )
        concurrency_used = int(discovery_meta.get("concurrency_used", 1) or 1)
        queries_total = int(discovery_meta.get("queries_total", len(effective_queries)))
        queries_failed = int(discovery_meta.get("queries_failed", 0))
        if queries_total > 0 and queries_failed >= queries_total and not raw_candidates:
            discovery_status = "failed"
        elif queries_failed > 0 or discovery_errors:
            discovery_status = "partial_failure"
        else:
            discovery_status = "ok"
        scoring_substrates = _score_with_jev_and_openrouter(raw_candidates, repo_mods)

    ranked = rank_and_filter_candidates(
        raw_candidates,
        max_competing_prs=max_competing_prs,
        top=top,
    )
    for cand in ranked:
        cand["copy_ready_commands"] = build_copy_ready_commands(cand)

    portals = _default_battle_forged_portals()
    portals_dir.mkdir(parents=True, exist_ok=True)
    portal_files: list[str] = []
    for portal in portals:
        portal_filename = f"{portal['plan_id']}.portal.json"
        portal_path = portals_dir / portal_filename
        portal_path.write_text(
            json.dumps(portal, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        portal_files.append(f"{portals_dir.name}/{portal_filename}")

    sanitized_errors = [_redact_diagnostic_text(err) for err in discovery_errors]
    sandbox_label = _normalize_public_path_label(
        effective_sandbox,
        fallback="<isolated-sandbox>",
    )

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "portal_schema_version": PORTAL_SCHEMA_VERSION,
        "mode": norm_mode,
        "discovery_status": discovery_status,
        "generated_at_utc": datetime.now(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "tier_b_rail_enforced": True,
        "queries": list(effective_queries),
        "sandbox_dir": sandbox_label,
        "concurrency_used": concurrency_used,
        "sanitized_env_stripped_count": secret_stripped_count,
        "non_allowlisted_env_dropped_count": non_allowlisted_dropped_count,
        "scoring_substrates": scoring_substrates,
        "discovery_errors": sanitized_errors,
        "candidates": ranked,
        "portals": portals,
        "portal_files": portal_files,
    }
    _scan_payload_for_leaks(manifest, field_path="manifest")

    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    out_json_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    queue_html = render_submission_queue_html(manifest)
    out_queue_path.parent.mkdir(parents=True, exist_ok=True)
    out_queue_path.write_text(queue_html, encoding="utf-8")
    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tier-B safe live metabolic OSS bounty hunter.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Run deterministic offline simulation (zero network/subprocess calls).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Run live read-only GitHub bounty discovery.",
    )
    parser.add_argument(
        "--sandbox-dir",
        type=Path,
        default=None,
        help="Isolated sandbox directory (defaults to METABOLIC_HUNT_SANDBOX_DIR or OS temp).",
    )
    parser.add_argument(
        "--out-queue",
        type=Path,
        default=Path("submission_queue.html"),
        help="Output path for the Dad-Proof R7 submission queue HTML report.",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("metabolic_hunt_manifest.json"),
        help="Output path for the JSON manifest.",
    )
    parser.add_argument(
        "--out-portals-dir",
        type=Path,
        default=Path("battle_forged_portals"),
        help="Directory where harvested smartscript.v2 Portal JSON files are written.",
    )
    parser.add_argument(
        "--queries",
        nargs="+",
        default=None,
        help="Override default read-only GitHub bounty search queries.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help="Optional limit on number of ranked candidates emitted.",
    )
    parser.add_argument(
        "--max-competing-prs",
        type=int,
        default=None,
        help="Optional maximum allowed open competing PRs per candidate.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    gh_runner: Callable[..., tuple[bool, str, str]] | None = None,
) -> int:
    """CLI entrypoint for the live metabolic bounty hunt runner."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    mode = "live" if args.live else "dry-run"
    manifest = run_hunt(
        mode=mode,
        sandbox_dir=args.sandbox_dir,
        out_queue=args.out_queue,
        out_json=args.out_json,
        out_portals_dir=args.out_portals_dir,
        queries=args.queries,
        top=args.top,
        max_competing_prs=args.max_competing_prs,
        gh_runner=gh_runner,
    )
    if mode == "live" and manifest.get("discovery_status") == "failed":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
