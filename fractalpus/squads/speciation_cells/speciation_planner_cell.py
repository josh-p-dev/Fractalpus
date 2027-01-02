"""Specialist telemetry scanning, Jev clustering, birth/split planning, and cycle orchestration."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.specialization import (
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,
)
from fractalpus.specialization._helpers import (
    _normalize_owned_glob,
    _verify_disjoint_globs,
    normalize_task_family,
    partition_files_into_disjoint_globs,
    validate_squad_blueprint_disjointness,
)
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.specialization.policy import (
    is_model_or_tier_banned,
    load_banned_models_from_config,
)
from fractalpus.squads.speciation_cells.fitness_scoring_cell import (
    compute_divergence_split_groups,
)
from fractalpus.squads.speciation_cells.lineage_store_cell import (
    persist_speciation_state,
    verify_receipt_chain_safe,
)
from fractalpus.squads.speciation_cells.models_cell import (
    EXT_TO_LANGUAGE,
    GENERIC_DIRS,
    KNOWN_MANIFESTS,
    SECURITY_TOKENS,
    SKIP_DIRS,
    WIN32_GH_TOKENS,
    JevClusteringReceipt,
    SpeciationAction,
    SpeciationReport,
    SquadFitnessMetrics,
    StackTelemetry,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    canonicalize_disjoint_globs as _canonicalize_disjoint_globs_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    derive_disjoint_builder_globs as _derive_disjoint_builder_globs_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    file_has_signal_token as _file_has_signal_token,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    slugify as _slugify,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    squad_id_for_domain as _squad_id_for_domain,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    utc_now_iso as _utc_now_iso,
)
from fractalpus.topology_ledger import canonical_json_sha256


def scan_repo_stack_telemetry_impl(repo_root: str | Path) -> StackTelemetry:
    """Walk ``repo_root`` and collect stack, manifest, language, and domain signals."""
    root = Path(repo_root).resolve()
    ext_counts: Counter[str] = Counter()
    manifests: list[str] = []
    top_dirs_set: set[str] = set()
    languages_set: set[str] = set()
    signals_set: set[str] = set()
    domain_files_mut: dict[str, list[str]] = {}
    all_rel_files: list[str] = []
    subsystem_buckets: dict[str, list[str]] = {}

    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")
            )
            cur = Path(dirpath)
            rel_dir = cur.relative_to(root)
            rel_dir_posix = "" if str(rel_dir) == "." else rel_dir.as_posix()

            if rel_dir_posix == ".github/workflows":
                manifests.append(".github/workflows")
                signals_set.add("github_workflows")

            if rel_dir_posix:
                top_part = rel_dir_posix.split("/", 1)[0]
                if not top_part.startswith("."):
                    top_dirs_set.add(top_part)

            for fname in sorted(filenames):
                rel_path = f"{rel_dir_posix}/{fname}" if rel_dir_posix else fname
                rel_lower = rel_path.lower()
                all_rel_files.append(rel_path)

                if fname in KNOWN_MANIFESTS:
                    manifests.append(rel_path)
                    signals_set.add(f"manifest:{fname.lower()}")

                ext = Path(fname).suffix.lower()
                if ext:
                    ext_counts[ext] += 1
                    lang = EXT_TO_LANGUAGE.get(ext)
                    if lang:
                        languages_set.add(lang)

                parts = rel_path.split("/")
                if len(parts) >= 2:
                    head = parts[0]
                    if head in GENERIC_DIRS and len(parts) >= 3:
                        bucket = f"{head}/{parts[1]}"
                    else:
                        bucket = head
                    if not bucket.startswith("."):
                        subsystem_buckets.setdefault(bucket, []).append(rel_path)

                if ext == ".rs" or fname == "Cargo.toml":
                    signals_set.add("rust")
                    domain_files_mut.setdefault("_rust", []).append(rel_path)
                if _file_has_signal_token(rel_lower, WIN32_GH_TOKENS):
                    signals_set.add("win32_gh")
                    domain_files_mut.setdefault("_win32_gh", []).append(rel_path)

                if fname in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
                    signals_set.add("cloudflare_workers")
                    domain_files_mut.setdefault("_cloudflare", []).append(rel_path)

                if _file_has_signal_token(rel_lower, SECURITY_TOKENS):
                    signals_set.add("security")
                    domain_files_mut.setdefault("_security", []).append(rel_path)

                if ext in (".gd", ".tscn", ".tres", ".gdshader") or fname in (
                    "project.godot",
                    "export_presets.cfg",
                ):
                    signals_set.add("godot_gdscript")
                    domain_files_mut.setdefault("_godot", []).append(rel_path)

                if ext == ".blood" or fname in ("package.blood", "blood.toml"):
                    signals_set.add("blood_native")
                    domain_files_mut.setdefault("_blood", []).append(rel_path)

    detected_domains_list: list[str] = []
    domain_files_final: dict[str, tuple[str, ...]] = {}

    rust_files = domain_files_mut.get("_rust", [])
    win32_files = domain_files_mut.get("_win32_gh", [])
    if rust_files and win32_files:
        detected_domains_list.append("rust-win32-gh-squad")
        merged = sorted(dict.fromkeys(rust_files + win32_files))
        domain_files_final["rust-win32-gh-squad"] = tuple(merged)

    cf_files = domain_files_mut.get("_cloudflare", [])
    if cf_files:
        detected_domains_list.append("cloudflare-workers-squad")
        domain_files_final["cloudflare-workers-squad"] = tuple(sorted(dict.fromkeys(cf_files)))

    if len(languages_set) >= 2:
        signals_set.add("polyglot")
        detected_domains_list.append("polyglot-swe-squad")
        domain_files_final["polyglot-swe-squad"] = tuple(sorted(all_rel_files))

    sec_files = domain_files_mut.get("_security", [])
    if sec_files:
        detected_domains_list.append("security-redteam-squad")
        domain_files_final["security-redteam-squad"] = tuple(sorted(dict.fromkeys(sec_files)))

    godot_files = domain_files_mut.get("_godot", [])
    if godot_files:
        detected_domains_list.append("godot-gdscript-squad")
        domain_files_final["godot-gdscript-squad"] = tuple(sorted(dict.fromkeys(godot_files)))

    blood_files = domain_files_mut.get("_blood", [])
    if blood_files:
        detected_domains_list.append("blood-native-squad")
        domain_files_final["blood-native-squad"] = tuple(sorted(dict.fromkeys(blood_files)))

    for bucket in sorted(subsystem_buckets):
        files_in_bucket = sorted(dict.fromkeys(subsystem_buckets[bucket]))
        if not files_in_bucket:
            continue
        leaf_name = bucket.split("/")[-1]
        if leaf_name.lower() in GENERIC_DIRS:
            continue
        squad_name = _squad_id_for_domain(leaf_name)
        if squad_name not in domain_files_final:
            detected_domains_list.append(squad_name)
            domain_files_final[squad_name] = tuple(files_in_bucket)

    return StackTelemetry(
        repo_root=str(root),
        file_count=len(all_rel_files),
        extension_counts=dict(sorted(ext_counts.items())),
        manifests=tuple(sorted(dict.fromkeys(manifests))),
        top_dirs=tuple(sorted(top_dirs_set)),
        detected_languages=tuple(sorted(languages_set)),
        detected_domains=tuple(detected_domains_list),
        domain_files=domain_files_final,
        signals=tuple(sorted(signals_set)),
        scanned_utc=_utc_now_iso(),
    )


def cluster_domains_with_jev_impl(
    telemetry: StackTelemetry,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    model: str | None = None,
    use_jev: bool | str = "auto",
    receipts_path: str | Path | None = None,
    verify_receipt_fn: Callable[[Path], bool] | None = None,
) -> JevClusteringReceipt:
    """Optionally score/cluster discovered domains via hosted Jev with receipt verification."""
    effective_model = model or HOSTED_JEV_MODEL_ID
    root = Path(repo_root).resolve()
    ledger = (
        Path(receipts_path)
        if receipts_path is not None
        else (root / ".ops" / "jev_receipts.jsonl")
    )
    verify_fn = verify_receipt_fn or verify_receipt_chain_safe

    if isinstance(use_jev, str):
        mode = use_jev.strip().lower()
        want_jev = mode in {"auto", "true", "1", "yes", "on", "hosted"}
        is_auto = mode == "auto"
    else:
        want_jev = bool(use_jev)
        is_auto = False

    if not want_jev:
        return JevClusteringReceipt(
            live_called=False,
            status="skipped_offline",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=None,
            receipt_verified=False,
            cluster_scores={},
            error=None,
        )

    if is_auto:
        try:
            from fractalpus.specialization.jev_scorer import resolve_jev_api_key

            api_key, _key_source = resolve_jev_api_key(
                root / ".ops" / "fractalpus.local.json"
            )
        except (ImportError, OSError, ValueError):
            api_key = None
        if not api_key:
            return JevClusteringReceipt(
                live_called=False,
                status="unavailable",
                model=effective_model,
                call_id=None,
                input_tokens=None,
                output_tokens=None,
                latency_ms=None,
                estimated_cost_usd=None,
                pricing_basis=HOSTED_JEV_PRICING_BASIS,
                receipts_path=str(ledger),
                receipt_verified=False,
                cluster_scores={},
                error="jev_unkeyed",
            )

    try:
        from fractalpus.jev_adapter import ask_pack
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        return JevClusteringReceipt(
            live_called=False,
            status="unavailable",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=str(ledger),
            receipt_verified=False,
            cluster_scores={},
            error=f"{type(exc).__name__}: {exc}",
        )

    domains = list(telemetry.detected_domains)
    state = {
        "task": "squad_domain_clustering",
        "repo_root": telemetry.repo_root,
        "languages": list(telemetry.detected_languages),
        "manifests": list(telemetry.manifests),
        "signals": list(telemetry.signals),
        "domains": domains,
        "outcomes_count": len(outcomes),
    }
    questions = [
        {
            "id": f"cluster_{idx}",
            "type": "noul",
            "instructions": (
                f"Should the repository maintain an autonomous specialist squad "
                f"for domain '{dom}' given languages {list(telemetry.detected_languages)}?"
            ),
        }
        for idx, dom in enumerate(domains)
    ]
    if not questions:
        questions = [
            {
                "id": "cluster_general",
                "type": "noul",
                "instructions": "Should the repository maintain a generalist software engineering squad?",
            }
        ]

    try:
        decision = ask_pack(
            state,
            questions,
            model=effective_model,
            caller_scope="fractalpus.squads.speciation",
            receipt_ledger_path=ledger,
            emit_receipt=True,
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed fallback receipt for external Jev call
        return JevClusteringReceipt(
            live_called=False,
            status="fallback",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=str(ledger),
            receipt_verified=verify_fn(ledger),
            cluster_scores={},
            error=f"{type(exc).__name__}: {exc}",
        )

    status = str(getattr(decision, "status", "unknown"))
    ok = status == "ok"
    call_id = getattr(decision, "call_id", None) if ok else None
    input_tokens = getattr(decision, "input_tokens", None)
    output_tokens = getattr(decision, "output_tokens", None)
    latency_ms = getattr(decision, "latency_ms", None)
    est_cost = (
        estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
        if ok and (input_tokens is not None or output_tokens is not None)
        else None
    )
    receipt_verified = verify_fn(ledger)

    cluster_scores: dict[str, float] = {}
    if ok:
        answers = getattr(decision, "answers", None) or {}
        if isinstance(answers, Mapping):
            for idx, dom in enumerate(domains):
                ans = answers.get(f"cluster_{idx}")
                if isinstance(ans, Mapping):
                    score = ans.get("p_yes", ans.get("score", ans.get("confidence")))
                    if isinstance(score, (int, float)) and not isinstance(score, bool):
                        cluster_scores[dom] = max(0.0, min(1.0, float(score)))
                elif isinstance(ans, (int, float)) and not isinstance(ans, bool):
                    cluster_scores[dom] = max(0.0, min(1.0, float(ans)))

    err_msg = None
    if not ok:
        err_msg = str(
            getattr(decision, "http_error_summary", None)
            or getattr(decision, "fallback_reason", None)
            or getattr(decision, "error_code", None)
            or f"jev_status_{status}"
        )

    return JevClusteringReceipt(
        live_called=bool(ok and call_id),
        status=status,
        model=str(getattr(decision, "model", None) or effective_model),
        call_id=str(call_id) if call_id else None,
        input_tokens=(
            int(input_tokens)
            if isinstance(input_tokens, int) and not isinstance(input_tokens, bool)
            else None
        ),
        output_tokens=(
            int(output_tokens)
            if isinstance(output_tokens, int) and not isinstance(output_tokens, bool)
            else None
        ),
        latency_ms=(
            float(latency_ms)
            if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool)
            else None
        ),
        estimated_cost_usd=est_cost,
        pricing_basis=HOSTED_JEV_PRICING_BASIS,
        receipts_path=str(ledger),
        receipt_verified=receipt_verified,
        cluster_scores=cluster_scores,
        error=err_msg,
    )


def birth_squad_impl(
    squad_id: str,
    *,
    domain_signature: str,
    task_families: Sequence[str] = (),
    domain_files: Sequence[str] = (),
    builder_globs: Sequence[str] = (),
    parent_squad_sha256: str = "",
    reason: str = "speciated_from_telemetry",
    state: str = "ACTIVE",
    version: str = "1.0",
    config: Mapping[str, Any] | None = None,
    emit_effect: Callable[..., Any] | None = None,
    derive_globs_fn: Callable[..., list[tuple[str, tuple[str, ...]]]] | None = None,
) -> SquadBlueprintV1:
    """Construct a firewall-verified horizontal + vertical ``SquadBlueprintV1``."""
    norm_id = _squad_id_for_domain(squad_id)
    policy = load_banned_models_from_config(config=config, is_child=True)
    banned_substrings: tuple[str, ...] = tuple(policy["banned_substrings"])
    tier_models: dict[str, str] = dict(policy["tier_models"])

    for tier_key in ("l3", "worker"):
        model_name = tier_models.get(tier_key, "")
        is_banned, ban_reason = is_model_or_tier_banned(
            model_name or tier_key,
            banned_substrings,
            is_child=True,
            config=config,
        )
        if is_banned:
            raise ValueError(
                f"Banned model policy rejected tier {tier_key!r} for squad {norm_id!r}: {ban_reason}"
            )

    families = tuple(
        dict.fromkeys(
            normalize_task_family(f, default="general")
            for f in (task_families or (norm_id.removesuffix("-squad"),))
        )
    )
    domain_label = str(domain_signature or norm_id).strip()

    if derive_globs_fn is not None:
        builder_slices = derive_globs_fn(norm_id, domain_files, explicit_globs=builder_globs)
    else:
        builder_slices = _derive_disjoint_builder_globs_impl(
            norm_id,
            domain_files,
            builder_globs,
            normalize_glob=_normalize_owned_glob,
            partition_fn=partition_files_into_disjoint_globs,
            generic_dirs=GENERIC_DIRS,
        )
    disjoint_ok, disjoint_err = _verify_disjoint_globs(builder_slices)
    if not disjoint_ok:
        raise ValueError(f"Horizontal builder globs overlap in {norm_id!r}: {disjoint_err}")

    members_list: list[SquadMemberV1] = [
        SquadMemberV1(
            slot_suffix="architect",
            base_role="architect",
            overlay_id=f"{norm_id}:architect",
            domain_focus=f"{domain_label} architecture and interface contracts",
            owned_globs=(),
            level="L3",
            instructions_delta=(
                f"Act as read-only L3 architect for {domain_label}. "
                f"Partition tasks into strictly disjoint file slices and verify interface contracts."
            ),
        )
    ]

    banned_lower = tuple(
        str(b).strip().lower() for b in banned_substrings if str(b).strip()
    )

    def _describe_glob_for_prompt(glob_pat: str) -> str:
        if "*" not in glob_pat.replace("/**", "") and "?" not in glob_pat:
            desc = glob_pat.replace("/**", " directory")
        elif "/" in glob_pat and Path(glob_pat.rstrip("/")).parent.as_posix() != ".":
            desc = f"{Path(glob_pat.rstrip('/')).parent.as_posix()} files"
        else:
            desc = "assigned files"
        desc_lower = desc.lower()
        if any(b in desc_lower for b in banned_lower):
            parent = Path(glob_pat.rstrip("/")).parent.as_posix()
            if parent and parent != "." and not any(b in parent.lower() for b in banned_lower):
                return f"{parent} directory"
            return "assigned files"
        return desc

    for suffix, globs in builder_slices:
        globs_desc = ", ".join(dict.fromkeys(_describe_glob_for_prompt(g) for g in globs))
        members_list.append(
            SquadMemberV1(
                slot_suffix=suffix,
                base_role="builder",
                overlay_id=f"{norm_id}:{suffix}",
                domain_focus=f"{domain_label} implementation ({globs_desc})",
                owned_globs=globs,
                level="worker",
                instructions_delta=(
                    f"Implement scoped changes for {domain_label} strictly within assigned files "
                    f"({globs_desc}). Keep diffs minimal, typed, and verified with tests."
                ),
            )
        )

    members_list.append(
        SquadMemberV1(
            slot_suffix="verifier",
            base_role="verifier",
            overlay_id=f"{norm_id}:verifier",
            domain_focus=f"{domain_label} independent verification",
            owned_globs=(),
            level="worker",
            instructions_delta=(
                f"Act as independent read-only verifier for {domain_label}. "
                f"Run targeted checks, inspect edge cases, and report objective pass or fail receipts."
            ),
        )
    )

    fw_receipts: list[str] = []
    for member in members_list:
        allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
            f"{norm_id}:{member.slot_suffix}",
            member.instructions_delta,
            banned_models=banned_substrings,
        )
        if not allowed:
            raise ValueError(
                f"Boundary firewall rejected {norm_id}:{member.slot_suffix}: {list(violations)}"
            )
        fw_receipts.append(receipt_sha)

    combined_fw_sha = canonical_json_sha256(
        {"squad_id": norm_id, "member_receipts": fw_receipts}
    )
    now_iso = _utc_now_iso()

    blueprint = SquadBlueprintV1(
        squad_id=norm_id,
        version=version,
        domain_signature=domain_label,
        task_families=families,
        state=state,
        topology_mode="horizontal_vertical",
        members=tuple(members_list),
        parent_squad_sha256=parent_squad_sha256,
        causal_synergy_score=0.0,
        solo_baseline_pass_rate=0.0,
        squad_pass_rate=0.0,
        evidence_count=0,
        firewall_receipt_sha256=combined_fw_sha,
        reason=reason,
        created_utc=now_iso,
        updated_utc=now_iso,
    )
    bp_valid, bp_warnings = validate_squad_blueprint_disjointness(blueprint)
    if not bp_valid:
        raise ValueError(
            f"Squad blueprint {norm_id!r} failed disjointness validation: "
            + "; ".join(bp_warnings)
        )
    if emit_effect is not None:
        emit_effect(
            action="birth_squad",
            consumer_id="squads.speciation_blueprint_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.birth_squad",
            before=f"unborn:{norm_id}",
            after=f"birthed:{norm_id}:{state}",
            receipt_id=f"birth:{norm_id}:{blueprint.blueprint_sha256[:12]}",
            effective=True,
            detail={
                "squad_id": norm_id,
                "state": state,
                "member_count": len(blueprint.members),
            },
        )
    return blueprint


def specialize_and_split_impl(
    squad: SquadBlueprintV1,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    birth_fn: Callable[..., SquadBlueprintV1],
    min_branch_evidence: int = 2,
    divergence_threshold: float = 0.25,
    config: Mapping[str, Any] | None = None,
    emit_effect: Callable[..., Any] | None = None,
) -> list[SquadBlueprintV1]:
    """Split a multi-domain squad into specialized sub-teams when outcomes diverge."""
    qualified_families, spread = compute_divergence_split_groups(
        squad,
        outcomes,
        min_branch_evidence=min_branch_evidence,
        divergence_threshold=divergence_threshold,
    )
    if not qualified_families:
        return []

    children: list[SquadBlueprintV1] = []
    base_slug = squad.squad_id.removesuffix("-squad")
    for fam in qualified_families:
        fam_slug = _slugify(fam)
        child_id = f"{base_slug}-{fam_slug}-squad"
        child_globs = _canonicalize_disjoint_globs_impl(
            [
                g
                for m in squad.members
                if m.base_role == "builder"
                for g in m.owned_globs
            ],
            normalize_glob=_normalize_owned_glob,
        )
        child = birth_fn(
            child_id,
            domain_signature=f"{squad.domain_signature}:{fam}",
            task_families=(fam,),
            builder_globs=child_globs,
            parent_squad_sha256=squad.blueprint_sha256,
            reason=f"split_from_{squad.squad_id}_spread_{round(spread, 3)}",
            state="ACTIVE",
            version="1.0",
            config=config,
        )
        children.append(child)
    if children and emit_effect is not None:
        emit_effect(
            action="specialize_and_split",
            consumer_id="squads.speciation_split_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.specialize_and_split",
            before=f"unsplit:{squad.squad_id}",
            after=f"split:{squad.squad_id}:children={len(children)}",
            receipt_id=f"split:{squad.squad_id}:{len(children)}",
            effective=True,
            detail={
                "squad_id": squad.squad_id,
                "children_count": len(children),
            },
        )
    return children


def run_speciation_cycle_impl(
    engine: Any,
    repo_root: str | Path,
    *,
    scan_fn: Callable[[str | Path], StackTelemetry],
    load_outcomes_fn: Callable[..., list[dict[str, Any]]],
    cluster_fn: Callable[..., JevClusteringReceipt],
    emit_effect: Callable[..., Any] | None = None,
    use_jev: bool | str = "auto",
    persist: bool = True,
    min_evidence: int = 3,
    min_wilson_promote: float = 0.55,
    outcomes_path: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
    store_cls: type[SpecializationStore] = SpecializationStore,
) -> SpeciationReport:
    """Run the full horizontal + vertical speciation lifecycle for ``repo_root``."""
    root = Path(repo_root).resolve()
    store_dir = root / ".ops" / "specialization"
    store = store_cls(
        store_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=root,
    )

    telemetry = scan_fn(root)
    outcomes = load_outcomes_fn(root, outcomes_path=outcomes_path)
    jev_receipt = cluster_fn(
        telemetry,
        outcomes,
        repo_root=root,
        use_jev=use_jev,
    )

    existing_squads = store.load_squads_jsonl()
    squads_by_id: dict[str, SquadBlueprintV1] = {
        s.squad_id: s for s in existing_squads
    }

    birthed_ids: list[str] = []
    promoted_ids: list[str] = []
    split_ids: list[str] = []
    actions: list[SpeciationAction] = []

    _policy = load_banned_models_from_config(config=config, is_child=True)
    _banned_subs = tuple(
        str(b).strip().lower()
        for b in (_policy.get("banned_substrings") or ())
        if str(b).strip()
    )

    for dom_squad_id in telemetry.detected_domains:
        norm_id = _squad_id_for_domain(dom_squad_id)
        if norm_id in squads_by_id:
            continue
        if _banned_subs and any(b in norm_id.lower() for b in _banned_subs):
            continue
        dom_files = telemetry.domain_files.get(dom_squad_id, ())
        fam = norm_id.removesuffix("-squad")
        new_squad = engine.birth_squad(
            norm_id,
            domain_signature=norm_id,
            task_families=(fam,),
            domain_files=dom_files,
            reason="birthed_from_repo_telemetry",
            state="ACTIVE",
            config=config,
        )
        squads_by_id[norm_id] = new_squad
        birthed_ids.append(norm_id)
        actions.append(
            SpeciationAction(
                action_type="birth",
                squad_id=norm_id,
                reason="birthed_from_repo_telemetry",
                details={"file_count": len(dom_files)},
            )
        )

    outcome_families = sorted(
        {
            normalize_task_family(r.get("task_family"), default="general")
            for r in outcomes
        }
        - {"general"}
    )
    for fam in outcome_families:
        represented = any(
            fam.lower() in {f.lower() for f in s.task_families}
            for s in squads_by_id.values()
            if s.state != "RETIRED"
        )
        if represented:
            continue
        fam_squad_id = _squad_id_for_domain(fam)
        if fam_squad_id in squads_by_id:
            continue
        if _banned_subs and any(
            b in fam_squad_id.lower() or b in fam.lower() for b in _banned_subs
        ):
            continue
        new_squad = engine.birth_squad(
            fam_squad_id,
            domain_signature=fam,
            task_families=(fam,),
            domain_files=(),
            reason="birthed_from_outcome_task_family",
            state="ACTIVE",
            config=config,
        )
        squads_by_id[fam_squad_id] = new_squad
        birthed_ids.append(fam_squad_id)
        actions.append(
            SpeciationAction(
                action_type="birth",
                squad_id=fam_squad_id,
                reason="birthed_from_outcome_task_family",
                details={"task_family": fam},
            )
        )

    fitness_by_id: dict[str, SquadFitnessMetrics] = {}
    now_iso = _utc_now_iso()
    for sid, squad in list(squads_by_id.items()):
        fit = engine.evaluate_squad_fitness(
            squad,
            outcomes,
            min_evidence=min_evidence,
            min_wilson_promote=min_wilson_promote,
        )
        fitness_by_id[sid] = fit
        if squad.state != "RETIRED" and fit.promote_eligible:
            if squad.state != "ACTIVE" or squad.evidence_count < min_evidence:
                promoted_ids.append(sid)
                actions.append(
                    SpeciationAction(
                        action_type="promote",
                        squad_id=sid,
                        reason=(
                            f"promoted(pass={fit.pass_rate:.3f},"
                            f"wilson_low={fit.wilson_ci_low:.3f},n={fit.n_attempts})"
                        ),
                        parent_squad_sha256=squad.blueprint_sha256,
                        details=fit.to_dict(),
                    )
                )
            squads_by_id[sid] = SquadBlueprintV1(
                squad_id=squad.squad_id,
                version=squad.version,
                domain_signature=squad.domain_signature,
                task_families=squad.task_families,
                state="ACTIVE",
                topology_mode=squad.topology_mode,
                members=squad.members,
                parent_squad_sha256=squad.parent_squad_sha256,
                causal_synergy_score=fit.synergy_lift,
                solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                squad_pass_rate=fit.pass_rate,
                evidence_count=fit.n_attempts,
                firewall_receipt_sha256=squad.firewall_receipt_sha256,
                reason=squad.reason,
                expiry_utc=squad.expiry_utc,
                created_utc=squad.created_utc,
                updated_utc=now_iso,
            )
        elif squad.state != "RETIRED":
            squads_by_id[sid] = SquadBlueprintV1(
                squad_id=squad.squad_id,
                version=squad.version,
                domain_signature=squad.domain_signature,
                task_families=squad.task_families,
                state=squad.state,
                topology_mode=squad.topology_mode,
                members=squad.members,
                parent_squad_sha256=squad.parent_squad_sha256,
                causal_synergy_score=fit.synergy_lift,
                solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                squad_pass_rate=fit.pass_rate,
                evidence_count=fit.n_attempts,
                firewall_receipt_sha256=squad.firewall_receipt_sha256,
                reason=squad.reason,
                expiry_utc=squad.expiry_utc,
                created_utc=squad.created_utc,
                updated_utc=now_iso,
            )

    for sid, squad in list(squads_by_id.items()):
        if squad.state == "RETIRED":
            continue
        children = engine.specialize_and_split(squad, outcomes, config=config)
        for child in children:
            if child.squad_id in squads_by_id:
                continue
            squads_by_id[child.squad_id] = child
            split_ids.append(child.squad_id)
            actions.append(
                SpeciationAction(
                    action_type="split",
                    squad_id=child.squad_id,
                    reason=child.reason,
                    parent_squad_sha256=squad.blueprint_sha256,
                    details={"parent_squad_id": sid},
                )
            )

    ordered_before_prune = [squads_by_id[k] for k in sorted(squads_by_id)]
    final_squads, pruned_ids, prune_actions = engine.prune_underperformers(
        ordered_before_prune,
        fitness_by_id,
        store=store if persist else None,
        min_evidence=min_evidence,
    )
    actions.extend(prune_actions)

    changed_ids = set(birthed_ids) | set(promoted_ids) | set(split_ids) | set(pruned_ids)
    for squad in final_squads:
        if squad.state != "RETIRED" and squad.squad_id not in changed_ids:
            actions.append(
                SpeciationAction(
                    action_type="retain",
                    squad_id=squad.squad_id,
                    reason=f"retained_state_{squad.state}",
                )
            )

    persisted_state_changed = (
        persist_speciation_state(store, existing_squads, final_squads) if persist else False
    )

    active_ids = tuple(s.squad_id for s in final_squads if s.state == "ACTIVE")
    has_real_actions = bool(birthed_ids or promoted_ids or split_ids or pruned_ids)
    cycle_effective = has_real_actions or persisted_state_changed

    if emit_effect is not None:
        emit_effect(
            action="run_speciation_cycle",
            consumer_id="squads.speciation_cycle_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.run_speciation_cycle",
            before=f"existing_squads:{len(existing_squads)}",
            after=(
                f"cycle:birthed={len(birthed_ids)}:promoted={len(promoted_ids)}"
                f":split={len(split_ids)}:pruned={len(pruned_ids)}:active={len(active_ids)}"
            ),
            receipt_id=f"cycle:{root.name}:{len(final_squads)}",
            effective=cycle_effective,
            crashed=False,
            detail={
                "birthed_count": len(birthed_ids),
                "promoted_count": len(promoted_ids),
                "split_count": len(split_ids),
                "pruned_count": len(pruned_ids),
                "active_count": len(active_ids),
                "persisted": bool(persist),
                "persisted_state_changed": persisted_state_changed,
            },
        )

    return SpeciationReport(
        schema_version="1.0",
        repo_root=str(root),
        telemetry=telemetry,
        outcomes_count=len(outcomes),
        jev_receipt=jev_receipt,
        birthed_ids=tuple(birthed_ids),
        promoted_ids=tuple(promoted_ids),
        split_ids=tuple(split_ids),
        pruned_ids=tuple(pruned_ids),
        active_squad_ids=active_ids,
        actions=tuple(actions),
        squads=tuple(final_squads),
        persisted=bool(persist),
        store_dir=str(store.store_dir),
        created_utc=_utc_now_iso(),
    )
