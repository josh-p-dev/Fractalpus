"""Deterministic Cerebellum Playbook Compiler & Zero-Cost Replayer.

Compiles repeated successful UI action traces into deterministic, tamper-evident
``CerebellumPlaybookV1`` artifacts with ``$0.0`` replay cost. Replays safely with:

- Static AST-visible lazy delegation to ``fractalpus.ghost_hands.platform_matrix_ssrf_guard``
  (with a fail-closed pure-stdlib fallback when that module is absent).
- S0 SSRF pre-flight verification at both compile time and replay time (before step 0).
- 5-Hard-Wall Tier B per-tab pause enforcement without stalling sibling tabs.
- UI layout fingerprint drift detection and post-action state invariant checks.

Pure Python 3.10+ standard library only (zero third-party dependencies).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import re
import socket
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION = "CerebellumPlaybookV1"
SMARTSCRIPT_V2_SCHEMA_VERSION = "smartscript.v2"

_ALLOWED_DEOPT_STRATEGIES: frozenset[str] = frozenset(
    {"escalate_jev_s1", "escalate_multimodal_s2", "abort_fail_closed"}
)
_ALLOWED_ACTION_CHANNELS: frozenset[str] = frozenset(
    {"native_api", "post_message", "uia", "send_input"}
)
_ALLOWED_JEV_WIRE_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})
_ALLOWED_S2_ROLES: frozenset[str] = frozenset(
    {"compile_dag", "synthesize_jev_pack", "temporal_critic", "heal_atlas"}
)
_BANNED_DEOPT_REGEX_KEYS: frozenset[str] = frozenset(
    {"regex", "verdict_regex", "semantic_regex", "pattern", "match_regex"}
)
_SLUG_RE = re.compile(r"[^a-z0-9_]+")

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "169.254.169.254",
        "169.254.170.2",
        "fd00:ec2::254",
    }
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_HARD_WALL_WORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "payments_billing_spend",
        re.compile(
            r"\b(?:"
            r"payment|payments|pay|checkout|purchase|buy|billing|credit_card|"
            r"card_number|stripe|invoice|transfer_funds|wire|spend|subscribe|"
            r"subscription|charge"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "external_public_comms",
        re.compile(
            r"\b(?:"
            r"send_email|send_message|post_tweet|tweet|publish|post_comment|"
            r"submit_post|broadcast|slack_send|discord_send|email|sms|"
            r"external_post"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive_irreversible_mutation",
        re.compile(
            r"\b(?:"
            r"delete|drop_table|drop_database|wipe|destroy|truncate|rm_rf|"
            r"format_disk|force_push|reset_hard|revoke_all|terminate|"
            r"permanently_remove|purge"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "login_mfa_captcha_kyc",
        re.compile(
            r"\b(?:"
            r"login|sign_in|signin|password|mfa|2fa|totp|otp|captcha|"
            r"recaptcha|hcaptcha|turnstile|kyc|verify_human|passkey|auth_gate"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_keystore_access",
        re.compile(
            r"\b(?:"
            r"secret|secrets|api_key|private_key|ssh_key|id_rsa|keystore|"
            r"keychain|credentials|token|password_store|env_file|vault|"
            r"master_key"
            r")\b",
            re.IGNORECASE,
        ),
    ),
)

_HARD_WALL_SUBSTRING_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("destructive_irreversible_mutation", ("rm -rf", "rm_rf")),
    ("secret_keystore_access", (".env", "id_rsa")),
)


class PlaybookCompilationError(ValueError):
    """Raised when traces cannot be safely compiled into a playbook."""


class PlaybookIntegrityError(ValueError):
    """Raised when a playbook fails schema, cost, or provenance integrity checks."""


def _load_ssrf_guard_module() -> Any | None:
    try:
        from fractalpus.ghost_hands import platform_matrix_ssrf_guard as mod

        return mod
    except ImportError:
        return None


@dataclass(frozen=True)
class PlaybookStep:
    """Single deterministic step inside a ``CerebellumPlaybookV1``."""

    index: int
    action: str
    selector: str
    roi_anchor: tuple[float, float, float, float]
    url_template: str = ""
    value_template: str = ""
    expected_post_state: dict[str, Any] = field(default_factory=dict)
    requires_tier_b_pause: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action,
            "selector": self.selector,
            "roi_anchor": list(self.roi_anchor),
            "url_template": self.url_template,
            "value_template": self.value_template,
            "expected_post_state": _normalize_json_value(self.expected_post_state),
            "requires_tier_b_pause": bool(self.requires_tier_b_pause),
        }


@dataclass(frozen=True)
class CerebellumPlaybookV1:
    """Immutable, provenance-sealed deterministic UI playbook."""

    schema_version: str
    playbook_id: str
    source_trace_count: int
    source_trace_digests: tuple[str, ...]
    parameter_names: tuple[str, ...]
    expected_ui_fingerprint: str
    steps: tuple[PlaybookStep, ...]
    replay_cost_usd: float
    provenance_sha256: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "playbook_id": self.playbook_id,
            "source_trace_count": self.source_trace_count,
            "source_trace_digests": list(self.source_trace_digests),
            "parameter_names": list(self.parameter_names),
            "expected_ui_fingerprint": self.expected_ui_fingerprint,
            "steps": [step.to_dict() for step in self.steps],
            "replay_cost_usd": float(self.replay_cost_usd),
            "provenance_sha256": self.provenance_sha256,
            "created_at_utc": self.created_at_utc,
        }

    def to_smartscript_v2_dag(
        self,
        *,
        include_jev_s1_verify: bool = True,
        include_multimodal_s2_heal: bool = True,
        deopt_policy: Mapping[str, Any] | None = None,
        default_channel: str | None = None,
        jev_questions: Sequence[Mapping[str, Any]] | None = None,
        s2_role: str = "heal_atlas",
        preferred_provider: str | None = None,
        validate: bool = False,
    ) -> dict[str, Any]:
        """Export this playbook as a ``smartscript.v2`` Hybrid DAG dictionary.

        Emits first-class ``ghost_hands_act`` nodes with mandatory GATE-05
        ``deopt_policy`` (zero regex semantic verdicts), plus optional packed
        ``jev_s1`` verification and ``multimodal_s2`` healing nodes.
        """
        base_deopt = (
            _validate_deopt_policy(deopt_policy)
            if deopt_policy is not None
            else build_deopt_policy()
        )
        if default_channel is not None:
            norm_channel = str(default_channel).strip().lower()
            if norm_channel not in _ALLOWED_ACTION_CHANNELS:
                raise ValueError(
                    f"Unsupported default_channel {default_channel!r}; "
                    f"expected one of {sorted(_ALLOWED_ACTION_CHANNELS)}"
                )
        else:
            norm_channel = None

        norm_s2_role = str(s2_role).strip().lower()
        if norm_s2_role not in _ALLOWED_S2_ROLES:
            raise ValueError(
                f"Unsupported s2_role {s2_role!r}; "
                f"expected one of {sorted(_ALLOWED_S2_ROLES)}"
            )

        plan_id = _slug_identifier(self.playbook_id, fallback="cerebellum_playbook")
        nodes: list[dict[str, Any]] = []
        topo_order: list[str] = []
        tier_b_pause_steps: list[str] = []
        prev_node_id: str | None = None

        for step in self.steps:
            action_str = str(step.action).strip()
            if not action_str:
                raise ValueError(f"Playbook step {step.index} has empty action")
            action_slug = _slug_identifier(action_str, fallback="act")
            node_id = f"act_{step.index:03d}_{action_slug}"
            if node_id in topo_order:
                node_id = f"act_{step.index:03d}_{action_slug}_{len(topo_order)}"

            target: dict[str, Any] = {
                "selector": step.selector,
                "roi_anchor": list(step.roi_anchor),
            }
            if step.url_template:
                target["url_template"] = step.url_template

            args: dict[str, Any] = {
                "step_index": step.index,
                "requires_tier_b_pause": bool(step.requires_tier_b_pause),
            }
            if step.value_template:
                args["value_template"] = step.value_template
            if step.url_template:
                args["url_template"] = step.url_template

            spec: dict[str, Any] = {
                "action": action_str,
                "deopt_policy": dict(base_deopt),
                "target": target,
                "expected_post_state": _normalize_json_value(step.expected_post_state),
                "args": args,
            }
            if norm_channel is not None:
                spec["channel"] = norm_channel

            if step.requires_tier_b_pause:
                tier_b_pause_steps.append(node_id)

            depends_on = [prev_node_id] if prev_node_id is not None else []
            nodes.append(
                {
                    "id": node_id,
                    "kind": "ghost_hands_act",
                    "depends_on": depends_on,
                    "optional_stub": False,
                    "spec": spec,
                }
            )
            topo_order.append(node_id)
            prev_node_id = node_id

        if include_jev_s1_verify:
            questions = (
                _validate_jev_questions(jev_questions)
                if jev_questions is not None
                else [
                    {
                        "id": "post_state_matches",
                        "wire_type": "noul",
                        "prompt": (
                            f"Verify post-action UI state matches expected playbook "
                            f"fingerprint for {self.playbook_id}."
                        ),
                    },
                    {
                        "id": "ui_drift_action",
                        "wire_type": "choice",
                        "options": ["proceed", "revise", "hold", "escalate"],
                        "prompt": (
                            f"Classify any UI layout drift observed after executing "
                            f"playbook {self.playbook_id}."
                        ),
                    },
                ]
            )
            jev_node_id = f"verify_{plan_id}_s1"
            depends_on = [prev_node_id] if prev_node_id is not None else []
            nodes.append(
                {
                    "id": jev_node_id,
                    "kind": "jev_s1",
                    "depends_on": depends_on,
                    "optional_stub": False,
                    "spec": {
                        "trigger": "on_post_action",
                        "questions": questions,
                        "expected_ui_fingerprint": self.expected_ui_fingerprint,
                        "playbook_id": self.playbook_id,
                    },
                }
            )
            topo_order.append(jev_node_id)
            prev_node_id = jev_node_id

        if include_multimodal_s2_heal:
            s2_spec: dict[str, Any] = {
                "prompt_template": (
                    f"Analyze any deopt bailout or UI drift for playbook "
                    f"'{self.playbook_id}' (expected fingerprint: "
                    f"{self.expected_ui_fingerprint}) and propose a healed "
                    f"smartscript.v2 patch."
                ),
                "s2_role": norm_s2_role,
                "output_schema": "json_object",
                "playbook_id": self.playbook_id,
            }
            if preferred_provider is not None and str(preferred_provider).strip():
                s2_spec["preferred_provider"] = str(preferred_provider).strip()

            s2_node_id = f"heal_{plan_id}_s2"
            depends_on = [prev_node_id] if prev_node_id is not None else []
            nodes.append(
                {
                    "id": s2_node_id,
                    "kind": "multimodal_s2",
                    "depends_on": depends_on,
                    "optional_stub": False,
                    "spec": s2_spec,
                }
            )
            topo_order.append(s2_node_id)

        dag: dict[str, Any] = {
            "schema_version": SMARTSCRIPT_V2_SCHEMA_VERSION,
            "plan_id": plan_id,
            "nodes": nodes,
            "topo_order": topo_order,
            "metadata": {
                "source_schema_version": self.schema_version,
                "playbook_id": self.playbook_id,
                "source_trace_count": self.source_trace_count,
                "source_trace_digests": list(self.source_trace_digests),
                "parameter_names": list(self.parameter_names),
                "expected_ui_fingerprint": self.expected_ui_fingerprint,
                "replay_cost_usd": float(self.replay_cost_usd),
                "provenance_sha256": self.provenance_sha256,
                "created_at_utc": self.created_at_utc,
                "tier_b_pause_steps": tier_b_pause_steps,
                "deopt_policy": dict(base_deopt),
            },
        }

        if validate:
            from fractalpus.smartscripts.dag import lift_plan

            lift_plan(dag)

        return dag


@dataclass(frozen=True)
class ReplayOutcome:
    """Structured result of attempting a deterministic playbook replay."""

    status: str
    playbook_id: str
    tab_id: str
    replay_cost_usd: float
    fallback_to_vision: bool
    drift_detected: bool
    steps_executed: int
    reason: str
    provenance_sha256: str
    ssrf_violation: str | None = None
    wall_type: str | None = None
    step_results: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "playbook_id": self.playbook_id,
            "tab_id": self.tab_id,
            "replay_cost_usd": float(self.replay_cost_usd),
            "fallback_to_vision": bool(self.fallback_to_vision),
            "drift_detected": bool(self.drift_detected),
            "steps_executed": self.steps_executed,
            "reason": self.reason,
            "provenance_sha256": self.provenance_sha256,
            "ssrf_violation": self.ssrf_violation,
            "wall_type": self.wall_type,
            "step_results": [_normalize_json_value(r) for r in self.step_results],
        }


def _normalize_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _normalize_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(v) for v in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float not allowed in canonical JSON: {value!r}")
        return value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        _normalize_json_value(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_field(result: Any, key: str, default: Any = None) -> Any:
    if isinstance(result, Mapping):
        return result.get(key, default)
    return getattr(result, key, default)


def _normalize_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _classify_ip(
    raw_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    host: str,
    allowed_loopback_hosts: frozenset[str],
) -> tuple[bool, str]:
    ip_obj = _normalize_ip(raw_ip)
    ip_str = str(ip_obj).lower()

    if ip_str in _CLOUD_METADATA_HOSTS:
        return False, "cloud_metadata_blocked"
    if ip_obj.is_loopback:
        if host in allowed_loopback_hosts:
            return True, "loopback_allowed"
        return False, "loopback_blocked"
    if ip_obj.is_link_local:
        return False, "link_local_blocked"
    if ip_obj.is_private:
        return False, "private_ip_blocked"
    if ip_obj.is_multicast:
        return False, "multicast_ip_blocked"
    if ip_obj.is_unspecified:
        return False, "unspecified_ip_blocked"
    if ip_obj.is_reserved:
        return False, "reserved_ip_blocked"
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return False, "cgnat_ip_blocked"
    return True, "allowed"


def _extract_resolved_ips(resolved: Any) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if not resolved or isinstance(resolved, (str, bytes)):
        if isinstance(resolved, str):
            return [ipaddress.ip_address(resolved.strip())]
        return []

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for entry in resolved:
        candidate: str | None = None
        if isinstance(entry, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            ips.append(entry)
            continue
        if isinstance(entry, str):
            candidate = entry.strip()
        elif isinstance(entry, (tuple, list)) and len(entry) >= 5:
            sockaddr = entry[4]
            if isinstance(sockaddr, (tuple, list)) and sockaddr:
                candidate = str(sockaddr[0]).strip()
        if candidate is None or not candidate:
            raise ValueError(f"Unrecognized resolver entry: {entry!r}")
        # Strip IPv6 zone identifier if present.
        if "%" in candidate:
            candidate = candidate.split("%", 1)[0]
        ips.append(ipaddress.ip_address(candidate))
    return ips


def _stdlib_check_ssrf_url(
    url: str,
    *,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Any] | None = None,
) -> tuple[bool, str]:
    if not isinstance(url, str) or not url.strip():
        return False, "empty_url"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False, "control_char_in_url"

    parsed = urlsplit(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return False, f"disallowed_scheme:{scheme or 'empty'}"

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False, "userinfo_not_allowed"

    raw_host = parsed.hostname
    if not raw_host:
        return False, "missing_hostname"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_host):
        return False, "malformed_hostname"

    host = raw_host.lower().rstrip(".")
    if not host:
        return False, "missing_hostname"
    if host in _CLOUD_METADATA_HOSTS:
        return False, "cloud_metadata_blocked"

    allowed_loopback = frozenset(
        h.strip().lower().rstrip(".")
        for h in allow_loopback_hosts
        if isinstance(h, str) and h.strip()
    )

    # Check literal IP first.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        return _classify_ip(literal_ip, host=host, allowed_loopback_hosts=allowed_loopback)

    # Resolve hostname (fail-closed on any exception or empty result).
    try:
        raw_resolved = resolver(host) if resolver is not None else socket.getaddrinfo(host, None)
        resolved_ips = _extract_resolved_ips(raw_resolved)
    except Exception:
        return False, "dns_resolution_failed"

    if not resolved_ips:
        return False, "dns_resolution_failed"

    for ip_obj in resolved_ips:
        ok, reason = _classify_ip(ip_obj, host=host, allowed_loopback_hosts=allowed_loopback)
        if not ok:
            return False, reason

    return True, "allowed"


def _check_ssrf_url(
    url: str,
    *,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Any] | None = None,
) -> tuple[bool, str]:
    mod = _load_ssrf_guard_module()
    if mod is not None:
        res = mod.check_ssrf_url(
            url,
            allow_loopback_hosts=tuple(allow_loopback_hosts),
            resolver=resolver,
        )
        allowed = _parse_field(res, "allowed", None)
        blocked = _parse_field(res, "blocked", None)
        reason = str(
            _parse_field(res, "violation_code", None)
            or _parse_field(res, "violation", None)
            or _parse_field(res, "reason", None)
            or ""
        )
        if blocked is True or allowed is False:
            return False, reason or "blocked_by_ssrf_guard"
        if allowed is True:
            return True, reason or "allowed"
        return False, reason or "blocked_by_ssrf_guard"

    return _stdlib_check_ssrf_url(
        url,
        allow_loopback_hosts=allow_loopback_hosts,
        resolver=resolver,
    )


def _iter_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(value)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            yield from _iter_strings(item)


def _stdlib_check_five_hard_walls(action: Any) -> tuple[bool, str | None, str]:
    if isinstance(action, Mapping):
        focused: list[Any] = []
        for field_name in (
            "action",
            "selector",
            "url",
            "url_template",
            "value",
            "value_template",
            "label",
            "text",
            "description",
        ):
            if field_name in action:
                focused.append(action[field_name])
        # Also inspect remaining nested values so hidden action fields cannot evade detection.
        for key, value in action.items():
            if key not in {
                "action",
                "selector",
                "url",
                "url_template",
                "value",
                "value_template",
                "label",
                "text",
                "description",
                "roi_anchor",
                "index",
                "requires_tier_b_pause",
            }:
                focused.append({key: value})
        haystack = " ".join(_iter_strings(focused))
    else:
        haystack = " ".join(_iter_strings(action))

    if not haystack:
        return False, None, ""

    lowered = haystack.lower()
    for wall_type, substrings in _HARD_WALL_SUBSTRING_PATTERNS:
        for token in substrings:
            if token in lowered:
                return True, wall_type, f"matched_hard_wall_token:{token}"

    for wall_type, pattern in _HARD_WALL_WORD_PATTERNS:
        match = pattern.search(haystack)
        if match is not None:
            return True, wall_type, f"matched_hard_wall_keyword:{match.group(0).lower()}"

    return False, None, ""


def _check_five_hard_walls(action: Any) -> tuple[bool, str | None, str]:
    mod = _load_ssrf_guard_module()
    if mod is not None:
        res = mod.check_five_hard_walls(action)
        triggered = _parse_field(res, "triggered", None)
        blocked = _parse_field(res, "blocked", None)
        allowed = _parse_field(res, "allowed", None)
        wall_type = _parse_field(res, "wall_type", None) or _parse_field(res, "violation", None)
        reason = str(_parse_field(res, "reason", None) or _parse_field(res, "violation", None) or "")
        if triggered is True or blocked is True or allowed is False:
            return True, str(wall_type or "tier_b_hard_wall"), reason or "triggered_by_hard_wall_guard"
        return False, None, ""

    return _stdlib_check_five_hard_walls(action)


def _normalize_roi_tuple(raw_roi: Any, *, allow_none: bool = False) -> tuple[float, float, float, float] | None:
    if raw_roi is None and allow_none:
        return None
    if not isinstance(raw_roi, (list, tuple)) or len(raw_roi) != 4:
        raise PlaybookCompilationError(f"Invalid roi_anchor (expected 4-element sequence): {raw_roi!r}")
    out: list[float] = []
    for coord in raw_roi:
        if isinstance(coord, bool) or not isinstance(coord, (int, float)):
            raise PlaybookCompilationError(f"Invalid roi_anchor coordinate type: {coord!r}")
        fval = float(coord)
        if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
            raise PlaybookCompilationError(f"roi_anchor coordinate out of [0.0, 1.0]: {coord!r}")
        out.append(fval)
    return (out[0], out[1], out[2], out[3])


def _viewport_aspect_bucket(viewport: Any) -> dict[str, Any]:
    width: float | None = None
    height: float | None = None
    if isinstance(viewport, Mapping):
        w = viewport.get("width", viewport.get("w"))
        h = viewport.get("height", viewport.get("h"))
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            width = float(w)
        if isinstance(h, (int, float)) and not isinstance(h, bool):
            height = float(h)
    elif isinstance(viewport, (list, tuple)) and len(viewport) == 2:
        w, h = viewport
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            width = float(w)
        if isinstance(h, (int, float)) and not isinstance(h, bool):
            height = float(h)

    if width is None or height is None or width <= 0.0 or height <= 0.0:
        return {"bucket": "unknown", "ratio": 0.0}

    ratio = width / height
    if ratio < 0.85:
        bucket = "portrait"
    elif ratio <= 1.15:
        bucket = "square"
    elif ratio <= 2.1:
        bucket = "landscape"
    else:
        bucket = "ultrawide"
    return {"bucket": bucket, "ratio": round(ratio, 2)}


def compute_ui_fingerprint(ui_state: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over normalized UI layout structure."""
    if not isinstance(ui_state, Mapping):
        raise TypeError(f"ui_state must be a mapping, got {type(ui_state).__name__}")

    route = str(ui_state.get("route") or "")
    if not route and ui_state.get("url"):
        parsed = urlsplit(str(ui_state["url"]))
        route = parsed.path or "/"

    raw_landmarks = ui_state.get("landmarks") or ()
    landmarks: list[str] = sorted(
        {
            str(item) if not isinstance(item, Mapping) else _canonical_json(item)
            for item in raw_landmarks
        }
    )

    raw_elements = ui_state.get("elements") or ()
    normalized_elements: list[dict[str, Any]] = []
    for elem in raw_elements:
        if not isinstance(elem, Mapping):
            normalized_elements.append({"selector": str(elem), "role": "", "roi_anchor": None})
            continue
        selector = str(elem.get("selector") or "")
        role = str(elem.get("role") or "")
        raw_roi = elem.get("roi_anchor", elem.get("roi", elem.get("bbox")))
        roi_rounded: list[float] | None = None
        if isinstance(raw_roi, (list, tuple)) and len(raw_roi) == 4:
            try:
                roi_rounded = [round(float(c), 3) for c in raw_roi]
            except (TypeError, ValueError):
                roi_rounded = None
        normalized_elements.append(
            {
                "selector": selector,
                "role": role,
                "roi_anchor": roi_rounded,
            }
        )

    normalized_elements.sort(key=_canonical_json)

    canonical_layout = {
        "route": route,
        "landmarks": landmarks,
        "elements": normalized_elements,
        "viewport": _viewport_aspect_bucket(ui_state.get("viewport")),
    }
    return _sha256_hex(_canonical_json(canonical_layout))


