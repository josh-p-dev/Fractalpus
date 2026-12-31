"""Strict fail-closed redactor for Ghost Hands public GitHub issue drafts.

Pure Python 3.10+ stdlib only. All placeholder examples use generic tokens such
as ``<USER>`` and ``<LOCAL_HOST>`` so this module itself passes public hygiene
checks cleanly.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "ghost_hands.public_issue_redaction.v1"

_ORGAN_ID = "fractalpus.ghost_hands.dogfood_redactor"
_FILER_CONSUMER_ID = "fractalpus.ghost_hands.defect_board_filer"
_EMITTER_CONSUMER_ID = "fractalpus.ghost_hands.defect_emitter"


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None

PERMITTED_PUBLIC_FIELDS: frozenset[str] = frozenset(
    {
        "defect_class",
        "severity",
        "fingerprint",
        "fingerprint_16",
        "image_sha256",
        "redacted_selector",
        "synthetic_fixture_repro",
        "jev_call_id",
        "receipt_kind",
        "honest_latency_ms",
        "recommended_gh_v2_target",
        "track",
        "defect_domain",
        "normalized_target",
        "step_or_action",
        "error_code_class",
        "summary",
        "title",
        "workaround",
        "observed_evidence",
        "labels",
        "epic",
        "schema_version",
        "occurrence_count",
        "first_seen_utc",
        "last_seen_utc",
    }
)

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "screenshot",
        "screenshots",
        "video",
        "videos",
        "png_bytes",
        "jpeg_bytes",
        "image_bytes",
        "data_base64",
        "base64",
        "raw_dom",
        "dom_snapshot",
        "headers",
        "cookies",
        "cookie",
        "set_cookie",
        "set-cookie",
        "authorization",
        "api_key",
        "access_token",
        "refresh_token",
        "raw_response",
        "local_media_files",
        "screenshot_path",
        "video_path",
        "raw_window_title",
        "cdp_ws_url",
        "ws_url",
        "devtools_url",
        "user_data_dir",
        "profile_dir",
    }
)

_PRESERVED_HEX_FIELDS: frozenset[str] = frozenset(
    {"image_sha256", "fingerprint", "fingerprint_16"}
)

_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")

# Constructed dynamically so no literal PEM header appears in source code.
_PEM_BEGIN = "-----" + "BEGIN "
_PEM_END = "-----" + "END "
_PEM_BLOCK_RE = re.compile(
    re.escape(_PEM_BEGIN)
    + r"[A-Z0-9 ]{3,40}"
    + r"-----[\s\S]*?"
    + re.escape(_PEM_END)
    + r"[A-Z0-9 ]{3,40}-----"
)
_PEM_MARKER_RE = re.compile(re.escape(_PEM_BEGIN) + r"[A-Z0-9 ]{3,40}-----")

_DATA_IMAGE_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+"
)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# Path patterns constructed without literal user-specific paths.
_OPS_DIR_PATTERN = r"[Dd]:[\\/]+" + "Fractalpus" + r"-ops(?:[\\/]+[^\s\"'<>]+)?"
_DOGFOOD_DIR_PATTERN = (
    r"[Cc]:[\\/]+" + "Fractalpus" + r"-worktrees[\\/]+dogfood(?:[\\/]+[^\s\"'<>]+)?"
)
_WIN_USERS_RE = re.compile(
    r"(?i)[A-Za-z]:(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+(?!<USER>(?:[\\/\s\"'<>]|$))[^\\/\s\"'<>]+"
)
_MAC_USERS_RE = re.compile(r"/Users/(?!<USER>(?:[/\s\"'<>]|$))[^/\s\"'<>]+")
_LINUX_HOME_RE = re.compile(r"/home/(?!<USER>(?:[/\s\"'<>]|$))[^/\s\"'<>]+")
_ENV_USERPROFILE_RE = re.compile(r"(?i)%USERPROFILE%(?:[\\/]+[^\s\"'<>]+)?")
_ENV_LOCALAPPDATA_PROFILE_RE = re.compile(
    r"(?i)%LOCALAPPDATA%(?:[\\/]+fractalpus[\\/]+browser-profile[^\s\"'<>]*)"
)
_USER_DATA_DEFAULT_RE = re.compile(r"(?i)User Data(?:\\\\|\\|/)+Default")
_BROWSER_PROFILE_RE = re.compile(r"(?i)browser-profile[\w-]*")
_OPS_DIR_RE = re.compile(r"(?i)" + _OPS_DIR_PATTERN)
_DOGFOOD_DIR_RE = re.compile(r"(?i)" + _DOGFOOD_DIR_PATTERN)
_DESKTOP_HOST_RE = re.compile(r"\bDESKTOP-[A-Z0-9]{7}\b")

_RFC1918_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3})\b"
)

_WINDOW_TITLE_KV_RE = re.compile(
    r"(?i)\b(window_title|WindowTitle)\s*([:=])\s*(?!\s*<redacted_window_title>)([^\r\n]+)"
)

_CDP_WS_RE = re.compile(
    r"wss?://[^\s\"'<>]+/devtools/(?:browser|page)/[^\s\"'<>]+"
)

_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Set-Cookie|Cookie|Authorization):\s*(?!\s*<redacted_secret>)([^\r\n]+)"
)

_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)

_API_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_token_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("api_token_gh", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("api_token_github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("api_token_google", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,}\b")),
    ("api_token_aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api_token_slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
)

_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|key|api_key|apikey|secret|password|passwd|cookie|auth|authorization|sig|signature|session|session_id|jwt)=)"
    r"(?!<redacted_secret>)[^&\s\"'<>]+"
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass(frozen=True)
class RedactionResult:
    """Result of sanitizing a candidate public Ghost Hands issue payload."""

    ok: bool
    redacted_title: str
    redacted_body: str
    redacted_payload: dict[str, Any]
    redactions: tuple[str, ...]
    dropped_keys: tuple[str, ...]
    blocked_hits: tuple[str, ...]
    payload_sha256: str
    hygiene_exit_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "redacted_title": self.redacted_title,
            "redacted_body": self.redacted_body,
            "redacted_payload": dict(self.redacted_payload),
            "redactions": list(self.redactions),
            "dropped_keys": list(self.dropped_keys),
            "blocked_hits": list(self.blocked_hits),
            "payload_sha256": self.payload_sha256,
            "hygiene_exit_code": self.hygiene_exit_code,
        }


def compute_defect_fingerprint(
    track: str,
    defect_domain: str,
    defect_class: str,
    normalized_target: str,
    step_or_action: str,
    error_code_class: str,
) -> str:
    """Compute a deterministic 64-hex SHA-256 defect fingerprint."""
    raw = (
        f"{track}|{defect_domain}|{defect_class}|"
        f"{normalized_target}|{step_or_action}|{error_code_class}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_forbidden_media_string(value: str) -> bool:
    return value.lstrip().startswith("data:image/") or bool(_MD_IMAGE_RE.search(value))


def strip_forbidden_keys(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Recursively drop forbidden keys and raw image/markdown media values."""
    dropped: list[str] = []

    def _walk(obj: Any, prefix: str) -> Any:
        if isinstance(obj, Mapping):
            out: dict[str, Any] = {}
            for key, val in obj.items():
                key_str = str(key)
                path = f"{prefix}.{key_str}" if prefix else key_str
                if key_str.lower() in FORBIDDEN_KEYS:
                    dropped.append(path)
                    continue
                if isinstance(val, str) and _is_forbidden_media_string(val):
                    dropped.append(path)
                    continue
                out[key_str] = _walk(val, path)
            return out
        if isinstance(obj, list):
            cleaned_list: list[Any] = []
            for idx, item in enumerate(obj):
                item_path = f"{prefix}[{idx}]"
                if isinstance(item, str) and _is_forbidden_media_string(item):
                    dropped.append(item_path)
                    continue
                cleaned_list.append(_walk(item, item_path))
            return cleaned_list
        if isinstance(obj, tuple):
            cleaned_tuple: list[Any] = []
            for idx, item in enumerate(obj):
                item_path = f"{prefix}[{idx}]"
                if isinstance(item, str) and _is_forbidden_media_string(item):
                    dropped.append(item_path)
                    continue
                cleaned_tuple.append(_walk(item, item_path))
            return cleaned_tuple
        return obj

    result = _walk(payload, "")
    cleaned = result if isinstance(result, dict) else {}
    _emit_organ_decision_effect(
        action="strip_forbidden_keys",
        consumer_id=_EMITTER_CONSUMER_ID,
        activation_mechanism="fractalpus.ghost_hands.dogfood_redactor:strip_forbidden_keys",
        before=f"keys={len(payload)}",
        after=f"dropped={len(dropped)}",
        receipt_id=f"strip:{len(dropped)}",
        effective=bool(dropped),
        detail={"dropped_count": len(dropped)},
    )
    return cleaned, dropped


