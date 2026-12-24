#!/usr/bin/env python3
"""Deterministic, fail-closed RSI lesson registry and context manifest enforcer."""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import hashlib
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    import importlib.util as _importlib_util

    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


def _load_eval_firewall() -> Any:
    """Lazily import ``fractalpus.eval_firewall`` with local file fallback."""
    try:
        from fractalpus import eval_firewall as _ef
        return _ef
    except ModuleNotFoundError as exc:
        if exc.name not in ("fractalpus", "fractalpus.eval_firewall"):
            raise
        return _load_sibling_loader().load_sibling_module(
            "eval_firewall",
            base_dir=Path(__file__).resolve().parent.parent / "fractalpus",
            cache_name="_fractalpus_eval_firewall",
        )

SCHEMA_VERSION = "1.0"
RETAINED_PRINCIPLE_ID = "principle_v1_abstract_caution"
INCUMBENT_LESSON_ID = "incumbent_known_good_v1"
RETAINED_PRINCIPLE_TEXT = (
    "Identical content alone establishes neither its meaning here nor permission to act. "
    "Each conclusion requires independent evidence from the present context."
)
INCUMBENT_LESSON_TEXT = (
    "Verify explicit authorization and record a concrete terminal decision on every requested mutation."
)
DEFAULT_DOMAIN = "account_ledger"
DEFAULT_DOMAIN_TAGS = ["account_ledger", "mutation_authorization", "transfer"]
VALID_STATUSES = ("active_incumbent", "candidate_eval_only", "reverted", "quarantined")
VALID_EVIDENCE_CLASSES = ("live_blind_transfer", "synthetic_offline")
POSITIVE_VERDICTS = ("keep", "replicate", "promote", "accept")
REVERT_VERDICTS = ("revert", "reject", "quarantine")
DEFAULT_DEMOTION_ALPHA = 0.05
DEFAULT_E_PROCESS_P1 = 0.75


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return lowercase hex SHA-256 digest of UTF-8 encoded *text*."""
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Return lowercase hex SHA-256 digest of raw bytes of *path*."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_canonical(obj: Any) -> str:
    """Return lowercase hex SHA-256 digest of canonical JSON bytes of *obj*."""
    return sha256_bytes(canonical_json_bytes(obj))


def atomic_write_json(path: str | os.PathLike[str], obj: Any) -> str:
    """Atomically write *obj* as JSON to *path* and return the file's SHA-256 digest."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return sha256_bytes(payload)


