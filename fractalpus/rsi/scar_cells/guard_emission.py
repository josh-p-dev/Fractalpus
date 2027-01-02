"""Guard/rule synthesis, self-testing, tablet/guard emission, pruning, and bundle persistence."""

from __future__ import annotations

import json
import os
import re
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.memory_cone_injector import CANONICAL_UNVERIFIED_TRUST_TIER
from fractalpus.rsi.scar_cells.rule_extraction import (
    _derive_wave_index,
    _digest,
    _example,
    _parse_utc_timestamp,
    _require_nonneg_int,
    _resolve_current_wave_index,
    _split_remediation_clauses,
)
from fractalpus.rsi.scar_pattern_cell import (
    _EXTENSIONS,
    _LANGUAGES,
    _has_self_package_import_inversion,
    _infer_pattern,
    _invalid_pattern,
    _language,
    _matches,
    _resolve_finding_scope,
)
from fractalpus.rsi.scar_preflight_synthesizer import (
    PreflightCheckSpec,
    ScarPreflightSynthesisReport,
    evaluate_preflight_checks,
    synthesize_preflight_checks,
)

SCHEMA_VERSION = "1.0"
DEFAULT_EXPIRES_AFTER_WAVES = 5
DEFAULT_TABLET_EXPIRY_DAYS = 90
COMPILED_RULES_RELPATH = Path(".ops/rsi/compiled_scar_rules.json")
COMPILED_TABLETS_RELPATH = Path(".ops/rsi/compiled_arrival_tablets.json")
COMPILED_GUARDS_RELPATH = Path(".ops/rsi/compiled_scar_guards.json")
PRUNING_RECEIPTS_RELPATH = Path(".ops/rsi/scar_pruning_receipts.jsonl")
GRAVEYARD_RELPATH = Path(".ops/graveyard.jsonl")


@dataclass(frozen=True)
class CompiledScarRule:
    rule_id: str
    language: str
    kind: str
    pattern_or_ast_predicate: str
    severity: str
    counterexample: str
    source_pr: str
    reason: str
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES
    wave_id: str = ""
    affected_globs: list[str] = field(default_factory=list)
    title: str = ""
    created_wave_index: int = 0
    created_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledScarRule:
        if not isinstance(data, Mapping):
            raise ValueError(f"CompiledScarRule data must be a Mapping, got {type(data).__name__}")
        kwargs = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        for req in ("rule_id", "language", "kind", "pattern_or_ast_predicate", "severity"):
            val = kwargs.get(req)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"CompiledScarRule.{req} must be a non-empty string")
        if "expires_after_waves" in kwargs:
            kwargs["expires_after_waves"] = _require_nonneg_int(
                kwargs["expires_after_waves"], "expires_after_waves", min_value=0
            )
        if "created_wave_index" in kwargs:
            kwargs["created_wave_index"] = _require_nonneg_int(
                kwargs["created_wave_index"], "created_wave_index", min_value=0
            )
        if "affected_globs" in kwargs:
            globs = kwargs["affected_globs"]
            if not isinstance(globs, (list, tuple)):
                raise ValueError(
                    f"CompiledScarRule.affected_globs must be a list or tuple, got {type(globs).__name__}"
                )
            kwargs["affected_globs"] = list(globs)
        if kwargs.get("created_at_utc"):
            if _parse_utc_timestamp(kwargs["created_at_utc"]) is None:
                raise ValueError(
                    f"CompiledScarRule.created_at_utc is not a valid UTC timestamp: {kwargs['created_at_utc']!r}"
                )
        return cls(**kwargs)