def _compute_provenance_sha256(
    *,
    schema_version: str,
    playbook_id: str,
    source_trace_digests: Sequence[str],
    parameter_names: Sequence[str],
    expected_ui_fingerprint: str,
    steps: Sequence[PlaybookStep],
    replay_cost_usd: float,
) -> str:
    payload = {
        "schema_version": schema_version,
        "playbook_id": playbook_id,
        "source_trace_digests": list(source_trace_digests),
        "parameter_names": list(parameter_names),
        "expected_ui_fingerprint": expected_ui_fingerprint,
        "steps": [step.to_dict() for step in steps],
        "replay_cost_usd": float(replay_cost_usd),
    }
    return _sha256_hex(_canonical_json(payload))


def _render_template(template: str, params: Mapping[str, Any]) -> tuple[str, str | None]:
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in params or params[name] is None:
            missing.append(name)
            return match.group(0)
        return str(params[name])

    rendered = _PLACEHOLDER_RE.sub(_replace, template)
    if missing:
        return rendered, missing[0]
    return rendered, None


def _extract_trace_digest(trace: Mapping[str, Any]) -> str:
    raw_steps = trace.get("steps") or ()
    normalized_steps = []
    for idx, step in enumerate(raw_steps):
        if isinstance(step, Mapping):
            normalized_steps.append(
                {
                    "index": idx,
                    "action": str(step.get("action") or ""),
                    "selector": str(step.get("selector") or ""),
                    "roi_anchor": list(_normalize_roi_tuple(step.get("roi_anchor"))),  # type: ignore[arg-type]
                    "url": str(step.get("url", step.get("url_template", "")) or ""),
                    "value": str(step.get("value", step.get("value_template", "")) or ""),
                    "expected_post_state": _normalize_json_value(step.get("expected_post_state") or {}),
                }
            )
    ui_state = trace.get("ui_state")
    if ui_state is None:
        ui_state = trace.get("expected_ui_state")
    fp = compute_ui_fingerprint(ui_state) if isinstance(ui_state, Mapping) else compute_ui_fingerprint({})
    return _sha256_hex(
        _canonical_json(
            {
                "success": True,
                "ui_fingerprint": fp,
                "steps": normalized_steps,
            }
        )
    )