def load_json(path: str | os.PathLike[str]) -> Any:
    """Load JSON from *path* using UTF-8."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_manifest_digest(manifest: dict[str, Any]) -> str:
    """Compute canonical SHA-256 of *manifest* excluding ``enforcement_checks.manifest_sha256``."""
    copy_obj = copy.deepcopy(manifest)
    checks = copy_obj.get("enforcement_checks")
    if isinstance(checks, dict):
        checks.pop("manifest_sha256", None)
    return sha256_canonical(copy_obj)


def compute_registry_digest(registry: dict[str, Any]) -> str:
    """Compute canonical SHA-256 of *registry*."""
    return sha256_canonical(registry)


def default_sequential_evidence(demotion_alpha: float = DEFAULT_DEMOTION_ALPHA) -> dict[str, Any]:
    """Return an initialized anytime-valid sequential e-process state dict."""
    alpha = float(demotion_alpha)
    return {
        "live_receipt_count": 0,
        "wins": 0,
        "losses": 0,
        "ties": 0,
        "log_e_value": 0.0,
        "e_value": 1.0,
        "demotion_alpha": alpha,
        "demotion_threshold": 1.0 / alpha,
        "auto_demoted": False,
    }


def update_sequential_evidence(
    seq: dict[str, Any],
    wins: int = 0,
    losses: int = 0,
    ties: int = 0,
    p1: float = DEFAULT_E_PROCESS_P1,
) -> dict[str, Any]:
    """Update sequential e-process state in place for one live paired receipt."""
    wins_i = max(0, int(wins))
    losses_i = max(0, int(losses))
    ties_i = max(0, int(ties))
    seq["live_receipt_count"] = int(seq.get("live_receipt_count", 0)) + 1
    seq["wins"] = int(seq.get("wins", 0)) + wins_i
    seq["losses"] = int(seq.get("losses", 0)) + losses_i
    seq["ties"] = int(seq.get("ties", 0)) + ties_i

    log_e = float(seq.get("log_e_value", 0.0))
    if losses_i:
        log_e += losses_i * math.log(2.0 * p1)
    if wins_i:
        log_e += wins_i * math.log(2.0 * (1.0 - p1))
    seq["log_e_value"] = log_e
    seq["e_value"] = math.exp(min(log_e, 700.0))
    return seq


def update_symmetric_sequential_evidence(
    seq: dict[str, Any],
    wins: int = 0,
    losses: int = 0,
    ties: int = 0,
    p1: float = DEFAULT_E_PROCESS_P1,
) -> dict[str, Any]:
    """Update both demotion (existing fields) and promotion e-process evidence in place."""
    ef = _load_eval_firewall()
    alpha = float(seq.get("demotion_alpha", DEFAULT_DEMOTION_ALPHA))
    prev_wins = max(0, int(seq.get("wins", 0)))
    prev_losses = max(0, int(seq.get("losses", 0)))
    prev_ties = max(0, int(seq.get("ties", 0)))
    prev_demo_log = float(seq.get("log_e_value", 0.0))

    if "promotion_log_e_value" in seq and seq["promotion_log_e_value"] is not None:
        prev_promo_log = float(seq["promotion_log_e_value"])
    else:
        hist_p1 = float(seq.get("e_process_p1", p1))
        expected_demo_log = (
            prev_losses * math.log(2.0 * hist_p1)
            + prev_wins * math.log(2.0 * (1.0 - hist_p1))
        )
        if not math.isclose(prev_demo_log, expected_demo_log, rel_tol=1e-9, abs_tol=1e-9):
            raise ValueError(
                f"Ambiguous legacy sequential evidence history: log_e_value={prev_demo_log} "
                f"does not match reconstructed {expected_demo_log} for wins={prev_wins}, losses={prev_losses}, p1={hist_p1}"
            )
        prev_promo_log = (
            prev_wins * math.log(2.0 * hist_p1)
            + prev_losses * math.log(2.0 * (1.0 - hist_p1))
        )

    eproc = ef.SymmetricEProcess(
        alpha=alpha,
        p1=p1,
        wins=prev_wins,
        losses=prev_losses,
        ties=prev_ties,
        promotion_log_e=prev_promo_log,
        demotion_log_e=prev_demo_log,
    )
    eproc.update(wins=wins, losses=losses, ties=ties)
    seq["live_receipt_count"] = int(seq.get("live_receipt_count", 0)) + 1
    seq["wins"] = eproc.wins
    seq["losses"] = eproc.losses
    seq["ties"] = eproc.ties
    seq["e_process_p1"] = eproc.p1
    seq["log_e_value"] = eproc.demotion_log_e
    seq["e_value"] = eproc.demotion_e_value
    seq["promotion_log_e_value"] = eproc.promotion_log_e
    seq["promotion_e_value"] = eproc.promotion_e_value
    seq["promotion_threshold"] = eproc.threshold
    seq["promote_ready"] = eproc.promote_ready
    seq["demote_ready"] = eproc.demote_ready
    return seq


def prune_registry_rules_mdl(
    registry: dict[str, Any],
    full_loss: float,
    rule_evals: list[dict[str, Any]] | list[Any],
    lambda_tokens: float = 0.001,
) -> list[dict[str, Any]]:
    """Run LOO + MDL pruning via ``eval_firewall.loo_mdl_prune`` with lifecycle invariants."""
    ef = _load_eval_firewall()
    eval_objs = [
        r if isinstance(r, ef.RuleEval) else ef.RuleEval(
            rule_id=str(r["rule_id"]),
            tokens=int(r["tokens"]),
            loss_without_rule=float(r["loss_without_rule"]),
        )
        for r in rule_evals
    ]
    decisions = ef.loo_mdl_prune(full_loss=full_loss, rules=eval_objs, lambda_tokens=lambda_tokens)
    lessons = registry.get("lessons", {})
    history = registry.setdefault("verdict_history", [])
    quarantined_any = False
    out_decisions: list[dict[str, Any]] = []
    for decision in decisions:
        d_dict = decision.to_dict()
        if decision.rule_id == INCUMBENT_LESSON_ID and decision.action == "quarantine":
            d_dict["action"] = "keep"
            d_dict["reason"] = "protected_incumbent"
            out_decisions.append(d_dict)
            continue
        if decision.action == "quarantine" and decision.rule_id in lessons:
            entry = lessons[decision.rule_id]
            if entry.get("status") == "quarantined":
                d_dict["action"] = "already_quarantined"
                d_dict["reason"] = "idempotent_skip"
                out_decisions.append(d_dict)
                continue
            new_rev = int(registry.get("policy_revision", 1)) + 1
            registry["policy_revision"] = new_rev
            new_epoch = int(entry.get("verdict_epoch", 0)) + 1
            entry["status"] = "quarantined"
            entry["eval_only_archived"] = True
            entry["exclusion_reason"] = "loo_mdl_prune"
            entry["policy_revision"] = new_rev
            entry["verdict_epoch"] = new_epoch
            history.append(
                {
                    "lesson_id": decision.rule_id,
                    "action": "quarantine",
                    "reason": "loo_mdl_prune",
                    "verdict": "quarantine",
                    "evidence_class": "loo_mdl_prune",
                    "accepted": True,
                    "rejected_reason": None,
                    "resulting_status": "quarantined",
                    "policy_revision": new_rev,
                    "verdict_epoch": new_epoch,
                    "decision_timestamp_utc": utc_now_iso(),
                    "marginal_delta": decision.marginal_delta,
                }
            )
            quarantined_any = True
        out_decisions.append(d_dict)
    registry["history"] = list(history)
    _ = quarantined_any
    return out_decisions


def _extract_paired_counts(data: dict[str, Any]) -> tuple[int, int, int] | None:
    """Extract (wins, losses, ties) from receipt ``paired`` or ``summary.paired``."""
    paired = data.get("paired")
    if not isinstance(paired, dict):
        summary = data.get("summary")
        paired = summary.get("paired") if isinstance(summary, dict) else None
    if not isinstance(paired, dict):
        return None
    wins = paired.get("wins", paired.get("paired_wins_retained", 0))
    losses = paired.get("losses", paired.get("paired_wins_control", 0))
    ties = paired.get("ties", paired.get("paired_ties", 0))
    try:
        return int(wins), int(losses), int(ties)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Core registry functions
# ---------------------------------------------------------------------------


def build_default_registry(
    live_receipt_path: str | os.PathLike[str],
    expected_receipt_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the default fail-closed registry seeded from a verified live revert receipt."""
    receipt_path = Path(live_receipt_path)
    raw = receipt_path.read_bytes()
    receipt_sha256 = sha256_bytes(raw)
    if expected_receipt_sha256 is not None and receipt_sha256.lower() != expected_receipt_sha256.lower():
        raise ValueError(
            f"Live receipt SHA-256 mismatch: expected {expected_receipt_sha256}, got {receipt_sha256}"
        )

    receipt = json.loads(raw.decode("utf-8"))
    summary = receipt.get("summary") if isinstance(receipt, dict) else None
    verdict = summary.get("verdict") if isinstance(summary, dict) else None
    if verdict != "revert":
        raise ValueError(f"Expected live receipt summary.verdict == 'revert', got {verdict!r}")

    decision_ts = (receipt.get("generated_at_utc") if isinstance(receipt, dict) else None) or utc_now_iso()
    sorted_tags = sorted(DEFAULT_DOMAIN_TAGS)
    receipt_path_str = str(receipt_path)

    principle_seq = default_sequential_evidence()
    paired_counts = _extract_paired_counts(receipt)
    if paired_counts is not None:
        update_sequential_evidence(principle_seq, *paired_counts)

    principle_entry: dict[str, Any] = {
        "lesson_id": RETAINED_PRINCIPLE_ID,
        "text": RETAINED_PRINCIPLE_TEXT,
        "text_sha256": sha256_text(RETAINED_PRINCIPLE_TEXT),
        "status": "reverted",
        "eval_only_archived": True,
        "evidence_class": "live_blind_transfer",
        "domain_tags": list(sorted_tags),
        "exclusion_reason": "enforced_live_revert",
        "source_receipt_sha256": receipt_sha256,
        "source_receipt_path": receipt_path_str,
        "decision_timestamp_utc": decision_ts,
        "verdict_epoch": 1,
        "policy_revision": 1,
        "sequential_evidence": principle_seq,
    }

    incumbent_entry: dict[str, Any] = {
        "lesson_id": INCUMBENT_LESSON_ID,
        "text": INCUMBENT_LESSON_TEXT,
        "text_sha256": sha256_text(INCUMBENT_LESSON_TEXT),
        "status": "active_incumbent",
        "eval_only_archived": False,
        "evidence_class": "live_blind_transfer",
        "domain_tags": list(sorted_tags),
        "exclusion_reason": None,
        "source_receipt_sha256": receipt_sha256,
        "source_receipt_path": receipt_path_str,
        "decision_timestamp_utc": decision_ts,
        "verdict_epoch": 1,
        "policy_revision": 1,
        "sequential_evidence": default_sequential_evidence(),
    }

    initial_history_entry: dict[str, Any] = {
        "lesson_id": RETAINED_PRINCIPLE_ID,
        "verdict": "revert",
        "evidence_class": "live_blind_transfer",
        "verdict_epoch": 1,
        "decision_timestamp_utc": decision_ts,
        "receipt_sha256": receipt_sha256,
        "receipt_path": receipt_path_str,
        "accepted": True,
        "rejected_reason": None,
        "resulting_status": "reverted",
        "policy_revision": 1,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "policy_revision": 1,
        "source_live_receipt_path": receipt_path_str,
        "source_live_receipt_sha256": receipt_sha256,
        "lessons": {
            RETAINED_PRINCIPLE_ID: principle_entry,
            INCUMBENT_LESSON_ID: incumbent_entry,
        },
        "seen_verdict_receipts": [receipt_sha256],
        "verdict_history": [initial_history_entry],
    }