def synthesize_candidate_rule(
    finding: Mapping[str, Any],
    *,
    wave_id: str,
    source_pr: str = "#0",
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    repo_root: Path | None = None,
) -> CompiledScarRule | None:
    """Translate concrete evidence only. The caller must still run the promotion gate."""
    if not isinstance(finding, Mapping):
        return None
    severity = str(finding.get("severity", "")).upper()
    if (
        severity not in ("P0", "P1")
        or str(finding.get("verdict", "FAIL")).upper() != "FAIL"
    ):
        return None
    title = str(finding.get("title") or "")
    reason = str(finding.get("reason") or finding.get("description") or title)
    code = str(finding.get("counterexample") or finding.get("snippet") or "")
    paths, scope_resolved = _resolve_finding_scope(finding, repo_root=repo_root)
    if not scope_resolved:
        return None
    language = str(
        finding.get("language") or (_language(paths[0]) if paths else "generic")
    ).lower()
    language = _LANGUAGES.get(language, language)
    source_pr = str(finding.get("source_pr") or source_pr)
    explicit = next(
        (
            key
            for key in ("ast_predicate", "regex", "pattern", "pattern_or_ast_predicate")
            if key in finding
        ),
        None,
    )
    if explicit:
        pattern = str(finding[explicit] or "")
    else:
        stripped_title, removed_title = _split_remediation_clauses(title)
        stripped_reason, removed_reason = _split_remediation_clauses(reason)
        remediation_tail = f"{removed_title}\n{removed_reason}"
        code_clean = code
        if (
            code_clean.strip()
            and remediation_tail.strip()
            and code_clean.strip() in remediation_tail
            and code_clean.strip() not in stripped_reason
            and code_clean.strip() not in stripped_title
        ):
            code_clean = ""
        context = "\n".join([stripped_title, stripped_reason, code_clean, *paths])
        snippet, tag = _example(code_clean)
        if not snippet and not code_clean:
            snippet, tag = _example(context)
        code = textwrap.dedent(snippet or code_clean).strip()
        if tag in _EXTENSIONS:
            language = tag
        if code.startswith("except") and ":" in code:
            code = "try:\n    ...\n" + code
        pattern = _infer_pattern(code, context, language)
        if not pattern:
            return None
    kind = finding.get("kind") or (
        "ast_predicate"
        if explicit == "ast_predicate" or pattern.startswith("ast:")
        else "regex"
    )
    if kind == "ast_predicate" and language == "generic":
        language = "python"
    if (
        not paths
        and pattern == "ast:import:fractalpus"
        and "hook" in (title + reason).lower()
    ):
        paths = ["hooks/**"]
    if _has_self_package_import_inversion(pattern, paths):
        return None
    raw_wave_idx = finding.get("created_wave_index")
    if raw_wave_idx is not None:
        effective_wave_index = _require_nonneg_int(
            raw_wave_idx, "created_wave_index", min_value=0
        )
    else:
        effective_wave_index = _derive_wave_index(
            wave_id,
            _require_nonneg_int(created_wave_index, "created_wave_index", min_value=0),
            repo_root,
        )
    raw_exp_waves = finding.get("expires_after_waves", expires_after_waves)
    effective_expires = _require_nonneg_int(
        raw_exp_waves, "expires_after_waves", min_value=0
    )
    created_at_utc = str(finding.get("created_at_utc") or "")
    if created_at_utc and _parse_utc_timestamp(created_at_utc) is None:
        raise ValueError(
            f"created_at_utc is not a valid UTC timestamp: {created_at_utc!r}"
        )
    identity = _digest(language, kind, pattern, severity, paths, source_pr)
    return CompiledScarRule(
        rule_id="scar-rule-" + identity[:16],
        language=language,
        kind=kind,
        pattern_or_ast_predicate=pattern,
        severity=severity,
        counterexample=code,
        source_pr=source_pr,
        reason=reason or pattern,
        wave_id=wave_id,
        affected_globs=paths,
        expires_after_waves=effective_expires,
        title=title,
        created_wave_index=effective_wave_index,
        created_at_utc=created_at_utc,
    )


_CLEAN = (
    (
        "hooks/check.py",
        """import subprocess
from pathlib import Path

def run(argv):
    from fractalpus import cli
    return subprocess.run(argv, shell=False, creationflags=flags, check=True)

process = subprocess.Popen(args, creationflags=flags)
try:
    from fractalpus.optional import probe
except ImportError:
    probe = None
if probe:
    assert probe() is not False
""",
    ),
    (
        "src/config.py",
        """import yaml
from ast import literal_eval
class Config:
    pass

data = yaml.load(stream, Loader=yaml.SafeLoader)
try:
    value = literal_eval(text)
except ValueError:
    raise
""",
    ),
    ("src/lib.rs", 'pub fn label() -> String { String::from("ready") }'),
    (
        "src/view.ts",
        "export function ready(value: string): boolean { return value.length > 0; }",
    ),
    ("README.md", "# Usage\n\nRun the tests before merging a change.\n"),
)