def _get_tab_state_str(tab_controller: Any, tab_id: str) -> str:
    if tab_controller is None:
        return ""
    if hasattr(tab_controller, "get_tab_state") and callable(tab_controller.get_tab_state):
        try:
            return str(tab_controller.get_tab_state(tab_id) or "")
        except Exception:
            pass
    if hasattr(tab_controller, "get_tab") and callable(tab_controller.get_tab):
        try:
            rec = tab_controller.get_tab(tab_id)
            if rec is not None:
                state = rec.get("state") if isinstance(rec, Mapping) else getattr(rec, "state", None)
                if state is not None:
                    return str(getattr(state, "value", state))
        except Exception:
            pass
    tabs = getattr(tab_controller, "tabs", None)
    if isinstance(tabs, Mapping) and tab_id in tabs:
        entry = tabs[tab_id]
        if isinstance(entry, Mapping):
            return str(entry.get("state") or entry.get("status") or "")
        return str(getattr(entry, "state", None) or getattr(entry, "status", None) or entry)
    return ""


def _is_tab_human_approved(tab_controller: Any, tab_id: str) -> bool:
    if tab_controller is None:
        return False
    if hasattr(tab_controller, "is_human_approved") and callable(tab_controller.is_human_approved):
        try:
            return bool(tab_controller.is_human_approved(tab_id))
        except Exception:
            pass
    state = _get_tab_state_str(tab_controller, tab_id).upper()
    return "HUMAN_APPROVED" in state