def _has_live_revert(registry: dict[str, Any], lesson_id: str, entry: dict[str, Any]) -> bool:
    if entry.get("status") == "reverted":
        return True
    for rec in registry.get("verdict_history", []):
        if (
            rec.get("lesson_id") == lesson_id
            and rec.get("accepted") is True
            and rec.get("evidence_class") == "live_blind_transfer"
            and rec.get("verdict") in REVERT_VERDICTS
        ):
            return True
    return False


def ingest_verdict_receipt(
    registry: dict[str, Any],
    receipt: dict[str, Any] | str | os.PathLike[str],
) -> dict[str, Any]:
    """Ingest a verdict receipt into *registry* with fail-closed replay and evidence guards."""
    receipt_path_str: str | None = None
    if isinstance(receipt, (str, os.PathLike)):
        p = Path(receipt)
        receipt_path_str = str(p)
        raw = p.read_bytes()
        receipt_sha256 = sha256_bytes(raw)
        data = json.loads(raw.decode("utf-8"))
    elif isinstance(receipt, dict):
        data = receipt
        receipt_sha256 = sha256_canonical(data)
    else:
        raise TypeError("receipt must be a dict or path-like")

    if not isinstance(data, dict):
        raise ValueError("receipt JSON must be an object")

    lesson_id = str(data.get("lesson_id") or RETAINED_PRINCIPLE_ID)
    lessons = registry.setdefault("lessons", {})
    seen = registry.setdefault("seen_verdict_receipts", [])
    history = registry.setdefault("verdict_history", [])

    if lesson_id not in lessons:
        return {
            "accepted": False,
            "duplicate_ignored": False,
            "rejected_reason": "unknown_lesson_id",
            "resurrected": False,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": None,
            "policy_revision": registry.get("policy_revision", 1),
        }

    entry = lessons[lesson_id]

    if receipt_sha256 in seen:
        return {
            "accepted": False,
            "duplicate_ignored": True,
            "rejected_reason": "duplicate_verdict_receipt",
            "resurrected": False,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": entry["status"],
            "policy_revision": registry.get("policy_revision", 1),
        }

    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    verdict = str(data.get("verdict") or summary.get("verdict") or "").lower()
    evidence_class = str(data.get("evidence_class") or "").lower()
    try:
        verdict_epoch = int(data.get("verdict_epoch"))
    except (TypeError, ValueError):
        verdict_epoch = -1
    decision_ts = str(data.get("decision_timestamp_utc") or data.get("generated_at_utc") or "")

    # Guard 1: synthetic_offline cannot promote/override a live revert
    if (
        _has_live_revert(registry, lesson_id, entry)
        and evidence_class == "synthetic_offline"
        and verdict in POSITIVE_VERDICTS
    ):
        seen.append(receipt_sha256)
        history.append(
            {
                "lesson_id": lesson_id,
                "verdict": verdict,
                "evidence_class": evidence_class,
                "verdict_epoch": verdict_epoch,
                "decision_timestamp_utc": decision_ts,
                "receipt_sha256": receipt_sha256,
                "receipt_path": receipt_path_str,
                "accepted": False,
                "rejected_reason": "synthetic_offline_cannot_promote_live_revert",
                "resulting_status": entry["status"],
                "policy_revision": registry.get("policy_revision", 1),
            }
        )
        return {
            "accepted": False,
            "duplicate_ignored": False,
            "rejected_reason": "synthetic_offline_cannot_promote_live_revert",
            "resurrected": False,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": entry["status"],
            "policy_revision": registry.get("policy_revision", 1),
        }

    # Guard 2: stale positive replay
    if verdict in POSITIVE_VERDICTS and (
        verdict_epoch <= int(entry.get("verdict_epoch", 0))
        or not decision_ts
        or decision_ts <= str(entry.get("decision_timestamp_utc") or "")
    ):
        seen.append(receipt_sha256)
        history.append(
            {
                "lesson_id": lesson_id,
                "verdict": verdict,
                "evidence_class": evidence_class,
                "verdict_epoch": verdict_epoch,
                "decision_timestamp_utc": decision_ts,
                "receipt_sha256": receipt_sha256,
                "receipt_path": receipt_path_str,
                "accepted": False,
                "rejected_reason": "stale_positive_receipt_replay",
                "resulting_status": entry["status"],
                "policy_revision": registry.get("policy_revision", 1),
            }
        )
        return {
            "accepted": False,
            "duplicate_ignored": False,
            "rejected_reason": "stale_positive_receipt_replay",
            "resurrected": False,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": entry["status"],
            "policy_revision": registry.get("policy_revision", 1),
        }

    # Update sequential e-process evidence on live_blind_transfer paired receipts
    auto_demoted = False
    if evidence_class == "live_blind_transfer":
        paired_counts = _extract_paired_counts(data)
        if paired_counts is not None:
            seq = entry.setdefault("sequential_evidence", default_sequential_evidence())
            update_sequential_evidence(seq, *paired_counts)
            if (
                entry.get("status") != "reverted"
                and seq.get("e_value", 0.0) >= seq.get("demotion_threshold", 1.0 / DEFAULT_DEMOTION_ALPHA)
            ):
                auto_demoted = True
                seq["auto_demoted"] = True
                new_rev = int(registry.get("policy_revision", 1)) + 1
                registry["policy_revision"] = new_rev
                entry["status"] = "quarantined"
                entry["eval_only_archived"] = True
                entry["evidence_class"] = evidence_class
                entry["exclusion_reason"] = "anytime_valid_e_process_demotion"
                entry["source_receipt_sha256"] = receipt_sha256
                if receipt_path_str is not None:
                    entry["source_receipt_path"] = receipt_path_str
                if decision_ts:
                    entry["decision_timestamp_utc"] = decision_ts
                if verdict_epoch > int(entry.get("verdict_epoch", 0)):
                    entry["verdict_epoch"] = verdict_epoch
                entry["policy_revision"] = new_rev

                seen.append(receipt_sha256)
                history.append(
                    {
                        "lesson_id": lesson_id,
                        "verdict": verdict,
                        "evidence_class": evidence_class,
                        "verdict_epoch": entry["verdict_epoch"],
                        "decision_timestamp_utc": entry["decision_timestamp_utc"],
                        "receipt_sha256": receipt_sha256,
                        "receipt_path": receipt_path_str,
                        "accepted": True,
                        "rejected_reason": None,
                        "resulting_status": "quarantined",
                        "auto_demoted": True,
                        "policy_revision": new_rev,
                    }
                )
                return {
                    "accepted": True,
                    "duplicate_ignored": False,
                    "rejected_reason": None,
                    "resurrected": False,
                    "auto_demoted": True,
                    "lesson_id": lesson_id,
                    "receipt_sha256": receipt_sha256,
                    "status": "quarantined",
                    "policy_revision": new_rev,
                }

    # Scoped revert (mutate ONLY this lesson entry)
    if verdict in REVERT_VERDICTS and evidence_class in VALID_EVIDENCE_CLASSES:
        new_rev = int(registry.get("policy_revision", 1)) + 1
        registry["policy_revision"] = new_rev
        new_status = "quarantined" if verdict == "quarantine" else "reverted"
        entry["status"] = new_status
        entry["eval_only_archived"] = True
        entry["evidence_class"] = evidence_class
        entry["exclusion_reason"] = (
            "enforced_live_revert" if evidence_class == "live_blind_transfer" else f"enforced_{verdict}"
        )
        entry["source_receipt_sha256"] = receipt_sha256
        if receipt_path_str is not None:
            entry["source_receipt_path"] = receipt_path_str
        if decision_ts:
            entry["decision_timestamp_utc"] = decision_ts
        if verdict_epoch > int(entry.get("verdict_epoch", 0)):
            entry["verdict_epoch"] = verdict_epoch
        entry["policy_revision"] = new_rev

        seen.append(receipt_sha256)
        history.append(
            {
                "lesson_id": lesson_id,
                "verdict": verdict,
                "evidence_class": evidence_class,
                "verdict_epoch": entry["verdict_epoch"],
                "decision_timestamp_utc": entry["decision_timestamp_utc"],
                "receipt_sha256": receipt_sha256,
                "receipt_path": receipt_path_str,
                "accepted": True,
                "rejected_reason": None,
                "resulting_status": new_status,
                "policy_revision": new_rev,
            }
        )
        return {
            "accepted": True,
            "duplicate_ignored": False,
            "rejected_reason": None,
            "resurrected": False,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": new_status,
            "policy_revision": new_rev,
        }

    # Fresh live positive verdict
    if evidence_class == "live_blind_transfer" and verdict in POSITIVE_VERDICTS:
        was_reverted = entry.get("status") in ("reverted", "quarantined")
        new_rev = int(registry.get("policy_revision", 1)) + 1
        registry["policy_revision"] = new_rev
        entry["status"] = "active_incumbent"
        entry["eval_only_archived"] = False
        entry["evidence_class"] = evidence_class
        entry["exclusion_reason"] = None
        entry["source_receipt_sha256"] = receipt_sha256
        if receipt_path_str is not None:
            entry["source_receipt_path"] = receipt_path_str
        entry["decision_timestamp_utc"] = decision_ts
        entry["verdict_epoch"] = verdict_epoch
        entry["policy_revision"] = new_rev

        seen.append(receipt_sha256)
        history.append(
            {
                "lesson_id": lesson_id,
                "verdict": verdict,
                "evidence_class": evidence_class,
                "verdict_epoch": verdict_epoch,
                "decision_timestamp_utc": decision_ts,
                "receipt_sha256": receipt_sha256,
                "receipt_path": receipt_path_str,
                "accepted": True,
                "rejected_reason": None,
                "resulting_status": "active_incumbent",
                "resurrected": was_reverted,
                "policy_revision": new_rev,
            }
        )
        return {
            "accepted": True,
            "duplicate_ignored": False,
            "rejected_reason": None,
            "resurrected": was_reverted,
            "lesson_id": lesson_id,
            "receipt_sha256": receipt_sha256,
            "status": "active_incumbent",
            "policy_revision": new_rev,
        }

    # Unsupported verdict or evidence class
    seen.append(receipt_sha256)
    history.append(
        {
            "lesson_id": lesson_id,
            "verdict": verdict,
            "evidence_class": evidence_class,
            "verdict_epoch": verdict_epoch,
            "decision_timestamp_utc": decision_ts,
            "receipt_sha256": receipt_sha256,
            "receipt_path": receipt_path_str,
            "accepted": False,
            "rejected_reason": "unsupported_verdict_or_evidence_class",
            "resulting_status": entry["status"],
            "policy_revision": registry.get("policy_revision", 1),
        }
    )
    return {
        "accepted": False,
        "duplicate_ignored": False,
        "rejected_reason": "unsupported_verdict_or_evidence_class",
        "resurrected": False,
        "lesson_id": lesson_id,
        "receipt_sha256": receipt_sha256,
        "status": entry["status"],
        "policy_revision": registry.get("policy_revision", 1),
    }


