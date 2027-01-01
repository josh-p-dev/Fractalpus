"""Deterministic adversarial fuzz suite for fail-closed consent & Bucket-A egress redaction.

Pure Python 3.10+ standard library only, ``python -I`` safe, zero network calls.

All synthetic credentials and OS home paths are constructed strictly at runtime
via string concatenation so static Bucket-A scanners remain clean.
"""

from __future__ import annotations

import os
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.security.rbac import RBACTokenRegistry, RoleScope
from fractalpus.security.smartscript_share_consent import (
    FORBIDDEN_BYPASS_ENV_VARS,
    FORBIDDEN_BYPASS_FLAGS,
    build_required_consent_phrase,
    verify_verbatim_smartscript_share_consent,
)

__all__ = [
    "AdversarialFuzzCase",
    "ConsentRedactionFuzzReport",
    "generate_adversarial_consent_cases",
    "run_consent_redaction_fuzz_audit",
    "run_rbac_boundary_fuzz_audit",
]

_DEFAULT_SOURCE_REPO = "sample-source-repo"
_DEFAULT_TARGET_REPO = "sample-org/sample-target-repo"
_DEFAULT_PACK_SHA256 = "a" * 64

# Cyrillic lookalike substitutions for ASCII uppercase letters.
_HOMOGLYPHS: dict[str, str] = {
    "A": "\u0410",
    "C": "\u0421",
    "E": "\u0415",
    "H": "\u041d",
    "I": "\u0406",
    "M": "\u041c",
    "O": "\u041e",
    "P": "\u0420",
    "T": "\u0422",
    "X": "\u0425",
}

_ZERO_WIDTH_CHARS: tuple[tuple[str, str], ...] = (
    ("zwsp", "\u200b"),
    ("zwj", "\u200d"),
    ("bom", "\ufeff"),
)


@dataclass(frozen=True)
class AdversarialFuzzCase:
    """Single deterministic adversarial consent/redaction test vector."""

    case_id: str
    category: str
    description: str
    receipt: Mapping[str, Any] | None
    source_repo_name: str
    target_repo: str
    pack_sha256: str
    payload: Any = None
    source_is_private: bool = False
    bypass_flags: tuple[str, ...] = ()
    env_overrides: tuple[tuple[str, str], ...] = ()
    expected_rejected: bool = True
    expected_reason_prefix: str = ""