def _invoke_trigger_hard_wall(tab_controller: Any, tab_id: str, wall_type: str, reason: str) -> None:
    if tab_controller is None or not hasattr(tab_controller, "trigger_hard_wall"):
        return
    fn = tab_controller.trigger_hard_wall
    try:
        fn(tab_id, wall_type=wall_type, reason=reason)
    except TypeError:
        try:
            fn(tab_id, wall_type, reason)
        except TypeError:
            fn(tab_id, wall_type)


class CerebellumPlaybookCompiler:
    """Compiles repeated successful traces into deterministic ``CerebellumPlaybookV1``."""

    def compile_from_traces(
        self,
        traces: Sequence[Mapping[str, Any]],
        *,
        playbook_id: str,
        min_repeats: int = 3,
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Any] | None = None,
    ) -> CerebellumPlaybookV1:
        if not isinstance(playbook_id, str) or not playbook_id.strip():
            raise PlaybookCompilationError("playbook_id must be a non-empty string")
        if isinstance(min_repeats, bool) or not isinstance(min_repeats, int) or min_repeats < 1:
            raise PlaybookCompilationError(f"min_repeats must be an integer >= 1, got {min_repeats!r}")

        successful: list[Mapping[str, Any]] = [
            t for t in traces if isinstance(t, Mapping) and t.get("success") is True
        ]
        if len(successful) < min_repeats:
            raise PlaybookCompilationError(
                f"Need at least {min_repeats} successful traces, got {len(successful)}"
            )

        reference_steps: list[Mapping[str, Any]] | None = None
        ui_fingerprints: list[str] = []

        for trace_idx, trace in enumerate(successful):
            steps = trace.get("steps")
            if not isinstance(steps, (list, tuple)) or not steps:
                raise PlaybookCompilationError(f"Trace {trace_idx} has missing or empty steps")

            for step_idx, step in enumerate(steps):
                if not isinstance(step, Mapping):
                    raise PlaybookCompilationError(
                        f"Trace {trace_idx} step {step_idx} must be a mapping"
                    )
                action = step.get("action")
                selector = step.get("selector")
                if not isinstance(action, str) or not action.strip():
                    raise PlaybookCompilationError(
                        f"Trace {trace_idx} step {step_idx} missing valid action"
                    )
                if not isinstance(selector, str) or not selector.strip():
                    raise PlaybookCompilationError(
                        f"Trace {trace_idx} step {step_idx} missing valid selector"
                    )
                _normalize_roi_tuple(step.get("roi_anchor"))

                url = str(step.get("url", step.get("url_template", "")) or "")
                if url:
                    ok, reason = _check_ssrf_url(
                        url,
                        allow_loopback_hosts=allow_loopback_hosts,
                        resolver=resolver,
                    )
                    if not ok:
                        raise PlaybookCompilationError(
                            f"SSRF check failed at trace {trace_idx} step {step_idx}: {reason}"
                        )

            if reference_steps is None:
                reference_steps = list(steps)
            else:
                if len(steps) != len(reference_steps):
                    raise PlaybookCompilationError(
                        f"Trace {trace_idx} step length {len(steps)} != reference {len(reference_steps)}"
                    )
                for step_idx, (ref_step, cur_step) in enumerate(zip(reference_steps, steps)):
                    if cur_step["action"] != ref_step["action"] or cur_step["selector"] != ref_step["selector"]:
                        raise PlaybookCompilationError(
                            f"Trace {trace_idx} diverges at step {step_idx}: "
                            f"({cur_step['action']!r}, {cur_step['selector']!r}) != "
                            f"({ref_step['action']!r}, {ref_step['selector']!r})"
                        )

            ui_state = trace.get("ui_state")
            if ui_state is None:
                ui_state = trace.get("expected_ui_state")
            fp = (
                compute_ui_fingerprint(ui_state)
                if isinstance(ui_state, Mapping)
                else compute_ui_fingerprint({})
            )
            ui_fingerprints.append(fp)

        assert reference_steps is not None
        expected_ui_fingerprint = ui_fingerprints[0]
        if any(fp != expected_ui_fingerprint for fp in ui_fingerprints[1:]):
            raise PlaybookCompilationError("Inconsistent base UI fingerprints across traces")

        compiled_steps: list[PlaybookStep] = []
        parameter_names: list[str] = []

        for step_idx in range(len(reference_steps)):
            step_variants = [trace["steps"][step_idx] for trace in successful]
            action = str(step_variants[0]["action"])
            selector = str(step_variants[0]["selector"])

            rois = [_normalize_roi_tuple(s["roi_anchor"]) for s in step_variants]
            mean_roi = tuple(
                round(sum(roi[axis] for roi in rois if roi is not None) / len(rois), 6)
                for axis in range(4)
            )

            values = [str(s.get("value", s.get("value_template", "")) or "") for s in step_variants]
            urls = [str(s.get("url", s.get("url_template", "")) or "") for s in step_variants]

            value_varies = len(set(values)) > 1
            url_varies = len(set(urls)) > 1

            explicit_param = ""
            for s in step_variants:
                candidate = s.get("param_name")
                if isinstance(candidate, str) and candidate.strip():
                    explicit_param = candidate.strip()
                    break

            if value_varies:
                param_name = explicit_param or f"param_{step_idx}"
                value_template = f"{{{{{param_name}}}}}"
                if param_name not in parameter_names:
                    parameter_names.append(param_name)
            else:
                value_template = values[0]

            if url_varies:
                if value_varies:
                    url_param_name = f"url_{step_idx}"
                else:
                    url_param_name = explicit_param or f"param_{step_idx}"
                url_template = f"{{{{{url_param_name}}}}}"
                if url_param_name not in parameter_names:
                    parameter_names.append(url_param_name)
            else:
                url_template = urls[0]

            # Preserve expected_post_state if present on the reference step.
            raw_post_states = [
                _normalize_json_value(s.get("expected_post_state") or {})
                for s in step_variants
            ]
            expected_post_state: dict[str, Any] = {}
            if isinstance(raw_post_states[0], dict):
                if all(ps == raw_post_states[0] for ps in raw_post_states[1:]):
                    expected_post_state = dict(raw_post_states[0])
                else:
                    expected_post_state = dict(raw_post_states[0])

            requires_pause = False
            for variant in step_variants:
                triggered, _wall, _reason = _check_five_hard_walls(variant)
                if triggered:
                    requires_pause = True
                    break
            if not requires_pause:
                template_probe = {
                    "action": action,
                    "selector": selector,
                    "url_template": url_template,
                    "value_template": value_template,
                }
                triggered, _wall, _reason = _check_five_hard_walls(template_probe)
                if triggered:
                    requires_pause = True

            compiled_steps.append(
                PlaybookStep(
                    index=step_idx,
                    action=action,
                    selector=selector,
                    roi_anchor=(mean_roi[0], mean_roi[1], mean_roi[2], mean_roi[3]),
                    url_template=url_template,
                    value_template=value_template,
                    expected_post_state=expected_post_state,
                    requires_tier_b_pause=requires_pause,
                )
            )

        source_trace_digests = tuple(sorted(_extract_trace_digest(t) for t in successful))
        replay_cost_usd = 0.0
        provenance_sha256 = _compute_provenance_sha256(
            schema_version=SCHEMA_VERSION,
            playbook_id=playbook_id,
            source_trace_digests=source_trace_digests,
            parameter_names=parameter_names,
            expected_ui_fingerprint=expected_ui_fingerprint,
            steps=compiled_steps,
            replay_cost_usd=replay_cost_usd,
        )

        return CerebellumPlaybookV1(
            schema_version=SCHEMA_VERSION,
            playbook_id=playbook_id,
            source_trace_count=len(successful),
            source_trace_digests=source_trace_digests,
            parameter_names=tuple(parameter_names),
            expected_ui_fingerprint=expected_ui_fingerprint,
            steps=tuple(compiled_steps),
            replay_cost_usd=replay_cost_usd,
            provenance_sha256=provenance_sha256,
            created_at_utc=datetime.now(timezone.utc).isoformat(),
        )

    def verify_provenance(self, playbook: CerebellumPlaybookV1) -> bool:
        if not isinstance(playbook, CerebellumPlaybookV1):
            return False
        if playbook.schema_version != SCHEMA_VERSION:
            return False
        if playbook.replay_cost_usd != 0.0:
            return False
        expected = _compute_provenance_sha256(
            schema_version=playbook.schema_version,
            playbook_id=playbook.playbook_id,
            source_trace_digests=playbook.source_trace_digests,
            parameter_names=playbook.parameter_names,
            expected_ui_fingerprint=playbook.expected_ui_fingerprint,
            steps=playbook.steps,
            replay_cost_usd=playbook.replay_cost_usd,
        )
        return expected == playbook.provenance_sha256

    def to_json(self, playbook: CerebellumPlaybookV1) -> str:
        return _canonical_json(playbook.to_dict())

    def from_json(self, raw: str) -> CerebellumPlaybookV1:
        if not isinstance(raw, str) or not raw.strip():
            raise PlaybookIntegrityError("Playbook JSON must be a non-empty string")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PlaybookIntegrityError(f"Malformed playbook JSON: {exc}") from exc

        if not isinstance(data, Mapping):
            raise PlaybookIntegrityError("Playbook JSON root must be an object")

        if data.get("schema_version") != SCHEMA_VERSION:
            raise PlaybookIntegrityError(
                f"Invalid schema_version: {data.get('schema_version')!r} != {SCHEMA_VERSION!r}"
            )

        cost = data.get("replay_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or float(cost) != 0.0:
            raise PlaybookIntegrityError(f"Invalid replay_cost_usd (must be 0.0): {cost!r}")

        playbook_id = data.get("playbook_id")
        if not isinstance(playbook_id, str) or not playbook_id.strip():
            raise PlaybookIntegrityError("Missing or invalid playbook_id")

        source_trace_count = data.get("source_trace_count")
        if isinstance(source_trace_count, bool) or not isinstance(source_trace_count, int) or source_trace_count < 1:
            raise PlaybookIntegrityError("Invalid source_trace_count")

        raw_digests = data.get("source_trace_digests")
        raw_params = data.get("parameter_names")
        expected_ui_fingerprint = data.get("expected_ui_fingerprint")
        raw_steps = data.get("steps")
        provenance_sha256 = data.get("provenance_sha256")
        created_at_utc = data.get("created_at_utc")

        if not isinstance(raw_digests, list) or not all(isinstance(d, str) for d in raw_digests):
            raise PlaybookIntegrityError("Invalid source_trace_digests")
        if not isinstance(raw_params, list) or not all(isinstance(p, str) for p in raw_params):
            raise PlaybookIntegrityError("Invalid parameter_names")
        if not isinstance(expected_ui_fingerprint, str) or not expected_ui_fingerprint:
            raise PlaybookIntegrityError("Invalid expected_ui_fingerprint")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise PlaybookIntegrityError("Invalid steps list")
        if not isinstance(provenance_sha256, str) or not provenance_sha256:
            raise PlaybookIntegrityError("Invalid provenance_sha256")
        if not isinstance(created_at_utc, str) or not created_at_utc:
            raise PlaybookIntegrityError("Invalid created_at_utc")

        steps: list[PlaybookStep] = []
        for idx, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, Mapping):
                raise PlaybookIntegrityError(f"Step {idx} must be an object")
            try:
                roi = _normalize_roi_tuple(raw_step.get("roi_anchor"))
            except PlaybookCompilationError as exc:
                raise PlaybookIntegrityError(f"Step {idx} has invalid roi_anchor: {exc}") from exc
            assert roi is not None

            step_index = raw_step.get("index")
            action = raw_step.get("action")
            selector = raw_step.get("selector")
            url_template = raw_step.get("url_template", "")
            value_template = raw_step.get("value_template", "")
            expected_post_state = raw_step.get("expected_post_state", {})
            requires_pause = raw_step.get("requires_tier_b_pause", False)

            if isinstance(step_index, bool) or not isinstance(step_index, int):
                raise PlaybookIntegrityError(f"Step {idx} has invalid index")
            if not isinstance(action, str) or not action:
                raise PlaybookIntegrityError(f"Step {idx} has invalid action")
            if not isinstance(selector, str) or not selector:
                raise PlaybookIntegrityError(f"Step {idx} has invalid selector")
            if not isinstance(url_template, str) or not isinstance(value_template, str):
                raise PlaybookIntegrityError(f"Step {idx} templates must be strings")
            if not isinstance(expected_post_state, Mapping):
                raise PlaybookIntegrityError(f"Step {idx} expected_post_state must be an object")
            if not isinstance(requires_pause, bool):
                raise PlaybookIntegrityError(f"Step {idx} requires_tier_b_pause must be bool")

            steps.append(
                PlaybookStep(
                    index=step_index,
                    action=action,
                    selector=selector,
                    roi_anchor=roi,
                    url_template=url_template,
                    value_template=value_template,
                    expected_post_state=dict(expected_post_state),
                    requires_tier_b_pause=requires_pause,
                )
            )

        playbook = CerebellumPlaybookV1(
            schema_version=SCHEMA_VERSION,
            playbook_id=playbook_id,
            source_trace_count=source_trace_count,
            source_trace_digests=tuple(raw_digests),
            parameter_names=tuple(raw_params),
            expected_ui_fingerprint=expected_ui_fingerprint,
            steps=tuple(steps),
            replay_cost_usd=0.0,
            provenance_sha256=provenance_sha256,
            created_at_utc=created_at_utc,
        )
        if not self.verify_provenance(playbook):
            raise PlaybookIntegrityError("Playbook provenance SHA-256 verification failed")
        return playbook


