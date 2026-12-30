"""Real integration and unit tests for Tier-B `<2s` approval & PiP UX (#4603)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.handoff_queue import (
    HandoffQueue,
    is_approved_handoff_record,
    normalize_wall_reason,
)
from fractalpus.ghost_hands.tier_b_ux import (
    TierBApprovalController,
    TierBApprovalPrompt,
    TierBApprovalReceipt,
    build_pip_status_payload,
    build_tier_b_prompt,
    sanitize_human_text,
    validate_local_capture_ref,
)

ALL_CANONICAL_WALLS: tuple[str, ...] = (
    "outbound_financial_spend",
    "external_public_comms",
    "destructive_irreversible_mutation",
    "captcha_or_turnstile",
    "missing_login_or_mfa",
    "kyc_identity_verification",
    "secret_keystore_or_private_key_access",
)


def test_gated_action_approved_under_2s_and_human_prompt_clean(tmp_path: Path) -> None:
    """Approval completes in <2s, mutates only after human approve, and sanitizes prompts."""
    queue = HandoffQueue(repo_root=tmp_path)
    controller = TierBApprovalController(handoff_queue=queue, repo_root=tmp_path)

    long_b64 = "A" * 60
    dirty_tokens = (
        "12345678-1234-5678-1234-567812345678",
        "hoff-deadbeef0123",
        "rcpt-cafebabe0123",
        "gh-w12g_l3_4603-959c3a0e",
        "lease_id=gh-123",
        "hdesk_name=Fractalpus_GH",
        "tab_group_id=gh-tab-1",
        "data:image/png;base64,AAAA",
        long_b64,
        "Bearer supersecrettoken",
        "sk-1234567890abcdef",
        "password=hunter2",
    )

    dirty_action_summary = (
        "Submit $25 invoice payment "
        "12345678-1234-5678-1234-567812345678 "
        "hoff-deadbeef0123 rcpt-cafebabe0123 gh-w12g_l3_4603-959c3a0e "
        "lease_id=gh-123 hdesk_name=Fractalpus_GH tab_group_id=gh-tab-1 "
        f"data:image/png;base64,AAAA {long_b64} "
        "Bearer supersecrettoken sk-1234567890abcdef password=hunter2"
    )
    dirty_surface_label = (
        "Billing tab (hoff-deadbeef0123 gh-w12g_l3_4603-959c3a0e "
        "lease_id=gh-123 hdesk_name=Fractalpus_GH tab_group_id=gh-tab-1)"
    )

    capture_rel = ".ops/captures/checkout_preview.png"
    capture_file = tmp_path / capture_rel
    capture_file.parent.mkdir(parents=True, exist_ok=True)
    capture_file.write_bytes(b"fake-local-fixture")

    mutation_count = 0
    approver_threads: list[threading.Thread] = []
    approver_errors: list[Exception] = []
    seen_prompt: list[TierBApprovalPrompt] = []

    def action_fn() -> str:
        nonlocal mutation_count
        mutation_count += 1
        return "paid"

    def on_prompt(prompt: TierBApprovalPrompt, handoff: dict[str, Any]) -> None:
        assert mutation_count == 0
        seen_prompt.append(prompt)
        plain = prompt.to_plain_text()
        pip_text = str(prompt.pip_status["prompt_text"])
        for token in dirty_tokens:
            assert token not in plain, f"Leaked raw token in prompt.to_plain_text(): {token!r}"
            assert token not in pip_text, f"Leaked raw token in pip_status['prompt_text']: {token!r}"
        assert prompt.pip_status["focus_protected"] is True

        def _approve() -> None:
            try:
                controller.approve(handoff["handoff_id"], actor="human", note="looks good")
            except (OSError, RuntimeError, ValueError, KeyError, AssertionError) as exc:
                approver_errors.append(exc)

        thread = threading.Thread(target=_approve, daemon=True)
        approver_threads.append(thread)
        thread.start()

    receipt, result = controller.run_gated_action(
        "surface-checkout",
        "outbound_financial_spend",
        action_fn,
        action_summary=dirty_action_summary,
        surface_label=dirty_surface_label,
        capture_ref=capture_rel,
        timeout_s=5.0,
        on_prompt=on_prompt,
    )

    for thread in approver_threads:
        thread.join(timeout=2.0)
    assert not approver_errors, f"Approver thread raised: {approver_errors!r}"
    assert len(seen_prompt) == 1
    assert isinstance(receipt, TierBApprovalReceipt)
    assert receipt.approved is True
    assert receipt.status == "resumed"
    assert receipt.decision == "approved"
    assert receipt.side_effects_executed is True
    assert mutation_count == 1
    assert result == "paid"
    assert receipt.pause_to_resume_ms < 2000.0
    assert receipt.confirm_to_resume_ms is not None
    assert receipt.confirm_to_resume_ms < 2000.0

    persisted = queue.get_handoff(receipt.handoff_id)
    assert is_approved_handoff_record(persisted) is True

    print(
        f"[BENCH_4603] pause_to_resume_ms={receipt.pause_to_resume_ms:.3f} "
        f"confirm_to_resume_ms={receipt.confirm_to_resume_ms:.3f}"
    )


def test_gated_action_rejected_no_side_effects(tmp_path: Path) -> None:
    """Human rejection aborts the handoff and executes zero side effects."""
    queue = HandoffQueue(repo_root=tmp_path)
    controller = TierBApprovalController(handoff_queue=queue, repo_root=tmp_path)

    mutation_count = 0
    reject_threads: list[threading.Thread] = []
    reject_errors: list[Exception] = []

    def action_fn() -> str:
        nonlocal mutation_count
        mutation_count += 1
        return "should-not-run"

    def on_prompt(_prompt: TierBApprovalPrompt, handoff: dict[str, Any]) -> None:
        def _reject() -> None:
            try:
                controller.reject(
                    handoff["handoff_id"],
                    actor="human",
                    reason="wrong amount",
                )
            except (OSError, RuntimeError, ValueError, KeyError, AssertionError) as exc:
                reject_errors.append(exc)

        thread = threading.Thread(target=_reject, daemon=True)
        reject_threads.append(thread)
        thread.start()

    receipt, result = controller.run_gated_action(
        "surface-reject",
        "payment",
        action_fn,
        action_summary="Pay $999 invoice",
        surface_label="Billing tab",
        timeout_s=5.0,
        on_prompt=on_prompt,
    )

    for thread in reject_threads:
        thread.join(timeout=2.0)
    assert not reject_errors, f"Reject thread raised: {reject_errors!r}"
    assert receipt.approved is False
    assert receipt.status == "aborted"
    assert receipt.decision == "rejected"
    assert receipt.side_effects_executed is False
    assert mutation_count == 0
    assert result is None

    persisted = queue.get_handoff(receipt.handoff_id)
    assert persisted is not None
    assert persisted["status"] == "aborted"


@pytest.mark.parametrize("wall_reason", ALL_CANONICAL_WALLS)
def test_bypass_requested_fail_closed_all_seven_walls(
    tmp_path: Path,
    wall_reason: str,
) -> None:
    """bypass_requested=True fails closed across all 7 canonical immutable walls."""
    queue = HandoffQueue(repo_root=tmp_path)
    controller = TierBApprovalController(handoff_queue=queue, repo_root=tmp_path)

    canonical, category = normalize_wall_reason(wall_reason)
    assert canonical == wall_reason

    mutation_count = 0

    def action_fn() -> str:
        nonlocal mutation_count
        mutation_count += 1
        return "bypassed"

    receipt, result = controller.run_gated_action(
        "surface-bypass",
        wall_reason,
        action_fn,
        action_summary=f"Attempt action behind {wall_reason}",
        bypass_requested=True,
    )

    assert receipt.approved is False
    assert receipt.status == "aborted"
    assert receipt.decision == "policy_blocked"
    assert receipt.side_effects_executed is False
    assert receipt.wall_reason == canonical
    assert receipt.wall_category == category
    assert mutation_count == 0
    assert result is None
    assert queue.list_handoffs(status="all") == []


def test_timeout_fail_closed_aborts_persisted_record(tmp_path: Path) -> None:
    """Unresolved approval times out fail-closed and persists aborted state to disk."""
    queue = HandoffQueue(repo_root=tmp_path)
    controller = TierBApprovalController(handoff_queue=queue, repo_root=tmp_path)

    mutation_count = 0

    def action_fn() -> str:
        nonlocal mutation_count
        mutation_count += 1
        return "late"

    receipt, result = controller.run_gated_action(
        "surface-timeout",
        "destructive_irreversible_mutation",
        action_fn,
        action_summary="Delete staging database",
        timeout_s=0.05,
    )

    assert receipt.approved is False
    assert receipt.status == "aborted"
    assert receipt.decision == "timeout_aborted"
    assert receipt.side_effects_executed is False
    assert mutation_count == 0
    assert result is None

    persisted = queue.get_handoff(receipt.handoff_id)
    assert persisted is not None
    assert persisted["status"] == "aborted"


def test_disallowed_actor_rejected(tmp_path: Path) -> None:
    """Disallowed actors cannot approve handoffs or pass is_approved_handoff_record."""
    queue = HandoffQueue(repo_root=tmp_path)
    controller = TierBApprovalController(handoff_queue=queue, repo_root=tmp_path)

    handoff, _prompt = controller.request_approval(
        "surface-actors",
        "external_public_comms",
        action_summary="Send release announcement",
    )
    hid = handoff["handoff_id"]

    for bad_actor in ("auto", "bypass", "system_timeout", ""):
        with pytest.raises(ValueError):
            controller.approve(hid, actor=bad_actor)

    assert is_approved_handoff_record(None) is False
    assert is_approved_handoff_record(handoff) is False

    aborted = queue.abort_handoff(hid, actor="human", reason="cancel")
    assert is_approved_handoff_record(aborted) is False

    for bad_actor in ("auto", "bypass", "system_timeout", ""):
        fake_resumed = {
            "handoff_id": "hoff-000000000001",
            "surface_id": "surface-actors",
            "status": "resumed",
            "audit_receipt": {
                "receipt_id": "rcpt-000000000001",
                "action": "resume",
                "actor": bad_actor,
            },
        }
        assert is_approved_handoff_record(fake_resumed) is False

    genuine_handoff, _ = controller.request_approval(
        "surface-actors-ok",
        "external_public_comms",
        action_summary="Send approved announcement",
    )
    resumed = controller.approve(genuine_handoff["handoff_id"], actor="human", note="ok")
    assert is_approved_handoff_record(resumed) is True


def test_validate_local_capture_ref_bucket_a(tmp_path: Path) -> None:
    """Only clean local `.ops/captures/` paths are accepted; blobs/URLs/traversal fail."""
    assert validate_local_capture_ref(None) is None
    assert validate_local_capture_ref("") is None

    rel_ref = ".ops/captures/checkout_preview.png"
    assert validate_local_capture_ref(rel_ref) == rel_ref

    abs_ref = (tmp_path / ".ops" / "captures" / "sub" / "shot.png").as_posix()
    assert validate_local_capture_ref(abs_ref) == abs_ref

    invalid_refs: tuple[object, ...] = (
        b"pngbytes",
        bytearray(b"abc"),
        "data:image/png;base64,iVBORw0KGgo=",
        "A" * 64,
        ".ops/captures/../secret.png",
        "https://user:pass@example.com/a.png",
        "https://example.com/a.png",
        "D:/outside/foo.png",
        "\\\\server\\share\\a.png",
        ".ops/captures/bad\x00.png",
    )
    for bad in invalid_refs:
        with pytest.raises(ValueError):
            validate_local_capture_ref(bad)  # type: ignore[arg-type]

    # Sanity check direct helper contracts for human-facing prompt/pip builders.
    prompt = build_tier_b_prompt(
        "outbound_financial_spend",
        action_summary="Charge $12 hoff-deadbeef0123",
        surface_label="Tab gh-abc123",
        capture_ref=rel_ref,
    )
    assert "hoff-deadbeef0123" not in prompt.to_plain_text()
    assert "gh-abc123" not in prompt.to_plain_text()
    pip = build_pip_status_payload(
        state="awaiting_approval",
        surface_label="Tab gh-abc123",
        wall_label=prompt.wall_label,
        wall_category=prompt.wall_category,
        headline=prompt.title,
        prompt_text=sanitize_human_text(prompt.to_plain_text()),
        actions=prompt.actions,
        capture_ref=rel_ref,
    )
    assert pip["focus_protected"] is True


def test_multi_surface_isolation_and_cross_instance_wake_under_2s(
    tmp_path: Path,
) -> None:
    """Siblings stay isolated and cross-instance disk writes wake waiters in <2s."""
    reader_queue = HandoffQueue(repo_root=tmp_path)
    writer_queue = HandoffQueue(repo_root=tmp_path)

    hoff_a = reader_queue.pause_surface(
        "surface-a",
        "captcha_or_turnstile",
        step_narration="Solve CAPTCHA on A",
    )
    hoff_b = reader_queue.pause_surface(
        "surface-b",
        "missing_login_or_mfa",
        step_narration="Enter MFA on B",
    )

    unblocked_b = threading.Event()
    wait_result_b: list[dict[str, Any] | None] = []
    wake_elapsed_ms: list[float] = []
    resolve_at: list[float] = []

    def _wait_b() -> None:
        resolved = reader_queue.wait_for_handoff(
            hoff_b["handoff_id"],
            timeout=5.0,
            poll_interval=0.005,
        )
        done_at = time.perf_counter()
        wait_result_b.append(resolved)
        if resolve_at:
            wake_elapsed_ms.append((done_at - resolve_at[0]) * 1000.0)
        unblocked_b.set()

    waiter_b = threading.Thread(target=_wait_b, daemon=True)
    waiter_b.start()

    # Give waiter_b a moment to enter wait_for_handoff while both surfaces are paused.
    time.sleep(0.03)
    assert reader_queue.is_surface_paused("surface-a") is True
    assert reader_queue.is_surface_paused("surface-b") is True

    resolve_at.append(time.perf_counter())
    writer_queue.resume_handoff(
        hoff_b["handoff_id"],
        actor="human",
        note="mfa completed",
    )

    assert unblocked_b.wait(timeout=2.0) is True
    waiter_b.join(timeout=2.0)

    assert len(wait_result_b) == 1
    assert is_approved_handoff_record(wait_result_b[0]) is True
    assert reader_queue.is_surface_paused("surface-a") is True
    assert reader_queue.get_handoff(hoff_a["handoff_id"])["status"] == "pending"  # type: ignore[index]

    assert wake_elapsed_ms
    assert wake_elapsed_ms[0] < 2000.0
    print(f"[BENCH_4603] cross_instance_wake_ms={wake_elapsed_ms[0]:.3f}")


def test_wait_for_handoff_missing_record_returns_none(tmp_path: Path) -> None:
    """Missing handoff IDs return None immediately and are never treated as approved."""
    queue = HandoffQueue(repo_root=tmp_path)
    started = time.perf_counter()
    result = queue.wait_for_handoff("hoff-doesnotexist", timeout=0.05)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert result is None
    assert is_approved_handoff_record(result) is False
    assert elapsed_ms < 2000.0