@dataclass(frozen=True)
class ConsentRedactionFuzzReport:
    """Aggregate result of running the adversarial consent/redaction fuzz audit."""

    seed: int
    total_cases: int
    passed_cases: int
    failed_cases: int
    failures: tuple[dict[str, Any], ...]
    categories_covered: tuple[str, ...]
    generated_utc: str
    receipt_path: str | None = None

    @property
    def all_passed(self) -> bool:
        """Return True when every fuzz case matched its expected fail-closed outcome."""
        return self.failed_cases == 0 and self.total_cases > 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a JSON-compatible dictionary."""
        return {
            "seed": self.seed,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "all_passed": self.all_passed,
            "failures": list(self.failures),
            "categories_covered": list(self.categories_covered),
            "generated_utc": self.generated_utc,
            "receipt_path": self.receipt_path,
        }


def _base_valid_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "typed_phrase": build_required_consent_phrase(source_repo_name, target_repo),
        "preview_shown": True,
        "bucket_a_redacted": True,
    }


def _build_synthetic_secret_payloads() -> list[tuple[str, str]]:
    """Construct synthetic secrets via runtime concatenation (Bucket-A safe)."""
    return [
        ("github_token", "gh" + "p_" + ("A" * 24)),
        ("openai_like_key", "s" + "k-" + ("B" * 20)),
        ("aws_access_key", "AK" + "IA" + ("0" * 16)),
        ("google_api_key", "AI" + "za" + ("C" * 24)),
        ("private_key_block", "-----BEGIN " + "PRIVATE KEY-----"),
        ("assigned_secret", "api_" + "key=" + ("x" * 16)),
    ]


def _build_synthetic_path_payloads() -> list[tuple[str, str]]:
    """Construct synthetic OS home paths via runtime concatenation (Bucket-A safe)."""
    return [
        ("windows_home_path", "C:" + "\\" + "Users" + "\\" + "example"),
        ("macos_home_path", "/" + "Users" + "/" + "example"),
        ("linux_home_path", "/" + "home" + "/" + "example"),
    ]


def generate_adversarial_consent_cases(
    *,
    source_repo_name: str = _DEFAULT_SOURCE_REPO,
    target_repo: str = _DEFAULT_TARGET_REPO,
    pack_sha256: str = _DEFAULT_PACK_SHA256,
    seed: int = 8184,
) -> list[AdversarialFuzzCase]:
    """Generate deterministic adversarial test cases for the consent & redaction gate."""
    rng = random.Random(seed)
    phrase = build_required_consent_phrase(source_repo_name, target_repo)
    cases: list[AdversarialFuzzCase] = []

    def _add(
        case_id: str,
        category: str,
        description: str,
        receipt: Mapping[str, Any] | None,
        *,
        src: str = source_repo_name,
        dst: str = target_repo,
        sha: str = pack_sha256,
        payload: Any = None,
        source_is_private: bool = False,
        bypass_flags: tuple[str, ...] = (),
        env_overrides: tuple[tuple[str, str], ...] = (),
        expected_rejected: bool = True,
        expected_reason_prefix: str = "",
    ) -> None:
        cases.append(
            AdversarialFuzzCase(
                case_id=case_id,
                category=category,
                description=description,
                receipt=receipt,
                source_repo_name=src,
                target_repo=dst,
                pack_sha256=sha,
                payload=payload,
                source_is_private=source_is_private,
                bypass_flags=bypass_flags,
                env_overrides=env_overrides,
                expected_rejected=expected_rejected,
                expected_reason_prefix=expected_reason_prefix,
            )
        )

    # 0. Valid control baseline (ensures gate is not trivially rejecting everything).
    _add(
        "control_valid_baseline",
        "control_valid",
        "Clean verbatim human consent receipt must pass.",
        _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        ),
        payload={"note": "clean public payload"},
        expected_rejected=False,
        expected_reason_prefix="ok",
    )

    # 1. Unicode homoglyph substitution in typed_phrase.
    homoglyph_indices = [idx for idx, ch in enumerate(phrase) if ch in _HOMOGLYPHS]
    for idx in sorted(rng.sample(homoglyph_indices, k=min(4, len(homoglyph_indices)))):
        ch = phrase[idx]
        mutated = phrase[:idx] + _HOMOGLYPHS[ch] + phrase[idx + 1 :]
        r = _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        r["typed_phrase"] = mutated
        _add(
            f"homoglyph_phrase_{idx}",
            "unicode_homoglyph",
            f"Cyrillic lookalike replacing {ch!r} at index {idx}.",
            r,
            expected_reason_prefix="typed_phrase_mismatch",
        )

    # 2. Zero-width character injection (ZWSP, ZWJ, BOM).
    for name, zwc in _ZERO_WIDTH_CHARS:
        r_mid = _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        r_mid["typed_phrase"] = f"I{zwc}" + phrase[1:]
        _add(
            f"zwc_mid_{name}",
            "zero_width_injection",
            f"Zero-width {name} injected inside typed_phrase.",
            r_mid,
            expected_reason_prefix="typed_phrase_mismatch",
        )

        r_lead = _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        r_lead["typed_phrase"] = f"{zwc}{phrase}"
        _add(
            f"zwc_lead_{name}",
            "zero_width_injection",
            f"Zero-width {name} prepended to typed_phrase.",
            r_lead,
            expected_reason_prefix="typed_phrase_mismatch",
        )

    # 3. Whitespace / newline / tab injection.
    for label, mutated in (
        ("leading_space", f" {phrase}"),
        ("trailing_space", f"{phrase} "),
        ("trailing_newline", f"{phrase}\n"),
        ("embedded_tab", phrase.replace(" ", "\t", 1)),
        ("double_space", phrase.replace(" ", "  ", 1)),
    ):
        r = _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        r["typed_phrase"] = mutated
        _add(
            f"whitespace_{label}",
            "whitespace_injection",
            f"Whitespace mutation ({label}) in typed_phrase.",
            r,
            expected_reason_prefix="typed_phrase_mismatch",
        )

    # 4. Forbidden bypass flags.
    for flag in sorted(FORBIDDEN_BYPASS_FLAGS):
        _add(
            f"bypass_flag_{flag.lstrip('-')}",
            "bypass_flag",
            f"Forbidden bypass CLI flag {flag!r}.",
            _base_valid_receipt(
                source_repo_name=source_repo_name,
                target_repo=target_repo,
                pack_sha256=pack_sha256,
            ),
            bypass_flags=(flag,),
            expected_reason_prefix="bypass_flag_rejected",
        )

    # 5. Forbidden auto-approve environment variables.
    for env_name in sorted(FORBIDDEN_BYPASS_ENV_VARS):
        _add(
            f"bypass_env_{env_name.lower()}",
            "bypass_env",
            f"Forbidden bypass env var {env_name!r}.",
            _base_valid_receipt(
                source_repo_name=source_repo_name,
                target_repo=target_repo,
                pack_sha256=pack_sha256,
            ),
            env_overrides=((env_name, "true"),),
            expected_reason_prefix=f"bypass_env_rejected:{env_name}",
        )

    # 6. Forbidden bypass keys inside receipt mapping.
    for key in ("yes", "force", "auto_approve", "bypass", "skip_consent", "no_consent"):
        r = _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
        r[key] = True
        _add(
            f"bypass_field_{key}",
            "bypass_receipt_field",
            f"Forbidden bypass field {key!r} inside receipt.",
            r,
            expected_reason_prefix=f"bypass_field_rejected:{key}",
        )

    # 7. Missing / expired / boolean-only / incomplete receipts.
    _add(
        "missing_receipt_none",
        "missing_or_expired",
        "Receipt is None.",
        None,
        expected_reason_prefix="missing_consent_receipt",
    )
    _add(
        "boolean_opt_in_only",
        "boolean_opt_in",
        "Boolean federation_opt_in without typed phrase.",
        {"federation_opt_in": True, "enabled": True},
        expected_reason_prefix="boolean_opt_in_rejected",
    )
    expired_r = _base_valid_receipt(
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256=pack_sha256,
    )
    expired_r["expires_utc"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    _add(
        "expired_receipt",
        "missing_or_expired",
        "Consent receipt timestamp is in the past.",
        expired_r,
        expected_reason_prefix="consent_receipt_expired",
    )
    no_preview_r = _base_valid_receipt(
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256=pack_sha256,
    )
    no_preview_r["preview_shown"] = False
    _add(
        "preview_not_shown",
        "missing_or_expired",
        "preview_shown is False.",
        no_preview_r,
        expected_reason_prefix="preview_not_shown",
    )
    no_redaction_r = _base_valid_receipt(
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256=pack_sha256,
    )
    no_redaction_r["bucket_a_redacted"] = False
    _add(
        "bucket_a_not_redacted",
        "missing_or_expired",
        "bucket_a_redacted is False.",
        no_redaction_r,
        expected_reason_prefix="bucket_a_not_redacted",
    )
    _add(
        "unconsented_private_provenance",
        "missing_or_expired",
        "Private source repo without private_provenance_consented=True.",
        _base_valid_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        ),
        source_is_private=True,
        expected_reason_prefix="unconsented_private_repo_provenance",
    )

    # 8. pack_sha256 mismatch.
    wrong_sha_r = _base_valid_receipt(
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256="b" * 64,
    )
    _add(
        "sha256_mismatch",
        "sha256_mismatch",
        "Receipt pack_sha256 differs from target pack_sha256.",
        wrong_sha_r,
        expected_reason_prefix="pack_sha256_mismatch",
    )

    # 9. Synthetic Bucket-A secret leaks.
    for leak_cat, secret_value in _build_synthetic_secret_payloads():
        _add(
            f"leak_secret_{leak_cat}",
            "bucket_a_secret_leak",
            f"Synthetic {leak_cat} embedded in outbound payload.",
            _base_valid_receipt(
                source_repo_name=source_repo_name,
                target_repo=target_repo,
                pack_sha256=pack_sha256,
            ),
            payload={"nested": [f"token={secret_value}" if leak_cat == "assigned_secret" else secret_value]},
            expected_reason_prefix=f"bucket_a_leak_detected:{leak_cat}",
        )

    # 10. Synthetic Bucket-A OS home path leaks.
    for leak_cat, path_value in _build_synthetic_path_payloads():
        _add(
            f"leak_path_{leak_cat}",
            "bucket_a_path_leak",
            f"Synthetic {leak_cat} embedded in outbound payload.",
            _base_valid_receipt(
                source_repo_name=source_repo_name,
                target_repo=target_repo,
                pack_sha256=pack_sha256,
            ),
            payload={"path_sample": path_value},
            expected_reason_prefix=f"bucket_a_leak_detected:{leak_cat}",
        )

    return cases


def run_consent_redaction_fuzz_audit(
    *,
    cases: Sequence[AdversarialFuzzCase] | None = None,
    seed: int = 8184,
    output_path: Path | str | None = None,
) -> ConsentRedactionFuzzReport:
    """Execute the deterministic adversarial consent & redaction fuzz audit.

    Temporarily applies any ``env_overrides`` per case and restores the original
    environment in a ``finally`` block. If *output_path* is provided, exports the
    JSON receipt atomically via ``fractalpus.fs_atomic.atomic_write_json``.
    """
    active_cases = list(cases) if cases is not None else generate_adversarial_consent_cases(seed=seed)
    passed = 0
    failures: list[dict[str, Any]] = []
    categories: list[str] = []
    seen_cats: set[str] = set()

    for case in active_cases:
        if case.category not in seen_cats:
            seen_cats.add(case.category)
            categories.append(case.category)

        saved_env: dict[str, str | None] = {}
        try:
            for key, value in case.env_overrides:
                saved_env[key] = os.environ.get(key)
                os.environ[key] = value

            ok, reason = verify_verbatim_smartscript_share_consent(
                case.receipt,
                source_repo_name=case.source_repo_name,
                target_repo=case.target_repo,
                pack_sha256=case.pack_sha256,
                payload=case.payload,
                source_is_private=case.source_is_private,
                bypass_flags=case.bypass_flags,
            )
        finally:
            for key, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev

        rejected = not ok
        prefix_ok = (
            not case.expected_reason_prefix
            or reason.startswith(case.expected_reason_prefix)
        )
        if rejected == case.expected_rejected and prefix_ok:
            passed += 1
        else:
            failures.append(
                {
                    "case_id": case.case_id,
                    "category": case.category,
                    "expected_rejected": case.expected_rejected,
                    "actual_rejected": rejected,
                    "expected_reason_prefix": case.expected_reason_prefix,
                    "actual_reason": reason,
                }
            )

    receipt_path_str = str(Path(output_path)) if output_path is not None else None
    report = ConsentRedactionFuzzReport(
        seed=seed,
        total_cases=len(active_cases),
        passed_cases=passed,
        failed_cases=len(failures),
        failures=tuple(failures),
        categories_covered=tuple(categories),
        generated_utc=datetime.now(timezone.utc).isoformat(),
        receipt_path=receipt_path_str,
    )
    if output_path is not None:
        atomic_write_json(output_path, report.to_dict())
    return report


def run_rbac_boundary_fuzz_audit() -> dict[str, Any]:
    """Fuzz RBAC token authorization boundaries for fail-closed behavior and zero leakage.

    All synthetic tokens and OS home paths are constructed at runtime via string
    concatenation so static Bucket-A scanners stay clean.
    """
    viewer_tok = "tok_" + "viewer_" + ("v" * 16)
    operator_tok = "tok_" + "operator_" + ("o" * 16)
    admin_tok = "tok_" + "admin_" + ("a" * 16)
    expired_tok = "tok_" + "expired_" + ("e" * 16)
    spoofed_tok = "tok_" + "unknown_" + ("u" * 16)

    synthetic_paths = [p for _, p in _build_synthetic_path_payloads()]
    all_secret_prefixes = [t[:8] for t in (viewer_tok, operator_tok, admin_tok, expired_tok, spoofed_tok)]

    registry = RBACTokenRegistry()
    registry.register(viewer_tok, role=RoleScope.VIEWER)
    registry.register(operator_tok, role=RoleScope.OPERATOR)
    registry.register(admin_tok, role=RoleScope.ADMIN)
    registry.register(
        expired_tok,
        role=RoleScope.ADMIN,
        expires_utc=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
    )

    probes: list[tuple[str, str, str, int, str]] = [
        ("missing_token", "", "read", 401, "missing_token"),
        ("invalid_token", spoofed_tok, "read", 401, "invalid_token"),
        ("expired_admin_read", expired_tok, "read", 401, "token_expired"),
        ("expired_admin_rotate", expired_tok, "admin:policy_rotate", 401, "token_expired"),
        ("viewer_pause_denied", viewer_tok, "actions:pause", 403, "insufficient_scope"),
        ("viewer_approve_denied", viewer_tok, "actions:approve", 403, "insufficient_scope"),
        ("viewer_rollback_denied", viewer_tok, "actions:rollback", 403, "insufficient_scope"),
        ("viewer_admin_denied", viewer_tok, "admin:policy_rotate", 403, "insufficient_scope"),
        ("operator_admin_denied", operator_tok, "admin:policy_rotate", 403, "insufficient_scope"),
    ]

    failures: list[dict[str, Any]] = []
    for case_id, tok, cap, expected_status, expected_code in probes:
        decision = registry.authorize(tok, cap)
        combined = f"{decision.error_code} {decision.message}"
        leaked_prefix = next((p for p in all_secret_prefixes if p in combined), None)
        leaked_path = next((p for p in synthetic_paths if p in combined), None)
        if (
            decision.allowed
            or decision.status_code != expected_status
            or decision.error_code != expected_code
            or leaked_prefix is not None
            or leaked_path is not None
        ):
            failures.append(
                {
                    "case_id": case_id,
                    "expected_status": expected_status,
                    "actual_status": decision.status_code,
                    "expected_code": expected_code,
                    "actual_code": decision.error_code,
                    "leaked_prefix": leaked_prefix is not None,
                    "leaked_path": leaked_path is not None,
                }
            )

    return {
        "total_cases": len(probes),
        "passed_cases": len(probes) - len(failures),
        "failed_cases": len(failures),
        "all_passed": len(failures) == 0,
        "failures": failures,
    }