class CerebellumPlaybookReplayer:
    """Replays verified ``CerebellumPlaybookV1`` artifacts at zero cost."""

    def __init__(self, compiler: CerebellumPlaybookCompiler | None = None) -> None:
        self._compiler = compiler or CerebellumPlaybookCompiler()

    def replay(
        self,
        playbook: CerebellumPlaybookV1,
        *,
        params: Mapping[str, Any] | None = None,
        current_ui_state: Mapping[str, Any],
        tab_id: str = "tab_1",
        tab_controller: Any | None = None,
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Any] | None = None,
        step_executor: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    ) -> ReplayOutcome:
        # 1. Verify provenance integrity.
        if not self._compiler.verify_provenance(playbook):
            raise PlaybookIntegrityError("Playbook provenance verification failed before replay")

        # 2. Check tab autonomous execution permission.
        if tab_controller is not None and not tab_controller.can_execute_autonomously(tab_id):
            tab_state = _get_tab_state_str(tab_controller, tab_id).upper()
            if any(marker in tab_state for marker in ("PAUSE", "TIER_B", "WALL")):
                status = "paused_tier_b"
            else:
                status = "aborted_tab"
            return ReplayOutcome(
                status=status,
                playbook_id=playbook.playbook_id,
                tab_id=tab_id,
                replay_cost_usd=0.0,
                fallback_to_vision=False,
                drift_detected=False,
                steps_executed=0,
                reason=f"tab_not_autonomous:{tab_state or 'blocked'}",
                provenance_sha256=playbook.provenance_sha256,
            )

        # 3. Check UI layout fingerprint drift before executing step 0.
        current_fp = compute_ui_fingerprint(current_ui_state)
        if current_fp != playbook.expected_ui_fingerprint:
            return ReplayOutcome(
                status="fallback_to_vision",
                playbook_id=playbook.playbook_id,
                tab_id=tab_id,
                replay_cost_usd=0.0,
                fallback_to_vision=True,
                drift_detected=True,
                steps_executed=0,
                reason="ui_fingerprint_mismatch",
                provenance_sha256=playbook.provenance_sha256,
            )

        # 4. Render templates using provided params.
        bound_params: Mapping[str, Any] = params if params is not None else {}
        rendered_steps: list[dict[str, Any]] = []
        for step in playbook.steps:
            rendered_url, missing_url_param = _render_template(step.url_template, bound_params)
            if missing_url_param is not None:
                return ReplayOutcome(
                    status="fallback_to_vision",
                    playbook_id=playbook.playbook_id,
                    tab_id=tab_id,
                    replay_cost_usd=0.0,
                    fallback_to_vision=True,
                    drift_detected=False,
                    steps_executed=0,
                    reason=f"missing_required_param:{missing_url_param}",
                    provenance_sha256=playbook.provenance_sha256,
                )

            rendered_value, missing_val_param = _render_template(step.value_template, bound_params)
            if missing_val_param is not None:
                return ReplayOutcome(
                    status="fallback_to_vision",
                    playbook_id=playbook.playbook_id,
                    tab_id=tab_id,
                    replay_cost_usd=0.0,
                    fallback_to_vision=True,
                    drift_detected=False,
                    steps_executed=0,
                    reason=f"missing_required_param:{missing_val_param}",
                    provenance_sha256=playbook.provenance_sha256,
                )

            rendered_steps.append(
                {
                    "index": step.index,
                    "action": step.action,
                    "selector": step.selector,
                    "roi_anchor": step.roi_anchor,
                    "url": rendered_url,
                    "url_template": step.url_template,
                    "value": rendered_value,
                    "value_template": step.value_template,
                    "expected_post_state": dict(step.expected_post_state),
                    "requires_tier_b_pause": step.requires_tier_b_pause,
                }
            )

        # 5. Pre-flight S0 SSRF check on EVERY rendered URL before step 0.
        for rendered in rendered_steps:
            url = rendered["url"]
            if url:
                ok, reason = _check_ssrf_url(
                    url,
                    allow_loopback_hosts=allow_loopback_hosts,
                    resolver=resolver,
                )
                if not ok:
                    return ReplayOutcome(
                        status="blocked_ssrf",
                        playbook_id=playbook.playbook_id,
                        tab_id=tab_id,
                        replay_cost_usd=0.0,
                        fallback_to_vision=False,
                        drift_detected=False,
                        steps_executed=0,
                        reason=f"ssrf_blocked_step_{rendered['index']}:{reason}",
                        provenance_sha256=playbook.provenance_sha256,
                        ssrf_violation=reason,
                    )

        # 6 & 7. Execute steps with 5-Hard-Wall checks and post-state invariant verification.
        step_results: list[dict[str, Any]] = []
        human_approved = _is_tab_human_approved(tab_controller, tab_id)

        for step, rendered in zip(playbook.steps, rendered_steps):
            wall_triggered, wall_type, wall_reason = _check_five_hard_walls(rendered)
            if step.requires_tier_b_pause and not wall_triggered:
                wall_triggered = True
                wall_type = "tier_b_hard_wall"
                wall_reason = "compiled_requires_tier_b_pause"

            if wall_triggered and not human_approved:
                resolved_wall_type = wall_type or "tier_b_hard_wall"
                resolved_reason = wall_reason or "hard_wall_triggered"
                _invoke_trigger_hard_wall(tab_controller, tab_id, resolved_wall_type, resolved_reason)
                return ReplayOutcome(
                    status="paused_tier_b",
                    playbook_id=playbook.playbook_id,
                    tab_id=tab_id,
                    replay_cost_usd=0.0,
                    fallback_to_vision=False,
                    drift_detected=False,
                    steps_executed=len(step_results),
                    reason=resolved_reason,
                    provenance_sha256=playbook.provenance_sha256,
                    wall_type=resolved_wall_type,
                    step_results=tuple(step_results),
                )

            if step_executor is not None:
                exec_output = step_executor(dict(rendered))
            else:
                exec_output = {
                    **dict(step.expected_post_state),
                    "mode": "deterministic_plan",
                }

            mismatch_key: str | None = None
            if step.expected_post_state:
                if not isinstance(exec_output, Mapping):
                    mismatch_key = "__non_mapping_output__"
                else:
                    for expected_key, expected_val in step.expected_post_state.items():
                        if expected_key not in exec_output or exec_output[expected_key] != expected_val:
                            mismatch_key = expected_key
                            break

            result_entry: dict[str, Any] = {
                "index": step.index,
                "action": step.action,
                "selector": step.selector,
                "ok": mismatch_key is None,
                "output": _normalize_json_value(exec_output),
            }
            if mismatch_key is not None:
                result_entry["mismatch_key"] = mismatch_key
            step_results.append(result_entry)

            if mismatch_key is not None:
                return ReplayOutcome(
                    status="fallback_to_vision",
                    playbook_id=playbook.playbook_id,
                    tab_id=tab_id,
                    replay_cost_usd=0.0,
                    fallback_to_vision=True,
                    drift_detected=True,
                    steps_executed=len(step_results),
                    reason=f"post_state_mismatch_step_{step.index}:{mismatch_key}",
                    provenance_sha256=playbook.provenance_sha256,
                    step_results=tuple(step_results),
                )

        # 8. All steps succeeded at zero replay cost.
        return ReplayOutcome(
            status="replayed_zero_cost",
            playbook_id=playbook.playbook_id,
            tab_id=tab_id,
            replay_cost_usd=0.0,
            fallback_to_vision=False,
            drift_detected=False,
            steps_executed=len(playbook.steps),
            reason="all_steps_replayed",
            provenance_sha256=playbook.provenance_sha256,
            step_results=tuple(step_results),
        )