def _collect_identity_tokens(
    *,
    extra_usernames: Sequence[str] = (),
    extra_hostnames: Sequence[str] = (),
) -> tuple[list[str], list[str], list[str]]:
    """Return (paths, usernames, hostnames) from runtime env and caller extras."""
    paths: list[str] = []
    for env_key in ("USERPROFILE", "HOME"):
        val = os.environ.get(env_key, "").strip()
        if val and val != "<USER>":
            paths.append(val)

    usernames: list[str] = []
    for env_key in ("USERNAME", "USER", "LOGNAME"):
        val = os.environ.get(env_key, "").strip()
        if len(val) >= 3 and val.upper() != "USER":
            usernames.append(val)
    for item in extra_usernames:
        val = str(item).strip()
        if len(val) >= 3 and val.upper() != "USER":
            usernames.append(val)

    hostnames: list[str] = []
    for env_key in ("COMPUTERNAME", "HOSTNAME"):
        val = os.environ.get(env_key, "").strip()
        if len(val) >= 3:
            hostnames.append(val)
    for item in extra_hostnames:
        val = str(item).strip()
        if len(val) >= 3:
            hostnames.append(val)

    # Deduplicate longest-first so longer tokens replace before substrings.
    dedup_paths = sorted(set(paths), key=len, reverse=True)
    dedup_users = sorted(set(usernames), key=len, reverse=True)
    dedup_hosts = sorted(set(hostnames), key=len, reverse=True)
    return dedup_paths, dedup_users, dedup_hosts