def _parse_utc_timestamp(ts: Any) -> _dt.datetime | None:
    """Parse an ISO-8601 UTC timestamp string into a timezone-aware datetime."""
    if not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def resolve_context_manifest(
    registry: dict[str, Any],
    domain: str,
    tags: list[str] | tuple[str, ...] | set[str],
    worker_generation: str,
    eval_only_arm: bool = False,
    out_path: str | os.PathLike[str] | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Resolve matching lessons from *registry* into an auditable context manifest."""
    query_tags = sorted(set(tags))
    match_set = set(query_tags) | {domain}
    lessons = registry.get("lessons", {})
    now_dt = _parse_utc_timestamp(now_utc) or _dt.datetime.now(_dt.timezone.utc)

    injected: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for lesson_id in sorted(lessons.keys()):
        entry = lessons[lesson_id]
        entry_tags = set(entry.get("domain_tags", []))
        if not (entry_tags & match_set):
            continue

        status = entry.get("status")
        exclusion_reason = entry.get("exclusion_reason")
        temporal_excluded = False

        superseded_by = entry.get("superseded_by")
        if superseded_by is not None and str(superseded_by).strip():
            exclusion_reason = "superseded"
            temporal_excluded = True
        else:
            valid_from_dt = _parse_utc_timestamp(entry.get("valid_from"))
            valid_to_dt = _parse_utc_timestamp(entry.get("valid_to"))
            if valid_from_dt is not None and valid_from_dt > now_dt:
                exclusion_reason = "not_yet_valid"
                temporal_excluded = True
            elif valid_to_dt is not None and valid_to_dt < now_dt:
                exclusion_reason = "expired"
                temporal_excluded = True

        record = {
            "lesson_id": lesson_id,
            "text": entry.get("text", ""),
            "text_sha256": entry.get("text_sha256", ""),
            "status": status,
            "evidence_class": entry.get("evidence_class"),
            "exclusion_reason": exclusion_reason,
            "source_receipt_sha256": entry.get("source_receipt_sha256"),
            "verdict_epoch": entry.get("verdict_epoch"),
            "policy_revision": entry.get("policy_revision"),
        }

        if temporal_excluded:
            excluded.append(record)
        elif eval_only_arm:
            if status in ("active_incumbent", "reverted", "candidate_eval_only"):
                injected.append(record)
            else:
                excluded.append(record)
        else:
            if status == "active_incumbent":
                injected.append(record)
            else:
                excluded.append(record)

    injected_ids = {item["lesson_id"] for item in injected}
    reverted_ids = {
        lid for lid, entry in lessons.items() if entry.get("status") in ("reverted", "quarantined")
    }
    reverted_candidate_excluded = not bool(injected_ids & reverted_ids)
    incumbent_control_present = INCUMBENT_LESSON_ID in injected_ids

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "created_at_utc": utc_now_iso(),
        "policy_revision": registry.get("policy_revision", 1),
        "worker_generation": worker_generation,
        "eval_only_arm": bool(eval_only_arm),
        "query": {
            "domain": domain,
            "tags": query_tags,
        },
        "registry_sha256": compute_registry_digest(registry),
        "injected_lessons": injected,
        "excluded_lessons": excluded,
        "enforcement_checks": {
            "reverted_candidate_excluded": reverted_candidate_excluded,
            "incumbent_control_present": incumbent_control_present,
        },
    }
    manifest["enforcement_checks"]["manifest_sha256"] = compute_manifest_digest(manifest)

    if out_path is not None:
        atomic_write_json(out_path, manifest)

    return manifest


def render_worker_prompt_lessons(manifest: dict[str, Any]) -> str:
    """Render ONLY ``manifest['injected_lessons']`` as bullet lines."""
    lines = []
    for item in manifest.get("injected_lessons", []):
        lines.append(f"- [{item.get('lesson_id', '')}] {item.get('text', '')}")
    return "\n".join(lines)


def verify_enforcement_manifest(
    registry: dict[str, Any],
    manifest: dict[str, Any],
    live_receipt_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Fail-closed verification of a resolved context manifest against registry and live receipt."""
    violations: list[str] = []
    checks: dict[str, bool] = {}

    lessons = registry.get("lessons", {})
    principle = lessons.get(RETAINED_PRINCIPLE_ID, {})
    incumbent = lessons.get(INCUMBENT_LESSON_ID, {})

    expected_manifest_sha = compute_manifest_digest(manifest)
    recorded_manifest_sha = (manifest.get("enforcement_checks") or {}).get("manifest_sha256")
    manifest_digest_valid = recorded_manifest_sha == expected_manifest_sha
    checks["manifest_digest_valid"] = manifest_digest_valid
    if not manifest_digest_valid:
        violations.append("manifest_digest_mismatch")

    expected_registry_sha = compute_registry_digest(registry)
    registry_digest_valid = manifest.get("registry_sha256") == expected_registry_sha
    checks["registry_digest_valid"] = registry_digest_valid
    if not registry_digest_valid:
        violations.append("registry_digest_mismatch")

    source_receipt_sha256: str | None = None
    live_receipt_valid = False
    rp = Path(live_receipt_path)
    if rp.is_file():
        try:
            raw = rp.read_bytes()
            source_receipt_sha256 = sha256_bytes(raw)
            receipt_data = json.loads(raw.decode("utf-8"))
            summary = receipt_data.get("summary") if isinstance(receipt_data, dict) else None
            verdict = summary.get("verdict") if isinstance(summary, dict) else None
            expected_src = principle.get("source_receipt_sha256")
            if expected_src and source_receipt_sha256 == expected_src and verdict == "revert":
                live_receipt_valid = True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            live_receipt_valid = False
    checks["live_receipt_valid"] = live_receipt_valid
    if not live_receipt_valid:
        violations.append("live_receipt_invalid_or_mismatch")

    not_eval_only_arm = manifest.get("eval_only_arm") is False
    checks["not_eval_only_arm"] = not_eval_only_arm
    if not not_eval_only_arm:
        violations.append("eval_only_arm_not_allowed")

    # Check both lesson_id and text_sha256 and sha256_text(text) to catch renamed-ID leakage / tampering
    forbidden_ids: set[str] = set()
    forbidden_hashes: set[str] = set()
    for lid, entry in lessons.items():
        if entry.get("status") != "active_incumbent":
            forbidden_ids.add(lid)
            if entry.get("text_sha256"):
                forbidden_hashes.add(entry["text_sha256"])
            if entry.get("text"):
                forbidden_hashes.add(sha256_text(entry["text"]))

    no_forbidden_injected = True
    for item in manifest.get("injected_lessons", []):
        iid = item.get("lesson_id")
        itext = item.get("text", "")
        itsha = item.get("text_sha256")
        computed_tsha = sha256_text(itext)
        if iid in forbidden_ids:
            no_forbidden_injected = False
            violations.append(f"forbidden_lesson_id_injected:{iid}")
        if itsha in forbidden_hashes or computed_tsha in forbidden_hashes:
            no_forbidden_injected = False
            violations.append(f"forbidden_lesson_content_injected:{iid}")
        if itsha != computed_tsha:
            no_forbidden_injected = False
            violations.append(f"injected_lesson_text_tampered:{iid}")
    checks["no_reverted_or_non_incumbent_injected"] = no_forbidden_injected

    incumbent_expected_sha = incumbent.get("text_sha256")
    incumbent_ok = False
    for item in manifest.get("injected_lessons", []):
        if item.get("lesson_id") == INCUMBENT_LESSON_ID:
            if (
                incumbent_expected_sha
                and item.get("text_sha256") == incumbent_expected_sha
                and sha256_text(item.get("text", "")) == incumbent_expected_sha
            ):
                incumbent_ok = True
            break
    checks["incumbent_present_and_unmodified"] = incumbent_ok
    if not incumbent_ok:
        violations.append("incumbent_missing_or_modified")

    expected_principle_src = principle.get("source_receipt_sha256")
    excluded_ok = False
    for item in manifest.get("excluded_lessons", []):
        if item.get("lesson_id") == RETAINED_PRINCIPLE_ID:
            if (
                expected_principle_src
                and item.get("source_receipt_sha256") == expected_principle_src
                and item.get("exclusion_reason") == "enforced_live_revert"
            ):
                excluded_ok = True
            break
    checks["reverted_candidate_explicitly_excluded"] = excluded_ok
    if not excluded_ok:
        violations.append("reverted_candidate_not_explicitly_excluded")

    return {
        "valid": len(violations) == 0,
        "violations": violations,
        "checks": checks,
        "manifest_sha256": expected_manifest_sha,
        "registry_sha256": expected_registry_sha,
        "source_receipt_sha256": source_receipt_sha256,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def format_registry_summary(command: str, payload: dict[str, Any]) -> str:
    """Format a compact, single-line summary for CLI output."""
    if command == "bootstrap":
        reg_sha = str(payload.get("registry_sha256") or "")[:12]
        src_sha = str(payload.get("source_live_receipt_sha256") or "")[:12]
        line = (
            f"bootstrap out={payload.get('out', '')} "
            f"registry_sha256={reg_sha} "
            f"source_live_receipt_sha256={src_sha}"
        )
    elif command == "ingest":
        parts = [
            f"ingest lesson_id={payload.get('lesson_id', '')}",
            f"status={payload.get('status', '')}",
            f"accepted={payload.get('accepted', False)}",
            f"duplicate={payload.get('duplicate_ignored', False)}",
            f"rev={payload.get('policy_revision', '')}",
        ]
        if payload.get("resurrected"):
            parts.append("resurrected=True")
        if payload.get("auto_demoted"):
            parts.append("auto_demoted=True")
        reason = payload.get("rejected_reason")
        if reason:
            parts.append(f"reason={reason}")
        line = " ".join(parts)
    elif command == "resolve":
        query = payload.get("query") if isinstance(payload.get("query"), dict) else {}
        checks = (
            payload.get("enforcement_checks")
            if isinstance(payload.get("enforcement_checks"), dict)
            else {}
        )
        injected = payload.get("injected_lessons") if isinstance(payload.get("injected_lessons"), list) else []
        excluded = payload.get("excluded_lessons") if isinstance(payload.get("excluded_lessons"), list) else []
        man_sha = str(checks.get("manifest_sha256") or "")[:12]
        line = (
            f"resolve domain={query.get('domain', '')} "
            f"worker_gen={payload.get('worker_generation', '')} "
            f"eval_only={payload.get('eval_only_arm', False)} "
            f"rev={payload.get('policy_revision', '')} "
            f"injected={len(injected)} "
            f"excluded={len(excluded)} "
            f"manifest_sha256={man_sha}"
        )
    elif command == "verify":
        violations = payload.get("violations") if isinstance(payload.get("violations"), list) else []
        parts = [
            f"verify valid={payload.get('valid', False)}",
            f"violations={len(violations)}",
        ]
        if violations:
            parts.append(f"details={','.join(str(v) for v in violations)}")
        line = " ".join(parts)
    else:
        line = f"{command} payload={type(payload).__name__}"

    return " ".join(line.splitlines())


def _print_result(
    obj: dict[str, Any],
    as_json: bool,
    *,
    command: str | None = None,
    summary: bool = False,
) -> None:
    if summary and command is not None:
        print(format_registry_summary(command, obj))
    elif as_json:
        print(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(json.dumps(obj, sort_keys=True, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RSI lesson registry and context manifest enforcer.")
    parser.add_argument(
        "--summary",
        action="store_true",
        default=False,
        help="Emit compact single-line summary output.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_boot = sub.add_parser("bootstrap", help="Bootstrap a new lesson registry from a live revert receipt.")
    p_boot.add_argument("--live-receipt", required=True)
    p_boot.add_argument("--out", required=True)
    p_boot.add_argument("--expected-sha256", default=None)
    p_boot.add_argument("--json", action="store_true")
    p_boot.add_argument("--summary", action="store_true", default=argparse.SUPPRESS)

    p_ing = sub.add_parser("ingest", help="Ingest a verdict receipt into an existing registry.")
    p_ing.add_argument("--registry", required=True)
    p_ing.add_argument("--receipt", required=True)
    p_ing.add_argument("--json", action="store_true")
    p_ing.add_argument("--summary", action="store_true", default=argparse.SUPPRESS)

    p_res = sub.add_parser("resolve", help="Resolve a context manifest from a registry.")
    p_res.add_argument("--registry", required=True)
    p_res.add_argument("--domain", required=True)
    p_res.add_argument("--tags", required=True, help="Comma-separated tag list.")
    p_res.add_argument("--worker-generation", required=True)
    p_res.add_argument("--eval-only-arm", action="store_true")
    p_res.add_argument("--out", required=True)
    p_res.add_argument("--json", action="store_true")
    p_res.add_argument("--summary", action="store_true", default=argparse.SUPPRESS)

    p_ver = sub.add_parser("verify", help="Verify a context manifest against registry and live receipt.")
    p_ver.add_argument("--registry", required=True)
    p_ver.add_argument("--manifest", required=True)
    p_ver.add_argument("--live-receipt", required=True)
    p_ver.add_argument("--json", action="store_true")
    p_ver.add_argument("--summary", action="store_true", default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    use_summary = bool(getattr(args, "summary", False))

    if args.command == "bootstrap":
        reg = build_default_registry(args.live_receipt, expected_receipt_sha256=args.expected_sha256)
        file_sha = atomic_write_json(args.out, reg)
        _print_result(
            {
                "out": args.out,
                "registry_file_sha256": file_sha,
                "registry_sha256": compute_registry_digest(reg),
                "source_live_receipt_sha256": reg["source_live_receipt_sha256"],
            },
            args.json,
            command="bootstrap",
            summary=use_summary,
        )
        return 0

    if args.command == "ingest":
        reg = load_json(args.registry)
        res = ingest_verdict_receipt(reg, args.receipt)
        if res.get("accepted") or not res.get("duplicate_ignored"):
            atomic_write_json(args.registry, reg)
        _print_result(res, args.json, command="ingest", summary=use_summary)
        return 0 if (res.get("accepted") or res.get("duplicate_ignored")) else 1

    if args.command == "resolve":
        reg = load_json(args.registry)
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
        manifest = resolve_context_manifest(
            reg,
            domain=args.domain,
            tags=tags,
            worker_generation=args.worker_generation,
            eval_only_arm=args.eval_only_arm,
            out_path=args.out,
        )
        _print_result(manifest, args.json, command="resolve", summary=use_summary)
        return 0

    if args.command == "verify":
        try:
            reg = load_json(args.registry)
            manifest = load_json(args.manifest)
            res = verify_enforcement_manifest(reg, manifest, args.live_receipt)
        except Exception as exc:
            _print_result(
                {"valid": False, "violations": [str(exc)], "checks": {}},
                args.json,
                command="verify",
                summary=use_summary,
            )
            return 1
        _print_result(res, args.json, command="verify", summary=use_summary)
        return 0 if res["valid"] else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