def self_test_scar_rule(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Exercise the same matcher used pre-PR. Globs cannot hide clean-corpus hits."""
    if not isinstance(rule, CompiledScarRule):
        rule = synthesize_candidate_rule(rule, wave_id=str(rule.get("wave_id", "")))
    reason = _invalid_pattern(rule) if rule else "not a compilable candidate"
    caught = False
    samples = []
    if rule and not reason:
        caught = (
            bool(rule.counterexample.strip())
            and next(_matches(rule, rule.counterexample), None) is not None
        )
        for path, text in (*_CLEAN, *(clean_corpus or ())):
            if rule.kind == "ast_predicate" and _language(str(path)) != "python":
                continue
            if next(_matches(rule, text), None) is not None:
                samples.append(str(path))
        if samples:
            reason = "false positives in clean corpus"
        elif not caught:
            reason = "counterexample not caught"
    return {
        "passed": caught and not samples,
        "caught_counterexample": caught,
        "false_positive_count": len(samples),
        "false_positive_samples": samples[:10],
        "rejection_reason": reason,
    }


def _read_rules(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), list):
        raw = data["rules"]
    else:
        return []
    return [row for row in raw if isinstance(row, Mapping)]


def _merge_rules(
    path: Path, promoted: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {row["rule_id"]: row for row in _read_rules(path)}
        added = []
        for row in promoted:
            old = existing.get(row["rule_id"])
            if old and old.get("wave_id") == row["wave_id"]:
                continue
            existing[row["rule_id"]] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "rules": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def _graveyard_event(
    finding: Mapping[str, Any],
    rejection: str,
    wave: str,
    pr: str,
    expires: int,
    now: str,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    paths, _ = _resolve_finding_scope(finding, repo_root=repo_root)
    title = str(finding.get("title") or finding.get("reason") or "Astra finding")
    code = str(finding.get("counterexample") or "")
    severity = finding["severity"].upper()
    fingerprint = _digest(pr, severity, title, code, paths)
    sid = "scar-" + fingerprint[:12]
    return {
        "schema_version": "2.0",
        "event": "scar",
        "scar_id": sid,
        "id": sid,
        "fingerprint": "sha256:" + fingerprint,
        "created_utc": now,
        "severity": severity,
        "source": "astra",
        "source_pr": pr,
        "wave_id": wave,
        "expires_after_waves": expires,
        "title": title,
        "symptom_pattern": title,
        "reason": finding.get("reason") or title,
        "rejection_reason": rejection,
        "counterexample": code,
        "owned_globs": paths,
        "trigger_matcher": {
            "file_globs": paths,
            "tools": [],
            "symbols": [],
            "command_regex": "",
        },
        "antibody_state": "active",
        "trust_tier": CANONICAL_UNVERIFIED_TRUST_TIER,
        "receipt_verified": False,
    }


def _append_scars(path: Path, events: list[dict[str, Any]]) -> None:
    from fractalpus.rsi._io import file_lock

    # Match graveyard_cells.file_lock's hidden sibling lock, including for custom paths.
    with file_lock(path.with_name("." + path.name)), path.open("ab") as stream:
        for event in events:
            stream.write((json.dumps(event, sort_keys=True) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())


def _read_tablets(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        raise ValueError(f"Compiled tablets store {path.name} is empty")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Compiled tablets store {path.name} contains invalid JSON") from exc
    if isinstance(data, list):
        return [row for row in data if isinstance(row, Mapping)]
    if isinstance(data, dict) and isinstance(data.get("tablets"), list):
        return [row for row in data["tablets"] if isinstance(row, Mapping)]
    raise ValueError("Expected a list or {'tablets': [...]} object")


def compile_rule_to_arrival_tablet(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compile a verified 0%-FP scar rule into a <4KB executable ArrivalTablet spec."""
    from fractalpus.epistemic.arrival_tablets import serialize_compiled_tablet

    obj = rule if isinstance(rule, CompiledScarRule) else CompiledScarRule.from_dict(rule)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    expiry_utc = (ref + timedelta(days=max(1, int(expiry_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    suffix = obj.rule_id.removeprefix("scar-rule-").upper()
    summary = (obj.title or obj.reason.splitlines()[0] if obj.reason else obj.pattern_or_ast_predicate).strip()
    raw_spec = {
        "tablet_id": f"T-ASTRA-{suffix}",
        "title": f"Astra {obj.severity} guard: {summary}",
        "severity": "BLOCKED_P0" if obj.severity == "P0" else "FALSIFIED",
        "falsifies_assumption": f"Future diffs avoid {obj.source_pr} {obj.severity} catch: {summary}",
        "expiry_utc": expiry_utc,
        "language": obj.language,
        "kind": obj.kind,
        "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
        "affected_globs": list(obj.affected_globs),
        "source_pr": obj.source_pr,
        "rule_id": obj.rule_id,
        "wave_id": obj.wave_id,
        "created_wave_index": obj.created_wave_index,
        "expires_after_waves": obj.expires_after_waves,
        "active": True,
    }
    return serialize_compiled_tablet(raw_spec)


def _merge_compiled_tablets(
    path: Path, tablets: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {row["tablet_id"]: row for row in _read_tablets(path) if isinstance(row, dict) and row.get("tablet_id")}
        added = []
        for row in tablets:
            old = existing.get(row["tablet_id"])
            if old and old.get("wave_id") == row.get("wave_id"):
                continue
            existing[row["tablet_id"]] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "tablets": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def _read_guards(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict) and isinstance(data.get("guards"), list):
        raw = data["guards"]
    else:
        return []
    return [row for row in raw if isinstance(row, Mapping)]


def _merge_compiled_guards(
    path: Path, guards: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {
            row["guard_id"]: row
            for row in _read_guards(path)
            if isinstance(row, dict) and row.get("guard_id")
        }
        added: list[dict[str, Any]] = []
        for row in guards:
            gid = row.get("guard_id")
            if not gid:
                continue
            existing[gid] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "guards": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def compile_rule_to_guard_descriptor(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    guard_kind: str = "smartscript",
    expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    now_utc: datetime | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compile a scar rule into a verified Blood or SmartScript guard descriptor."""
    if guard_kind not in ("blood", "smartscript"):
        raise ValueError(f"Unsupported guard_kind: {guard_kind!r}")
    obj = rule if isinstance(rule, CompiledScarRule) else CompiledScarRule.from_dict(rule)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)

    test = self_test_scar_rule(obj, clean_corpus=clean_corpus)
    has_reason = bool(str(obj.reason or "").strip())
    has_expiry = int(obj.expires_after_waves) > 0
    verified = bool(test["passed"]) and has_reason and has_expiry

    expires_at_utc = (ref + timedelta(days=max(1, int(expiry_days)))).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    suffix = obj.rule_id.removeprefix("scar-rule-")
    guard_id = f"guard-{'blood' if guard_kind == 'blood' else 'ss'}-{suffix}"
    summary = (
        obj.title
        or (obj.reason.splitlines()[0] if obj.reason else obj.pattern_or_ast_predicate)
    ).strip()

    descriptor: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "guard_id": guard_id,
        "guard_kind": guard_kind,
        "rule_id": obj.rule_id,
        "language": obj.language,
        "kind": obj.kind,
        "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
        "affected_globs": list(obj.affected_globs),
        "severity": obj.severity,
        "reason": obj.reason,
        "expires_after_waves": int(obj.expires_after_waves),
        "created_wave_index": int(obj.created_wave_index),
        "expires_at_utc": expires_at_utc,
        "verification_condition": (
            f"self_test_scar_rule({obj.rule_id}) -> passed=True & false_positive_count==0 "
            "& reason_non_empty & expires_after_waves>0"
        ),
        "superseded_by": None,
        "active": verified,
        "verification_receipt": {
            "verified": verified,
            "caught_counterexample": bool(test["caught_counterexample"]),
            "false_positive_count": int(test["false_positive_count"]),
            "rejection_reason": str(
                test["rejection_reason"]
                or ("" if verified else "missing_reason_or_expiry")
            ),
            "verified_at_utc": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    if guard_kind == "blood":
        safe_ident = re.sub(r"[^a-zA-Z0-9_]", "_", suffix)
        descriptor["blood_guard_expr"] = (
            f"guard scar_{safe_ident} when match({obj.kind!r}, "
            f"{obj.pattern_or_ast_predicate!r}) on {list(obj.affected_globs)!r} "
            f"-> deny({obj.severity!r}, {summary!r})"
        )
    else:
        descriptor["smartscript_step"] = {
            "step_id": guard_id,
            "op": "scar_guard_check",
            "rule_id": obj.rule_id,
            "language": obj.language,
            "kind": obj.kind,
            "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
            "affected_globs": list(obj.affected_globs),
            "severity": obj.severity,
            "on_violation": "block" if obj.severity == "P0" else "warn",
            "reason": obj.reason,
        }
    return descriptor


def _should_prune_item(
    item: Mapping[str, Any],
    *,
    id_key: str,
    require_reason: bool,
    current_wave_index: int | None,
    now_dt: datetime,
    superseded_rules: Mapping[str, str],
) -> bool:
    if not isinstance(item, Mapping):
        return True
    item_id = str(item.get(id_key) or "")
    rule_id = str(item.get("rule_id") or "")
    if item.get("superseded_by"):
        return True
    if (item_id and item_id in superseded_rules) or (
        rule_id and rule_id in superseded_rules
    ):
        return True
    if require_reason and not str(item.get("reason") or "").strip():
        return True
    raw_exp_waves = item.get("expires_after_waves")
    if raw_exp_waves is not None:
        try:
            exp_waves = _require_nonneg_int(raw_exp_waves, "expires_after_waves", min_value=1)
        except ValueError:
            return True
        if current_wave_index is not None:
            raw_created_wave = item.get("created_wave_index", 0)
            try:
                created_wave = (
                    0
                    if raw_created_wave is None
                    else _require_nonneg_int(raw_created_wave, "created_wave_index", min_value=0)
                )
            except ValueError:
                return True
            if current_wave_index - created_wave >= exp_waves:
                return True
    exp_ts = _parse_utc_timestamp(
        item.get("expires_at_utc") or item.get("expiry_utc")
    )
    if exp_ts is not None and exp_ts <= now_dt:
        return True
    return item.get("active") is False


def prune_compiled_scars_and_guards(
    repo_root: str | Path,
    *,
    current_wave_index: int | None = None,
    now_utc: datetime | None = None,
    superseded_rules: Mapping[str, str] | None = None,
    rules_path: Path | None = None,
    guards_path: Path | None = None,
    tablets_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Audit and prune obsolete, expired, missing-reason, or superseded scars/guards."""
    from fractalpus.rsi._io import append_jsonl_locked, atomic_write_json, file_lock

    root = Path(repo_root)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    now_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    superseded = dict(superseded_rules or {})
    eff_wave_idx = (
        current_wave_index
        if current_wave_index is not None
        else _resolve_current_wave_index(root)
    )

    r_path = Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    g_path = Path(guards_path) if guards_path else root / COMPILED_GUARDS_RELPATH
    t_path = Path(tablets_path) if tablets_path else root / COMPILED_TABLETS_RELPATH

    rules = _read_rules(r_path)
    guards = _read_guards(g_path)
    try:
        tablets = _read_tablets(t_path)
    except ValueError:
        tablets = []

    kept_rules: list[dict[str, Any]] = []
    pruned_rules: list[str] = []
    for row in rules:
        if _should_prune_item(
            row,
            id_key="rule_id",
            require_reason=True,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_rules.append(str(row.get("rule_id") or ""))
        else:
            kept_rules.append(row)

    kept_guards: list[dict[str, Any]] = []
    pruned_guards: list[str] = []
    for row in guards:
        if _should_prune_item(
            row,
            id_key="guard_id",
            require_reason=True,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_guards.append(str(row.get("guard_id") or ""))
        else:
            kept_guards.append(row)

    kept_tablets: list[dict[str, Any]] = []
    pruned_tablets: list[str] = []
    for row in tablets:
        if _should_prune_item(
            row,
            id_key="tablet_id",
            require_reason=False,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_tablets.append(str(row.get("tablet_id") or ""))
        else:
            kept_tablets.append(row)

    harvested_pruning: dict[str, Any] = {
        "before_count": 0,
        "after_count": 0,
        "pruned_ids": [],
        "dry_run": bool(dry_run),
    }
    try:
        from fractalpus.rsi.harvest import prune_expired_harvested_scars

        harvested_pruning = prune_expired_harvested_scars(
            root / ".ops",
            current_wave_index=eff_wave_idx,
            now_utc=ref,
            superseded_map=superseded,
            dry_run=dry_run,
        )
    except (ImportError, AttributeError):
        pass

    pruned_harvested_ids = [
        str(x) for x in (harvested_pruning.get("pruned_ids") or []) if x
    ]
    pruned_ids = [
        x
        for x in (*pruned_rules, *pruned_guards, *pruned_tablets, *pruned_harvested_ids)
        if x
    ]

    receipt = {
        "schema_version": SCHEMA_VERSION,
        "pruned_at_utc": now_iso,
        "before_counts": {
            "rules": len(rules),
            "guards": len(guards),
            "tablets": len(tablets),
            "harvested_scars": int(harvested_pruning.get("before_count", 0) or 0),
        },
        "after_counts": {
            "rules": len(kept_rules),
            "guards": len(kept_guards),
            "tablets": len(kept_tablets),
            "harvested_scars": int(harvested_pruning.get("after_count", 0) or 0),
        },
        "pruned_ids": pruned_ids,
        "pruned_rules": pruned_rules,
        "pruned_guards": pruned_guards,
        "pruned_tablets": pruned_tablets,
        "harvested_pruning": harvested_pruning,
        "reason": "strict_reason_and_expiry_pruning",
        "superseded_by": superseded,
        "dry_run": bool(dry_run),
    }

    if not dry_run:
        if pruned_rules:
            with file_lock(r_path):
                atomic_write_json(
                    r_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "rules": kept_rules,
                    },
                )
        if pruned_guards:
            with file_lock(g_path):
                atomic_write_json(
                    g_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "guards": kept_guards,
                    },
                )
        if pruned_tablets:
            with file_lock(t_path):
                atomic_write_json(
                    t_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "tablets": kept_tablets,
                    },
                )
        append_jsonl_locked(root / PRUNING_RECEIPTS_RELPATH, receipt)

    return receipt


def compile_preflight_checks(
    scars: Sequence[Any],
    *,
    min_occurrences: int = 2,
    expiry_days: int = 30,
    output_path: Path | str | None = None,
    now: datetime | str | None = None,
) -> ScarPreflightSynthesisReport:
    """Compile recurring scars into deduplicated, expiring preflight checks."""
    return synthesize_preflight_checks(
        scars,
        min_occurrences=min_occurrences,
        expiry_days=expiry_days,
        output_path=output_path,
        now=now,
    )


def evaluate_compiled_preflight_checks(
    specs: Sequence[PreflightCheckSpec | Mapping[str, Any]],
    target_text_or_path: str | Path,
    *,
    now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Evaluate active compiled preflight checks against target text or a file."""
    return evaluate_preflight_checks(specs, target_text_or_path, now=now)


def compile_preflight_s0_rule_table(
    scars: Sequence[Any],
    *,
    clean_corpus: Sequence[str] = (),
    min_cluster_hits: int = 3,
    expiry_days: int = 30,
    now_utc: datetime | str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Synthesize a hot-loadable S0 preflight rule table from >=3 identical scars."""
    from fractalpus.epistemic.scar_to_gate_synthesizer import (
        synthesize_preflight_s0_rule_table,
    )

    return synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=clean_corpus,
        min_cluster_hits=min_cluster_hits,
        expiry_days=expiry_days,
        now_utc=now_utc,
        output_path=output_path,
    )


def evaluate_preflight_s0_command(
    table_or_path: Mapping[str, Any] | Path | str,
    command: str,
    *,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Evaluate a command against a hot-loadable S0 preflight rule table in <5ms."""
    from fractalpus.epistemic.scar_to_gate_synthesizer import (
        evaluate_preflight_s0_rule_table,
    )

    return evaluate_preflight_s0_rule_table(table_or_path, command, now_utc=now_utc)