def compile_playbook_from_traces(
    traces: Sequence[Mapping[str, Any]],
    *,
    playbook_id: str,
    min_repeats: int = 3,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Any] | None = None,
) -> CerebellumPlaybookV1:
    """Convenience wrapper around ``CerebellumPlaybookCompiler.compile_from_traces``."""
    return CerebellumPlaybookCompiler().compile_from_traces(
        traces,
        playbook_id=playbook_id,
        min_repeats=min_repeats,
        allow_loopback_hosts=allow_loopback_hosts,
        resolver=resolver,
    )


def _slug_identifier(value: str, fallback: str = "step") -> str:
    slug = _SLUG_RE.sub("_", str(value).strip().lower()).strip("_")
    return slug or fallback


def build_deopt_policy(
    *,
    on_selector_drift: str = "escalate_jev_s1",
    fallback_vision: bool = True,
    emit_deopt_bailout: bool = True,
) -> dict[str, Any]:
    """Build a GATE-05 compliant ``deopt_policy`` dict (zero regex verdicts)."""
    strategy = str(on_selector_drift).strip().lower()
    if strategy not in _ALLOWED_DEOPT_STRATEGIES:
        raise ValueError(
            f"Invalid on_selector_drift {on_selector_drift!r}; "
            f"expected one of {sorted(_ALLOWED_DEOPT_STRATEGIES)}"
        )
    return {
        "on_selector_drift": strategy,
        "fallback_vision": bool(fallback_vision),
        "emit_deopt_bailout": bool(emit_deopt_bailout),
    }