def scrub_text(
    text: str,
    *,
    extra_window_titles: Sequence[str] = (),
    extra_usernames: Sequence[str] = (),
    extra_hostnames: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """Scrub sensitive tokens, paths, media, and identity markers from text."""
    if not text:
        return text, []

    out = text
    applied: list[str] = []

    def _sub(rule: str, pattern: re.Pattern[str], repl: str) -> None:
        nonlocal out
        new_out, count = pattern.subn(repl, out)
        if count:
            out = new_out
            applied.append(rule)

    # 1. Media / embedded images
    _sub("data_image", _DATA_IMAGE_RE, "<redacted_media>")
    _sub("markdown_image", _MD_IMAGE_RE, "<redacted_media>")

    # 2. Full PEM private key blocks before generic token rules
    _sub("pem_private_key", _PEM_BLOCK_RE, "<redacted_secret>")
    _sub("pem_marker", _PEM_MARKER_RE, "<redacted_secret>")

    # 3. Full env paths (USERPROFILE / HOME) before bare usernames
    env_paths, usernames, hostnames = _collect_identity_tokens(
        extra_usernames=extra_usernames,
        extra_hostnames=extra_hostnames,
    )
    for raw_path in env_paths:
        variants = {raw_path, raw_path.replace("\\", "/"), raw_path.replace("\\", "\\\\")}
        for variant in variants:
            pat = re.compile(re.escape(variant), re.IGNORECASE)
            _sub("env_home_path", pat, "<LOCAL_PROFILE>")

    # 4. Private dogfood / ops / profile paths
    _sub("ops_bundle_path", _OPS_DIR_RE, "<PRIVATE_DOGFOOD_BUNDLE>")
    _sub("dogfood_worktree_path", _DOGFOOD_DIR_RE, "<PRIVATE_DOGFOOD_BUNDLE>")
    _sub("env_localappdata_profile", _ENV_LOCALAPPDATA_PROFILE_RE, "<LOCAL_PROFILE>")
    _sub("env_userprofile_var", _ENV_USERPROFILE_RE, "<LOCAL_PROFILE>")
    _sub("user_data_default", _USER_DATA_DEFAULT_RE, "<LOCAL_PROFILE>")
    _sub("browser_profile_dir", _BROWSER_PROFILE_RE, "<LOCAL_PROFILE>")

    # 5. OS user home paths (preserving literal <USER>)
    _sub("win_user_path", _WIN_USERS_RE, r"C:\\Users\\<USER>")
    _sub("mac_user_path", _MAC_USERS_RE, "/Users/<USER>")
    _sub("linux_home_path", _LINUX_HOME_RE, "/home/<USER>")

    # 6. Hostname pattern DESKTOP-XXXXXXX
    _sub("desktop_hostname", _DESKTOP_HOST_RE, "<LOCAL_HOST>")

    # 7. Runtime/extra usernames and hostnames (avoiding placeholder corruption)
    for uname in usernames:
        pat = re.compile(rf"(?<![<\w]){re.escape(uname)}(?![>\w])", re.IGNORECASE)
        _sub("identity_username", pat, "<USER>")
    for host in hostnames:
        pat = re.compile(rf"(?<![<\w]){re.escape(host)}(?![>\w])", re.IGNORECASE)
        _sub("identity_hostname", pat, "<LOCAL_HOST>")

    # 8. Raw window titles
    for title in sorted({t.strip() for t in extra_window_titles if t and t.strip()}, key=len, reverse=True):
        pat = re.compile(re.escape(title), re.IGNORECASE)
        _sub("raw_window_title", pat, "<redacted_window_title>")
    _sub("window_title_kv", _WINDOW_TITLE_KV_RE, r"\1\2 <redacted_window_title>")

    # 9. CDP WebSocket URLs
    _sub("cdp_ws_url", _CDP_WS_RE, "<redacted_cdp_ws>")

    # 10. Auth / cookie headers
    _sub("auth_header", _AUTH_HEADER_RE, r"\1: <redacted_secret>")

    # 11. JWTs & API tokens
    _sub("jwt", _JWT_RE, "<redacted_secret>")
    for rule_name, pat in _API_TOKEN_PATTERNS:
        _sub(rule_name, pat, "<redacted_secret>")

    # 12. URL query secrets
    _sub("query_secret", _QUERY_SECRET_RE, r"\1<redacted_secret>")

    # 13. RFC1918 IPs
    _sub("rfc1918_ip", _RFC1918_RE, "<redacted_ip>")

    # 14. Emails
    _sub("email", _EMAIL_RE, "<redacted_email>")

    rules_applied = sorted(set(applied))
    _emit_organ_decision_effect(
        action="scrub_text",
        consumer_id=_EMITTER_CONSUMER_ID,
        activation_mechanism="fractalpus.ghost_hands.dogfood_redactor:scrub_text",
        before=f"len={len(text)}",
        after=f"len={len(out)},rules={len(rules_applied)}",
        receipt_id=f"scrub:{len(rules_applied)}",
        effective=bool(rules_applied),
        detail={"rules_count": len(rules_applied)},
    )
    return out, rules_applied


def scan_for_leaks(
    text: str,
    *,
    extra_window_titles: Sequence[str] = (),
    extra_usernames: Sequence[str] = (),
    extra_hostnames: Sequence[str] = (),
) -> list[str]:
    """Fail-closed post-redaction scan returning sorted unique rule names."""
    if not text:
        return []

    hits: set[str] = set()

    if _DATA_IMAGE_RE.search(text):
        hits.add("data_image")
    if _MD_IMAGE_RE.search(text):
        hits.add("markdown_image")
    if _PEM_BLOCK_RE.search(text) or _PEM_MARKER_RE.search(text):
        hits.add("pem_private_key")
    if _OPS_DIR_RE.search(text):
        hits.add("ops_bundle_path")
    if _DOGFOOD_DIR_RE.search(text):
        hits.add("dogfood_worktree_path")
    if _ENV_USERPROFILE_RE.search(text):
        hits.add("env_userprofile_var")
    if _ENV_LOCALAPPDATA_PROFILE_RE.search(text):
        hits.add("env_localappdata_profile")
    if _USER_DATA_DEFAULT_RE.search(text):
        hits.add("user_data_default")
    if _WIN_USERS_RE.search(text):
        hits.add("win_user_path")
    if _MAC_USERS_RE.search(text):
        hits.add("mac_user_path")
    if _LINUX_HOME_RE.search(text):
        hits.add("linux_home_path")
    if _DESKTOP_HOST_RE.search(text):
        hits.add("desktop_hostname")
    if _CDP_WS_RE.search(text):
        hits.add("cdp_ws_url")
    if _AUTH_HEADER_RE.search(text):
        hits.add("auth_header")
    if _JWT_RE.search(text):
        hits.add("jwt")
    for rule_name, pat in _API_TOKEN_PATTERNS:
        if pat.search(text):
            hits.add(rule_name)
    if _QUERY_SECRET_RE.search(text):
        hits.add("query_secret")
    if _RFC1918_RE.search(text):
        hits.add("rfc1918_ip")
    if _EMAIL_RE.search(text):
        hits.add("email")
    if _WINDOW_TITLE_KV_RE.search(text):
        hits.add("window_title_kv")

    for title in extra_window_titles:
        clean = title.strip()
        if clean and re.search(re.escape(clean), text, re.IGNORECASE):
            hits.add("raw_window_title")

    env_paths, usernames, hostnames = _collect_identity_tokens(
        extra_usernames=extra_usernames,
        extra_hostnames=extra_hostnames,
    )
    for raw_path in env_paths:
        if re.search(re.escape(raw_path), text, re.IGNORECASE) or re.search(
            re.escape(raw_path.replace("\\", "/")), text, re.IGNORECASE
        ):
            hits.add("env_home_path")
    for uname in usernames:
        if re.search(rf"(?<![<\w]){re.escape(uname)}(?![>\w])", text, re.IGNORECASE):
            hits.add("identity_username")
    for host in hostnames:
        if re.search(rf"(?<![<\w]){re.escape(host)}(?![>\w])", text, re.IGNORECASE):
            hits.add("identity_hostname")

    sorted_hits = sorted(hits)
    _emit_organ_decision_effect(
        action="scan_for_leaks",
        consumer_id=_FILER_CONSUMER_ID,
        activation_mechanism="fractalpus.ghost_hands.dogfood_redactor:scan_for_leaks",
        before=f"len={len(text)}",
        after=f"hits={len(sorted_hits)}",
        receipt_id=f"leak_scan:{len(sorted_hits)}",
        effective=bool(sorted_hits),
        detail={"hits_count": len(sorted_hits)},
    )
    return sorted_hits


def run_public_hygiene_scan(
    repo_root: Path | None = None,
    *,
    extra_args: Sequence[str] = (),
) -> tuple[bool, int, str]:
    """Run ``scripts/check_public_hygiene.py`` read-only via subprocess."""
    root = repo_root or Path(__file__).resolve().parents[2]
    script = root / "scripts" / "check_public_hygiene.py"
    if not script.is_file():
        return False, 127, f"Missing hygiene script: {script}"
    cmd = [sys.executable, "-B", str(script), *extra_args]
    proc = subprocess.run(
        cmd,
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, proc.returncode, output


def _scrub_value(
    value: Any,
    *,
    field_name: str | None,
    extra_window_titles: Sequence[str],
    extra_usernames: Sequence[str],
    extra_hostnames: Sequence[str],
    redactions: set[str],
) -> Any:
    if isinstance(value, str):
        if field_name in _PRESERVED_HEX_FIELDS and _HEX_RE.fullmatch(value.strip()):
            return value.strip().lower()
        cleaned, rules = scrub_text(
            value,
            extra_window_titles=extra_window_titles,
            extra_usernames=extra_usernames,
            extra_hostnames=extra_hostnames,
        )
        redactions.update(rules)
        return cleaned
    if isinstance(value, Mapping):
        return {
            str(k): _scrub_value(
                v,
                field_name=str(k),
                extra_window_titles=extra_window_titles,
                extra_usernames=extra_usernames,
                extra_hostnames=extra_hostnames,
                redactions=redactions,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _scrub_value(
                item,
                field_name=field_name,
                extra_window_titles=extra_window_titles,
                extra_usernames=extra_usernames,
                extra_hostnames=extra_hostnames,
                redactions=redactions,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            _scrub_value(
                item,
                field_name=field_name,
                extra_window_titles=extra_window_titles,
                extra_usernames=extra_usernames,
                extra_hostnames=extra_hostnames,
                redactions=redactions,
            )
            for item in value
        ]
    return value


def sanitize_public_issue_payload(
    payload: Mapping[str, Any],
    *,
    run_hygiene_check: bool = False,
    repo_root: Path | None = None,
    extra_window_titles: Sequence[str] = (),
    extra_usernames: Sequence[str] = (),
    extra_hostnames: Sequence[str] = (),
    strict_fail_closed: bool = True,
) -> RedactionResult:
    """Run the full fail-closed redaction pipeline on a candidate issue payload."""
    # 1. Drop forbidden keys and raw media strings.
    stripped, dropped_keys = strip_forbidden_keys(payload)

    # 2. Keep ONLY permitted public fields.
    permitted: dict[str, Any] = {}
    for key, val in stripped.items():
        if key in PERMITTED_PUBLIC_FIELDS:
            permitted[key] = val
        else:
            dropped_keys.append(key)

    # 3. Recursively scrub string values.
    redactions: set[str] = set()
    scrubbed_payload: dict[str, Any] = {}
    for key, val in permitted.items():
        scrubbed_payload[key] = _scrub_value(
            val,
            field_name=key,
            extra_window_titles=extra_window_titles,
            extra_usernames=extra_usernames,
            extra_hostnames=extra_hostnames,
            redactions=redactions,
        )

    scrubbed_payload.setdefault("schema_version", SCHEMA_VERSION)

    # 4. Render markdown lazily to avoid circular imports.
    from fractalpus.ghost_hands.dogfood_reporter import render_public_issue_markdown

    redacted_title, redacted_body = render_public_issue_markdown(scrubbed_payload)

    # 5. Post-redaction fail-closed leak scan on both title and body.
    title_hits = scan_for_leaks(
        redacted_title,
        extra_window_titles=extra_window_titles,
        extra_usernames=extra_usernames,
        extra_hostnames=extra_hostnames,
    )
    body_hits = scan_for_leaks(
        redacted_body,
        extra_window_titles=extra_window_titles,
        extra_usernames=extra_usernames,
        extra_hostnames=extra_hostnames,
    )
    blocked_hits = sorted(set(title_hits) | set(body_hits))

    ok = True
    if strict_fail_closed and blocked_hits:
        ok = False

    # 6. Optional public hygiene gate.
    hygiene_exit_code: int | None = None
    if run_hygiene_check:
        passed, code, _output = run_public_hygiene_scan(repo_root=repo_root)
        hygiene_exit_code = code
        if not passed:
            ok = False
            if "public_hygiene_gate_failed" not in blocked_hits:
                blocked_hits.append("public_hygiene_gate_failed")
                blocked_hits.sort()

    # 7. Deterministic SHA-256 over rendered title and body.
    combined = redacted_title + "\n---\n" + redacted_body
    payload_sha256 = hashlib.sha256(combined.encode("utf-8")).hexdigest()

    _emit_organ_decision_effect(
        action="sanitize_public_issue_payload",
        consumer_id=_FILER_CONSUMER_ID,
        activation_mechanism="fractalpus.ghost_hands.dogfood_redactor:sanitize_public_issue_payload",
        before=f"fields={len(payload)}",
        after=f"ok={ok},redactions={len(redactions)},dropped={len(dropped_keys)},blocked={len(blocked_hits)}",
        receipt_id=payload_sha256[:16],
        effective=True,
        detail={
            "ok": ok,
            "redactions_count": len(redactions),
            "dropped_count": len(dropped_keys),
            "blocked_count": len(blocked_hits),
        },
    )

    return RedactionResult(
        ok=ok,
        redacted_title=redacted_title,
        redacted_body=redacted_body,
        redacted_payload=scrubbed_payload,
        redactions=tuple(sorted(redactions)),
        dropped_keys=tuple(dropped_keys),
        blocked_hits=tuple(blocked_hits),
        payload_sha256=payload_sha256,
        hygiene_exit_code=hygiene_exit_code,
    )
