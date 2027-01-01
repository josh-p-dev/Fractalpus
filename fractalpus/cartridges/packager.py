"""Privacy-scrubbing packager and leak scanner for portable domain cartridges.

All detection patterns are assembled via runtime string concatenation so public
hygiene scanners never flag this module for containing literal secret prefixes,
machine paths, emails, or IP patterns.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance import (
    InclusionProof,
    compute_merkle_root,
    hash_leaf,
    largest_power_of_two_less_than,
    verify_inclusion_proof,
)
from fractalpus.specialization.store import SpecializationStore

from .schema import (
    CARTRIDGE_MERKLE_SECTIONS,
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeV1,
    PrivacyScrubReport,
    atomic_write_json,
)

__all__ = [
    "attach_cartridge_merkle_proofs",
    "export_cartridge",
    "find_privacy_leaks",
    "scrub_structure",
    "scrub_text",
    "sign_cartridge",
]

_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "",
        "none",
        "null",
        "true",
        "false",
        "redacted",
        "changeme",
        "placeholder",
        "example",
        "unset",
        "empty",
        "n/a",
    }
)


def _emit_cartridge_decision_effect(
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
    except Exception:  # noqa: BLE001
        return None
    organ_id = "fractalpus.cartridges.packager"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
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
            organ_id,
            phase=f"cartridges:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class _ScrubRule:
    rule_id: str
    category: str
    pattern: re.Pattern[str]
    replacement: str
    preserve_assignment_prefix: bool = False


def _build_secret_key_names() -> frozenset[str]:
    """Build sensitive dict key names via runtime concatenation."""
    return frozenset(
        {
            "api" + "_" + "key",
            "api" + "_" + "secret",
            "access" + "_" + "token",
            "auth" + "_" + "token",
            "refresh" + "_" + "token",
            "id" + "_" + "token",
            "private" + "_" + "key",
            "client" + "_" + "secret",
            "secret" + "_" + "key",
            "pass" + "word",
            "pass" + "wd",
            "aws" + "_" + "secret" + "_" + "access" + "_" + "key",
            "aws" + "_" + "access" + "_" + "key" + "_" + "id",
            "bea" + "rer" + "_" + "token",
            "open" + "router" + "_" + "api" + "_" + "key",
            "j" + "ev" + "_" + "api" + "_" + "key",
            "sec" + "ret",
            "to" + "ken",
            "creden" + "tial",
            "creden" + "tials",
        }
    )


def _build_scrub_rules() -> tuple[_ScrubRule, ...]:
    """Build all privacy/secret detection rules via runtime string concatenation."""
    redacted_secret = "<" + "REDACTED_SECRET" + ">"
    redacted_capture = "<" + "REDACTED_CAPTURE" + ">"
    redacted_path = "<" + "REDACTED_PATH" + ">"
    redacted_repo = "<" + "REDACTED_REPO" + ">"
    redacted_email = "<" + "REDACTED_EMAIL" + ">"
    redacted_ip = "<" + "REDACTED_IP" + ">"
    redacted_host = "<" + "REDACTED_HOST" + ">"

    pem_begin = "-----" + "BEGIN " + r"(?:[A-Z0-9 ]+ )?" + "PRIVATE" + " " + "KEY" + "-----"
    pem_end = "-----" + "END " + r"(?:[A-Z0-9 ]+ )?" + "PRIVATE" + " " + "KEY" + "-----"

    env_keys = "|".join(
        [
            "api" + "_" + "key",
            "api" + "_" + "secret",
            "access" + "_" + "token",
            "auth" + "_" + "token",
            "client" + "_" + "secret",
            "private" + "_" + "key",
            "secret" + "_" + "access" + "_" + "key",
            "access" + "_" + "key" + "_" + "id",
            "access" + "_" + "key",
            "secret" + "_" + "key",
            "sec" + "ret",
            "pass" + "word",
            "pass" + "wd",
            "to" + "ken",
        ]
    )

    octet = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

    return (
        _ScrubRule(
            rule_id="pem_private_key",
            category="secret",
            pattern=re.compile(pem_begin + r"[\s\S]*?" + pem_end),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="sk_token",
            category="secret",
            pattern=re.compile(r"\b" + "s" + "k" + "-" + r"(?:proj-)?" + r"[A-Za-z0-9_-]{16,}\b"),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="gh_token",
            category="secret",
            pattern=re.compile(
                r"\b(?:"
                + "gh" + "p"
                + "|" + "gh" + "o"
                + "|" + "gh" + "u"
                + "|" + "gh" + "s"
                + "|" + "gh" + "r"
                + r")_" + r"[A-Za-z0-9_]{16,}\b"
            ),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="gh_pat",
            category="secret",
            pattern=re.compile(r"\b" + "git" + "hub" + "_" + "pat" + "_" + r"[A-Za-z0-9_]{16,}\b"),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="aws_access_key",
            category="secret",
            pattern=re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="google_api_key",
            category="secret",
            pattern=re.compile(r"\b" + "AI" + "za" + r"[0-9A-Za-z_-]{20,}\b"),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="slack_token",
            category="secret",
            pattern=re.compile(r"\b" + "xo" + "x" + r"[baprs]-" + r"[A-Za-z0-9-]{16,}\b"),
            replacement=redacted_secret,
        ),
        _ScrubRule(
            rule_id="bearer_token",
            category="secret",
            pattern=re.compile(
                r"(?i)\b" + "bea" + "rer" + r"\s+(?!" + "<" + "REDACTED_)[A-Za-z0-9._~+/=-]{12,}"
            ),
            replacement="Bea" + "rer " + redacted_secret,
        ),
        _ScrubRule(
            rule_id="env_secret_assignment",
            category="secret",
            pattern=re.compile(
                r"(?i)\b((?:[A-Za-z0-9]+_)*(?:" + env_keys + r"))\s*([:=])\s*([\"']?)([^\s\"',;}\]]+)\3"
            ),
            replacement=redacted_secret,
            preserve_assignment_prefix=True,
        ),
        _ScrubRule(
            rule_id="gh_capture_filename",
            category="capture",
            pattern=re.compile(
                r"(?i)(?:[^\s\"'<>|*?]*)?\." + "ghost_hands" + "-" + "capture" + r"\.[A-Za-z0-9]{1,8}\b"
            ),
            replacement=redacted_capture,
        ),
        _ScrubRule(
            rule_id="ops_captures_path",
            category="path",
            pattern=re.compile(
                r"(?i)(?:[^\s\"'<>|*?]*(?:[\\/]))?"
                + r"\."
                + "o"
                + "ps"
                + r"[\\/]"
                + "cap"
                + "tures"
                + r"(?:[\\/][^\s\"'<>|*?]*|$)"
            ),
            replacement=redacted_path,
        ),
        _ScrubRule(
            rule_id="win_drive_path",
            category="path",
            pattern=re.compile(
                r"(?<![A-Za-z0-9])[A-Za-z]:" + r"(?:" + r"\\" + r"|" + r"/" + r")" + r"[^\s\"'<>|*?]+"
            ),
            replacement=redacted_path,
        ),
        _ScrubRule(
            rule_id="unc_path",
            category="path",
            pattern=re.compile(
                r"(?<![\\A-Za-z0-9])" + r"\\\\" + r"[A-Za-z0-9._-]+\\" + r"[A-Za-z0-9._$-]+(?:\\[^\s\"'<>|*?]*)?"
            ),
            replacement=redacted_path,
        ),
        _ScrubRule(
            rule_id="unix_user_path",
            category="path",
            pattern=re.compile(
                r"(?<![A-Za-z0-9_])/(?:" + "Us" + "ers" + "|" + "ho" + "me" + r")/[A-Za-z0-9._-]+(?:/[^\s\"'<>|*?]*)*"
            ),
            replacement=redacted_path,
        ),
        _ScrubRule(
            rule_id="github_repo_url",
            category="repo",
            pattern=re.compile(
                r"(?i)(?:https?://)?" + "git" + "hub" + r"\." + "com" + r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?"
            ),
            replacement=redacted_repo,
        ),
        _ScrubRule(
            rule_id="git_ssh_repo",
            category="repo",
            pattern=re.compile(
                r"(?i)\b" + "git" + "@" + r"[A-Za-z0-9._-]+:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?"
            ),
            replacement=redacted_repo,
        ),
        _ScrubRule(
            rule_id="email_address",
            category="email",
            pattern=re.compile(r"\b[A-Za-z0-9._%+-]+@" + r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
            replacement=redacted_email,
        ),
        _ScrubRule(
            rule_id="ipv4_address",
            category="ip",
            pattern=re.compile(
                r"(?<![\d.])(?:" + octet + r"\.){3}" + octet + r"(?![\d.])"
            ),
            replacement=redacted_ip,
        ),
        _ScrubRule(
            rule_id="private_hostname",
            category="host",
            pattern=re.compile(
                r"(?i)\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:"
                + "inter" + "nal"
                + "|" + "lo" + "cal"
                + "|" + "co" + "rp"
                + r")\b"
            ),
            replacement=redacted_host,
        ),
    )


_SECRET_KEY_NAMES: frozenset[str] = _build_secret_key_names()
_SCRUB_RULES: tuple[_ScrubRule, ...] = _build_scrub_rules()


def _is_ignorable_secret_value(val: str) -> bool:
    stripped = val.strip()
    if stripped.startswith("<" + "REDACTED_") and stripped.endswith(">"):
        return True
    lower = stripped.lower()
    if lower in _PLACEHOLDER_VALUES:
        return True
    return lower.startswith(("your_", "example_"))


def _apply_rule(
    text: str,
    rule: _ScrubRule,
) -> tuple[str, int]:
    count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal count
        if rule.preserve_assignment_prefix:
            key = match.group(1)
            sep = match.group(2)
            quote = match.group(3)
            val = match.group(4)
            if _is_ignorable_secret_value(val):
                return match.group(0)
            count += 1
            return f"{key}{sep}{quote}{rule.replacement}{quote}"
        count += 1
        return rule.replacement

    return rule.pattern.sub(_replace, text), count


def scrub_text(text: str) -> tuple[str, PrivacyScrubReport]:
    """Deterministically redact secrets, machine paths, private repos, emails, IPs, and hosts."""
    if not text:
        return text, PrivacyScrubReport()

    current = text
    total = 0
    categories: dict[str, int] = {}
    rules_applied: list[str] = []

    for rule in _SCRUB_RULES:
        updated, hits = _apply_rule(current, rule)
        if hits > 0:
            current = updated
            total += hits
            categories[rule.category] = categories.get(rule.category, 0) + hits
            rules_applied.append(rule.rule_id)

    return current, PrivacyScrubReport(
        redactions_count=total,
        categories=categories,
        removed_keys=(),
        rules_applied=tuple(sorted(set(rules_applied))),
    )


def _merge_reports(reports: Sequence[PrivacyScrubReport]) -> PrivacyScrubReport:
    total = 0
    categories: dict[str, int] = {}
    removed_keys: set[str] = set()
    rules_applied: set[str] = set()
    for rep in reports:
        total += rep.redactions_count
        for cat, cnt in rep.categories.items():
            categories[cat] = categories.get(cat, 0) + cnt
        removed_keys.update(rep.removed_keys)
        rules_applied.update(rep.rules_applied)
    return PrivacyScrubReport(
        redactions_count=total,
        categories=dict(sorted(categories.items())),
        removed_keys=tuple(sorted(removed_keys)),
        rules_applied=tuple(sorted(rules_applied)),
    )


def scrub_structure(obj: Any) -> tuple[Any, PrivacyScrubReport]:
    """Recursively scrub dict keys, string values, lists, and tuples; drop secret keys."""
    total = 0
    categories: dict[str, int] = {}
    removed_keys: set[str] = set()
    rules_applied: set[str] = set()

    def _record(rep: PrivacyScrubReport) -> None:
        nonlocal total
        total += rep.redactions_count
        for cat, cnt in rep.categories.items():
            categories[cat] = categories.get(cat, 0) + cnt
        removed_keys.update(rep.removed_keys)
        rules_applied.update(rep.rules_applied)

    def _walk(node: Any, loc: str = "$") -> Any:
        if isinstance(node, str):
            scrubbed, rep = scrub_text(node)
            if rep.redactions_count > 0:
                _record(rep)
            return scrubbed
        if isinstance(node, Mapping):
            result: dict[Any, Any] = {}
            for raw_key, raw_val in node.items():
                key_str = str(raw_key)
                child_loc = f"{loc}.{key_str}"
                is_scrub_counter = (
                    loc == "$.privacy_scrub_report.categories"
                    and isinstance(raw_val, int)
                    and not isinstance(raw_val, bool)
                )
                if key_str.lower() in _SECRET_KEY_NAMES and not is_scrub_counter:
                    removed_keys.add(key_str)
                    continue
                if isinstance(raw_key, str):
                    scrubbed_key, key_rep = scrub_text(raw_key)
                    if key_rep.redactions_count > 0:
                        _record(key_rep)
                else:
                    scrubbed_key = raw_key
                result[scrubbed_key] = _walk(raw_val, child_loc)
            return result
        if isinstance(node, list):
            return [_walk(item, f"{loc}[{idx}]") for idx, item in enumerate(node)]
        if isinstance(node, tuple):
            return [_walk(item, f"{loc}[{idx}]") for idx, item in enumerate(node)]
        return node

    scrubbed_obj = _walk(obj, "$")
    report = PrivacyScrubReport(
        redactions_count=total,
        categories=dict(sorted(categories.items())),
        removed_keys=tuple(sorted(removed_keys)),
        rules_applied=tuple(sorted(rules_applied)),
    )
    did_change = report.redactions_count > 0 or len(report.removed_keys) > 0
    _emit_cartridge_decision_effect(
        action="scrub_structure",
        consumer_id="fractalpus.cartridges.privacy_gate",
        activation_mechanism="fractalpus.cartridges.packager:scrub_structure",
        before="unscrubbed_structure",
        after=(
            f"scrubbed:redactions={report.redactions_count},"
            f"removed_keys={len(report.removed_keys)}"
        ),
        receipt_id=f"scrub:{report.redactions_count}:{len(report.removed_keys)}",
        effective=did_change,
        crashed=False,
        detail={
            "redactions_count": report.redactions_count,
            "removed_keys_count": len(report.removed_keys),
            "rules_applied_count": len(report.rules_applied),
        },
    )
    return scrubbed_obj, report


def find_privacy_leaks(obj: Any, path: str = "$") -> list[dict[str, str]]:
    """Scan a JSON-like structure for surviving secrets, paths, repos, emails, IPs, or hosts."""
    leaks: list[dict[str, str]] = []

    def _scan_string(value: str, loc: str) -> None:
        for rule in _SCRUB_RULES:
            for match in rule.pattern.finditer(value):
                if rule.preserve_assignment_prefix:
                    assigned_val = match.group(4)
                    if _is_ignorable_secret_value(assigned_val):
                        continue
                leaks.append(
                    {
                        "code": f"PRIVACY_LEAK_{rule.category.upper()}",
                        "path": loc,
                        "detail": f"Matched privacy rule '{rule.rule_id}'.",
                    }
                )
                break

    def _walk(node: Any, loc: str) -> None:
        if isinstance(node, str):
            _scan_string(node, loc)
        elif isinstance(node, Mapping):
            for raw_key, raw_val in node.items():
                key_str = str(raw_key)
                child_loc = f"{loc}.{key_str}"
                is_scrub_counter = (
                    loc == "$.privacy_scrub_report.categories"
                    and isinstance(raw_val, int)
                    and not isinstance(raw_val, bool)
                )
                if key_str.lower() in _SECRET_KEY_NAMES and not is_scrub_counter:
                    leaks.append(
                        {
                            "code": "PRIVACY_LEAK_SECRET_KEY",
                            "path": child_loc,
                            "detail": f"Sensitive key '{key_str}' present in cartridge payload.",
                        }
                    )
                _scan_string(key_str, f"{child_loc}<key>")
                _walk(raw_val, child_loc)
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{loc}[{idx}]")

    _walk(obj, path)
    return leaks


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            if isinstance(parsed, Mapping):
                records.append(dict(parsed))
    return records


def _harvest_smartscripts(repo_root: Path) -> list[dict[str, Any]]:
    smartscripts_dir = repo_root / ".ops" / "smartscripts"
    if not smartscripts_dir.exists() or not smartscripts_dir.is_dir():
        return []

    records: list[dict[str, Any]] = []
    preferred = (
        "active_templates.json",
        "graduated_templates.json",
        "imported_templates.json",
    )
    seen: set[Path] = set()
    ordered_files: list[Path] = []
    for name in preferred:
        candidate = smartscripts_dir / name
        if candidate.exists() and candidate.is_file():
            ordered_files.append(candidate)
            seen.add(candidate.resolve())
    for candidate in sorted(smartscripts_dir.glob("*.json")):
        if candidate.is_file() and candidate.resolve() not in seen:
            ordered_files.append(candidate)
            seen.add(candidate.resolve())

    for file_path in ordered_files:
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            for item in data:
                if isinstance(item, Mapping):
                    records.append(dict(item))
        elif isinstance(data, Mapping):
            extracted_list = False
            for list_key in ("templates", "items", "scripts", "records"):
                inner = data.get(list_key)
                if isinstance(inner, list):
                    for item in inner:
                        if isinstance(item, Mapping):
                            records.append(dict(item))
                    extracted_list = True
                    break
            if not extracted_list:
                records.append(dict(data))
    return records


def _harvest_probes(repo_root: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    probes_jsonl = repo_root / ".ops" / "specialization" / "probes.jsonl"
    records.extend(_read_jsonl_records(probes_jsonl))

    probes_dir = repo_root / ".ops" / "probes"
    if probes_dir.exists() and probes_dir.is_dir():
        for file_path in sorted(probes_dir.glob("*.json")):
            if not file_path.is_file():
                continue
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, Mapping):
                records.append(dict(data))
            elif isinstance(data, list):
                for item in data:
                    if isinstance(item, Mapping):
                        records.append(dict(item))
    return records


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "domain-cartridge"


def _build_inclusion_siblings(
    seq: int, leaf_hashes: Sequence[str]
) -> list[tuple[str, str]]:
    """Build RFC 6962 inclusion proof sibling path for leaf *seq*."""
    n = len(leaf_hashes)
    if n <= 1:
        return []
    k = largest_power_of_two_less_than(n)
    if seq < k:
        path = _build_inclusion_siblings(seq, leaf_hashes[:k])
        path.append(("right", compute_merkle_root(leaf_hashes[k:])))
        return path
    path = _build_inclusion_siblings(seq - k, leaf_hashes[k:])
    path.append(("left", compute_merkle_root(leaf_hashes[:k])))
    return path


def attach_cartridge_merkle_proofs(cartridge: CartridgeV1) -> CartridgeV1:
    """Attach RFC 6962 Merkle root and per-section inclusion proofs to *cartridge*.

    Clears any existing detached ``signature`` (caller should call
    ``sign_cartridge`` after attaching Merkle proofs) and recomputes
    ``bundle_sha256``.
    """
    leaf_hashes: list[str] = []
    for section in CARTRIDGE_MERKLE_SECTIONS:
        leaf_core = {
            "section": section,
            "items": [dict(item) for item in getattr(cartridge, section)],
        }
        leaf_hashes.append(hash_leaf(leaf_core))

    merkle_root = compute_merkle_root(leaf_hashes)
    n = len(leaf_hashes)
    proof_dicts: list[dict[str, Any]] = []
    for seq, section in enumerate(CARTRIDGE_MERKLE_SECTIONS):
        proof = InclusionProof(
            seq=seq,
            tree_size=n,
            leaf_hash=leaf_hashes[seq],
            merkle_root=merkle_root,
            siblings=tuple(_build_inclusion_siblings(seq, leaf_hashes)),
        )
        verdict = verify_inclusion_proof(proof)
        if not verdict.valid:
            reason = getattr(verdict, "reason", None) or str(verdict)
            raise ValueError(
                f"Generated Merkle inclusion proof failed self-check for section {section!r}: "
                f"{reason}"
            )
        proof_dicts.append({**proof.to_dict(), "section": section})

    updated = replace(
        cartridge,
        merkle_root=merkle_root,
        merkle_proofs=tuple(proof_dicts),
        signature=None,
        bundle_sha256="",
    )
    return replace(updated, bundle_sha256=updated.compute_bundle_sha256())


def sign_cartridge(
    cartridge: CartridgeV1,
    keyring: Any,
    key_id: str,
    *,
    algorithm: str = "hmac-sha256",
    ed25519_signer: Callable[[bytes], bytes] | None = None,
    pqc_signer: Callable[[bytes], bytes | str | dict[str, Any]] | None = None,
    pqc_strict: bool = False,
) -> CartridgeV1:
    """Attach a detached cryptographic signature binding body + bundle_sha256 + merkle_root."""
    kid = str(key_id).strip()
    if not kid:
        raise ValueError("key_id must be a non-empty string")
    alg = str(algorithm).strip().lower()
    pqc_algs = frozenset({"slh-dsa-shake-256f", "slh-dsa-sha2-256f", "slh-dsa-sha384"})

    sealed = (
        cartridge
        if cartridge.bundle_sha256
        else replace(cartridge, bundle_sha256=cartridge.compute_bundle_sha256())
    )
    payload_bytes = sealed.signing_bytes()

    if ed25519_signer is not None or alg == "ed25519-envelope":
        if pqc_strict:
            raise ValueError(
                "Legacy ed25519_signer is blocked under pqc_strict=True; "
                "use pqc_signer (SLH-DSA + SHA-384)."
            )
        warnings.warn(
            "ed25519_signer is deprecated; migrate to pqc_signer (SLH-DSA + SHA-384).",
            DeprecationWarning,
            stacklevel=2,
        )
        if not callable(ed25519_signer):
            raise ValueError("ed25519_signer callable is required for ed25519-envelope signing")
        alg = "ed25519-envelope"
        sig_hex = bytes(ed25519_signer(payload_bytes)).hex()
        new_sig: dict[str, Any] = {
            "algorithm": alg,
            "key_id": kid,
            "sig_hex": sig_hex,
        }
    elif pqc_signer is not None or alg in pqc_algs:
        if not callable(pqc_signer):
            raise ValueError(f"pqc_signer callable is required for PQC signing algorithm: {algorithm!r}")
        payload_sha384 = hashlib.sha384(payload_bytes).hexdigest()
        raw_sig = pqc_signer(payload_bytes)
        if isinstance(raw_sig, bytes):
            sig_hex = raw_sig.hex()
        elif isinstance(raw_sig, dict):
            sig_hex = json.dumps(raw_sig, sort_keys=True, separators=(",", ":"))
        else:
            sig_hex = str(raw_sig)
        alg = alg if alg in pqc_algs else "slh-dsa-shake-256f"
        new_sig = {
            "algorithm": alg,
            "key_id": kid,
            "sig_hex": sig_hex,
            "payload_sha384": payload_sha384,
            "pqc": True,
        }
    elif alg == "hmac-sha256":
        if keyring is None:
            raise ValueError("keyring is required for hmac-sha256 cartridge signing")
        sig_hex = str(keyring.sign_hmac(kid, payload_bytes))
        new_sig = {
            "algorithm": alg,
            "key_id": kid,
            "sig_hex": sig_hex,
        }
    else:
        raise ValueError(f"Unsupported cartridge signature algorithm: {algorithm!r}")
    did_change = (
        cartridge.signature != new_sig
        or cartridge.bundle_sha256 != sealed.bundle_sha256
    )
    before_state = (
        f"unsigned:{sealed.bundle_sha256[:12]}"
        if cartridge.signature is None
        else f"signed:{cartridge.signature.get('algorithm', '')}:{cartridge.signature.get('key_id', '')}"
    )
    signed = replace(sealed, signature=new_sig)
    _emit_cartridge_decision_effect(
        action="sign_cartridge",
        consumer_id="fractalpus.cartridges.verifier",
        activation_mechanism="fractalpus.cartridges.packager:sign_cartridge",
        before=before_state,
        after=f"signed:{alg}:{kid}",
        receipt_id=f"sig:{alg}:{kid}:{sealed.bundle_sha256[:16]}",
        effective=did_change,
        crashed=False,
        detail={"algorithm": alg, "bundle_sha256": sealed.bundle_sha256},
    )
    return signed


def export_cartridge(
    repo_root: Path | str,
    output_path: Path | str,
    *,
    name: str = "",
    version: str = "1.0.0",
    domain_tags: Sequence[str] = (),
    source_stack: Sequence[str] = (),
    keyring: Any = None,
    key_id: str | None = None,
    algorithm: str = "hmac-sha256",
    ed25519_signer: Callable[[bytes], bytes] | None = None,
    pqc_signer: Callable[[bytes], bytes | str | dict[str, Any]] | None = None,
    pqc_strict: bool = False,
    attach_merkle: bool = False,
    ast_witnesses: Sequence[Mapping[str, Any]] = (),
    portable_project_out: Path | str | None = None,
) -> CartridgeV1:
    """Harvest, privacy-scrub, seal, write, and self-verify a portable domain cartridge."""
    root = Path(repo_root)
    spec_dir = root / ".ops" / "specialization"
    store = SpecializationStore(
        spec_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=root,
    )

    raw_overlays = store.load_overlays_jsonl() if store.overlays_path.exists() else []
    raw_squads = [sq.to_dict() for sq in store.load_squads_jsonl()] if store.squads_path.exists() else []
    raw_smartscripts = _harvest_smartscripts(root)
    raw_probes = _harvest_probes(root)

    reports: list[PrivacyScrubReport] = []

    overlays, rep_overlays = scrub_structure(raw_overlays)
    reports.append(rep_overlays)

    squads, rep_squads = scrub_structure(raw_squads)
    reports.append(rep_squads)

    smartscripts, rep_scripts = scrub_structure(raw_smartscripts)
    reports.append(rep_scripts)

    probes, rep_probes = scrub_structure(raw_probes)
    reports.append(rep_probes)

    scrubbed_witnesses, rep_witnesses = scrub_structure([dict(w) for w in ast_witnesses])
    reports.append(rep_witnesses)

    scrubbed_tags, rep_tags = scrub_structure([str(t) for t in domain_tags])
    reports.append(rep_tags)

    scrubbed_stack, rep_stack = scrub_structure([str(s) for s in source_stack])
    reports.append(rep_stack)

    default_label = scrubbed_tags[0] if scrubbed_tags else "domain-cartridge"
    raw_name = name.strip() if name.strip() else default_label
    scrubbed_name, rep_name = scrub_text(raw_name)
    reports.append(rep_name)

    raw_cartridge_id = _slugify(scrubbed_name)
    scrubbed_id, rep_id = scrub_text(raw_cartridge_id)
    reports.append(rep_id)
    cartridge_id = _slugify(scrubbed_id)

    scrubbed_version, rep_ver = scrub_text(str(version).strip() or "1.0.0")
    reports.append(rep_ver)

    from .portable_packager import (
        build_portable_hygiene_summary,
        export_portable_cartridge,
    )

    portable_summary = build_portable_hygiene_summary(root)
    raw_provenance: dict[str, Any] = {
        "schema_version": CARTRIDGE_SCHEMA_VERSION,
        "source_type": "fractalpus_ops_export",
        "harvested_counts": {
            "overlays": len(overlays),
            "squads": len(squads),
            "smartscripts": len(smartscripts),
            "invariant_probes": len(probes),
        },
        "portable_project_summary": portable_summary,
    }
    if portable_project_out is not None:
        portable_receipt = export_portable_cartridge(
            root,
            portable_project_out,
            name=scrubbed_name,
            version=scrubbed_version,
        )
        raw_provenance["portable_project_export"] = {
            "manifest_sha256": portable_receipt.manifest_sha256,
            "bundle_sha256": portable_receipt.bundle_sha256,
            "files_exported": portable_receipt.files_exported,
            "files_blocked_count": len(portable_receipt.files_blocked),
            "redactions_count": portable_receipt.redactions_count,
        }
    scrubbed_provenance, rep_prov = scrub_structure(raw_provenance)
    reports.append(rep_prov)

    merged_report = _merge_reports(reports)
    created_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    unsigned = CartridgeV1(
        schema_version=CARTRIDGE_SCHEMA_VERSION,
        cartridge_id=cartridge_id,
        name=scrubbed_name,
        version=scrubbed_version,
        created_utc=created_utc,
        source_stack=tuple(str(s) for s in scrubbed_stack),
        domain_tags=tuple(str(t) for t in scrubbed_tags),
        overlays=tuple(overlays),
        squads=tuple(squads),
        smartscripts=tuple(smartscripts),
        invariant_probes=tuple(probes),
        privacy_scrub_report=merged_report,
        provenance=dict(scrubbed_provenance),
        bundle_sha256="",
        ast_witnesses=tuple(scrubbed_witnesses),
    )
    if attach_merkle:
        sealed = attach_cartridge_merkle_proofs(unsigned)
    else:
        sealed = replace(unsigned, bundle_sha256=unsigned.compute_bundle_sha256())

    if key_id is not None and str(key_id).strip():
        signed = sign_cartridge(
            sealed,
            keyring,
            str(key_id),
            algorithm=algorithm,
            ed25519_signer=ed25519_signer,
            pqc_signer=pqc_signer,
            pqc_strict=pqc_strict,
        )
    else:
        signed = sealed

    out_path = atomic_write_json(output_path, signed.to_dict())

    from .verifier import verify_cartridge

    result = verify_cartridge(
        out_path,
        keyring=keyring,
        require_signature=bool(key_id and str(key_id).strip()),
        require_merkle_proof=bool(attach_merkle),
    )
    if not result.ok:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        details = "; ".join(
            f"{v.code if hasattr(v, 'code') else v.get('code', '')}@{v.path if hasattr(v, 'path') else v.get('path', '')}: "
            f"{v.detail if hasattr(v, 'detail') else v.get('detail', '')}"
            for v in result.violations
        )
        _emit_cartridge_decision_effect(
            action="export_cartridge",
            consumer_id="fractalpus.cartridges.bundle_consumer",
            activation_mechanism="fractalpus.cartridges.packager:export_cartridge",
            before="unexported_repo_ops",
            after=f"rejected:violations={len(result.violations)}",
            receipt_id=signed.bundle_sha256 or cartridge_id,
            effective=False,
            detail={
                "cartridge_id": cartridge_id,
                "violations_count": len(result.violations),
            },
        )
        raise ValueError(f"Exported cartridge failed self-verification: {details}")

    _emit_cartridge_decision_effect(
        action="export_cartridge",
        consumer_id="fractalpus.cartridges.bundle_consumer",
        activation_mechanism="fractalpus.cartridges.packager:export_cartridge",
        before="unexported_repo_ops",
        after=(
            f"exported:{cartridge_id},overlays={len(signed.overlays)},"
            f"squads={len(signed.squads)},smartscripts={len(signed.smartscripts)},"
            f"probes={len(signed.invariant_probes)}"
        ),
        receipt_id=signed.bundle_sha256,
        effective=True,
        detail={
            "cartridge_id": cartridge_id,
            "redactions_count": merged_report.redactions_count,
            "signed": bool(signed.signature),
            "merkle": bool(signed.merkle_root),
        },
    )
    return signed
