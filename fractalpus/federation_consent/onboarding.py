"""One-time onboarding directive builder for local Fractalpus federation consent.

Pure Python 3.10+ stdlib only. Safe under ``python -I``. Zero network calls.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import uuid

from .capsule_guard import CAPSULE_KINDS, validate_proof_carrying_capsule
from .consent_store import (
    load_consent_record,
    mark_onboarding_prompted,
    should_emit_onboarding_prompt,
)
from .federation_gate import ConsentGatedFederation

CAPABILITY_ID = "federation_consent"
ONBOARDING_TAG = "[FEDERATION_CONSENT_ONBOARDING]"
CONSENT_CHOICES: tuple[str, ...] = (
    "Grant for all my local Fractalpus repos",
    "Grant only for selected peer repos",
    "Keep disabled (don't ask again)",
)


@dataclass(frozen=True)
class OnboardingDirective:
    """Result of evaluating whether to present the one-time consent prompt."""

    should_prompt: bool
    consent_state: str
    directive_text: str
    ask_question_payload: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "should_prompt": self.should_prompt,
            "consent_state": self.consent_state,
            "directive_text": self.directive_text,
            "ask_question_payload": self.ask_question_payload,
        }


def _build_question() -> str:
    return (
        "Enable local zero-trust cross-project federation for Fractalpus?\n"
        "What it enables: exchanges <9ms Merkle/SHA-256-verified "
        "ProofCarryingCapsule research packs, reusable $0 SmartScripts, "
        "distilled engineering scars, and #release compatibility alerts "
        "across repos on your machine — with fail-closed secret, API token, "
        "local-username, and private-capture (*.gh-capture.*) blocking.\n"
        "How it helps: compounds engineering intelligence across this project "
        "and your other local repos without manual copy-pasting."
    )


def _build_directive_text(
    trigger: str,
    *,
    sample_capsule_valid: bool | None = None,
) -> str:
    choices_block = "\n".join(
        f"  {idx}. {choice}" for idx, choice in enumerate(CONSENT_CHOICES, start=1)
    )
    supported_kinds = ", ".join(sorted(CAPSULE_KINDS))
    capsule_note = f"- Supported capsule kinds: {supported_kinds}.\n"
    if sample_capsule_valid is False:
        capsule_note += (
            "- Sample ProofCarryingCapsule failed validation and would be rejected "
            "by the fail-closed gate.\n"
        )
    return (
        f"{ONBOARDING_TAG} (trigger={trigger})\n"
        "Ask the user once whether to enable local zero-trust cross-project "
        "federation before sharing anything across repos.\n"
        "\n"
        "What it enables:\n"
        "- Local zero-trust cross-project federation exchanging <9ms "
        "Merkle/SHA-256-verified ProofCarryingCapsule research packs, reusable "
        "$0 SmartScripts, distilled engineering scars, and #release "
        "compatibility alerts across projects on this machine.\n"
        f"{capsule_note}"
        "- Fail-closed blocking prevents secrets, API tokens, local usernames, "
        "and private captures (*.gh-capture.*) from ever leaving a repo.\n"
        "\n"
        "How it benefits this project & your other projects:\n"
        "- Compounds intelligence across every repo you build without manual "
        "copy-pasting.\n"
        "\n"
        "Choices:\n"
        f"{choices_block}\n"
        "\n"
        "Record the user's choice with:\n"
        "- CLI (all local repos):   python -m fractalpus.federation_consent --grant-all\n"
        "- CLI (selected peers):    python -m fractalpus.federation_consent --grant-peers <repo1> <repo2>\n"
        "- CLI (keep disabled):     python -m fractalpus.federation_consent --decline\n"
        "- Python helper:           record_consent_decision(repo_root, consent_state=..., scope=..., allowed_peer_repos=...)"
    )


def evaluate_onboarding_prompt(
    repo_root: str | Path,
    *,
    trigger: str = "SessionStart",
    global_consent_path: str | Path | None = None,
    mark_prompted: bool = True,
    sample_capsule: Mapping[str, Any] | None = None,
) -> OnboardingDirective:
    """Evaluate whether to emit the one-time federation consent onboarding prompt.

    When ``should_prompt`` is ``False``, performs zero filesystem writes.
    When ``should_prompt`` is ``True`` and ``mark_prompted=True``, persists the
    prompted marker strictly inside ``<repo_root>/.ops/``.
    """
    boundary = ConsentGatedFederation().check_consent_boundary(
        repo_root,
        global_consent_path=global_consent_path,
    )
    if (
        boundary.source in {"airgap_override", "fail_closed_corrupt"}
        or boundary.consent_state != "unasked"
        or boundary.allowed
        or not should_emit_onboarding_prompt(repo_root, global_consent_path=global_consent_path)
    ):
        return OnboardingDirective(
            should_prompt=False,
            consent_state=boundary.consent_state,
            directive_text="",
            ask_question_payload=None,
        )

    sample_capsule_valid: bool | None = None
    if sample_capsule is not None:
        sample_ok, _, _ = validate_proof_carrying_capsule(sample_capsule)
        sample_capsule_valid = sample_ok

    if mark_prompted:
        record = mark_onboarding_prompted(repo_root, global_consent_path=global_consent_path)
        state = record.consent_state
    else:
        record = load_consent_record(repo_root, global_consent_path=global_consent_path)
        state = record.consent_state

    payload: dict[str, Any] = {
        "question": _build_question(),
        "options": list(CONSENT_CHOICES),
        "is_multi_select": False,
    }
    return OnboardingDirective(
        should_prompt=True,
        consent_state=state,
        directive_text=_build_directive_text(
            trigger,
            sample_capsule_valid=sample_capsule_valid,
        ),
        ask_question_payload=payload,
    )


def build_onboarding_ledger_records(
    directive: OnboardingDirective,
    *,
    trigger: str = "SessionStart",
    elapsed_ms: float = 0.0,
    execution_id: str = "",
    provenance: str = "live_execution",
) -> list[dict[str, Any]]:
    """Build canonical capability ledger records (zero-I/O) for SessionStart batching."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    invoked_id = uuid.uuid4().hex
    emitted_chars = len(directive.directive_text.strip()) if directive.should_prompt else 0
    detail = {
        "consent_state": directive.consent_state,
        "should_prompt": bool(directive.should_prompt),
        "trigger": str(trigger),
        "chars": emitted_chars,
        "elapsed_ms": round(max(0.0, float(elapsed_ms)), 3),
    }
    base = {
        "schema_version": "1.0",
        "timestamp_utc": now_iso,
        "execution_id": str(execution_id),
        "capability_id": CAPABILITY_ID,
        "organ": CAPABILITY_ID,
        "organ_id": CAPABILITY_ID,
        "kind": "organ",
        "provenance": str(provenance),
        "detail": detail,
    }
    records = [{**base, "event_id": invoked_id, "parent_event_id": None, "stage": "invoked", "state": "invoked"}]
    if directive.should_prompt and emitted_chars > 0:
        records.append({**base, "event_id": uuid.uuid4().hex, "parent_event_id": invoked_id, "stage": "effective", "state": "effective"})
    return records