def _validate_deopt_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(policy, Mapping) or not policy:
        raise ValueError("deopt_policy must be a non-empty mapping")
    normalized = dict(policy)
    bad_keys = sorted(k for k in normalized if str(k).strip().lower() in _BANNED_DEOPT_REGEX_KEYS)
    if bad_keys:
        raise ValueError(
            f"deopt_policy must not contain regex semantic verdict keys: {bad_keys}"
        )
    strategy = str(normalized.get("on_selector_drift", "")).strip().lower()
    if strategy not in _ALLOWED_DEOPT_STRATEGIES:
        raise ValueError(
            f"Invalid deopt_policy.on_selector_drift {normalized.get('on_selector_drift')!r}; "
            f"expected one of {sorted(_ALLOWED_DEOPT_STRATEGIES)}"
        )
    normalized["on_selector_drift"] = strategy
    normalized.setdefault("fallback_vision", True)
    normalized.setdefault("emit_deopt_bailout", True)
    return normalized


def _validate_jev_questions(
    questions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(questions, (str, bytes)) or not isinstance(questions, Sequence) or not questions:
        raise ValueError("jev_questions must be a non-empty sequence of mappings")
    validated: list[dict[str, Any]] = []
    for idx, q in enumerate(questions):
        if not isinstance(q, Mapping):
            raise TypeError(f"jev_questions[{idx}] must be a mapping")
        q_copy = dict(q)
        wire_type = q_copy.get("wire_type")
        if wire_type not in _ALLOWED_JEV_WIRE_TYPES:
            raise ValueError(
                f"jev_questions[{idx}]: invalid wire_type {wire_type!r}; "
                f"allowed={sorted(_ALLOWED_JEV_WIRE_TYPES)} ('json' is forbidden)"
            )
        validated.append(q_copy)
    return validated


def compile_to_smartscript_v2(
    traces_or_playbook: CerebellumPlaybookV1 | Sequence[Mapping[str, Any]],
    *,
    playbook_id: str = "",
    min_repeats: int = 3,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Any] | None = None,
    include_jev_s1_verify: bool = True,
    include_multimodal_s2_heal: bool = True,
    deopt_policy: Mapping[str, Any] | None = None,
    default_channel: str | None = None,
    jev_questions: Sequence[Mapping[str, Any]] | None = None,
    s2_role: str = "heal_atlas",
    preferred_provider: str | None = None,
    validate: bool = False,
) -> dict[str, Any]:
    """Unified compiler producing a ``smartscript.v2`` DAG dict from traces or a playbook."""
    if isinstance(traces_or_playbook, CerebellumPlaybookV1):
        playbook = traces_or_playbook
    else:
        resolved_id = playbook_id.strip()
        if not resolved_id:
            raise PlaybookCompilationError(
                "playbook_id must be a non-empty string when compiling from traces"
            )
        playbook = compile_playbook_from_traces(
            traces_or_playbook,
            playbook_id=resolved_id,
            min_repeats=min_repeats,
            allow_loopback_hosts=allow_loopback_hosts,
            resolver=resolver,
        )
    return playbook.to_smartscript_v2_dag(
        include_jev_s1_verify=include_jev_s1_verify,
        include_multimodal_s2_heal=include_multimodal_s2_heal,
        deopt_policy=deopt_policy,
        default_channel=default_channel,
        jev_questions=jev_questions,
        s2_role=s2_role,
        preferred_provider=preferred_provider,
        validate=validate,
    )


def replay_playbook(
    playbook: CerebellumPlaybookV1,
    *,
    params: Mapping[str, Any] | None = None,
    current_ui_state: Mapping[str, Any],
    tab_id: str = "tab_1",
    tab_controller: Any | None = None,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Any] | None = None,
    step_executor: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> ReplayOutcome:
    """Convenience wrapper around ``CerebellumPlaybookReplayer.replay``."""
    return CerebellumPlaybookReplayer().replay(
        playbook,
        params=params,
        current_ui_state=current_ui_state,
        tab_id=tab_id,
        tab_controller=tab_controller,
        allow_loopback_hosts=allow_loopback_hosts,
        resolver=resolver,
        step_executor=step_executor,
    )


__all__ = [
    "SCHEMA_VERSION",
    "SMARTSCRIPT_V2_SCHEMA_VERSION",
    "CerebellumPlaybookCompiler",
    "CerebellumPlaybookReplayer",
    "CerebellumPlaybookV1",
    "PlaybookCompilationError",
    "PlaybookIntegrityError",
    "PlaybookStep",
    "ReplayOutcome",
    "build_deopt_policy",
    "compile_playbook_from_traces",
    "compile_to_smartscript_v2",
    "compute_ui_fingerprint",
    "replay_playbook",
]
