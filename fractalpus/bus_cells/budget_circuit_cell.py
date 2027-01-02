"""Budget ledger, GitHub issue binding, peer-swarm fairness, and CS circuit breaker cell."""

from __future__ import annotations

from ._shared import (
    _MINIMAL_MANIFEST_HINT,
    Any,
    BudgetLedger,
    BusUserError,
    CircuitConfig,
    CircuitRegistry,
    InsufficientBudgetError,
    _find_org_config,
    config_loader,
    get_org_bus,
    gh_board,
    json,
    math,
    normalize_bus_level,
    os,
    pathlib,
    record_degraded_organ,
    urllib,
)
from .quorum_backpressure_breaker_verifier import (
    verify_quorum_backpressure_breaker,
)


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.budget_circuit_cell"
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
            phase=f"bus_cells:{action}",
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


import re
import time

_ISSUE_CACHE_TTL_S = 300.0
_CLOSED_ISSUE_CACHE_TTL_S = 5.0
_HOLLOW_BODY_RE = re.compile(
    r"^\s*(?:fix\s+bug|todo|tbd|wip|pytest\s+passes|run\s+tests|update\s+code)\.?\s*$",
    re.IGNORECASE,
)
_STRUCTURED_SECTION_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s+|[-*]\s*\*\*)(?:summary|context|background|goal|scope|"
    r"user\s+story|problem\s+context|behavioral\s+acceptance\s+criteria|"
    r"architectural\s+invariants|invariants|decisions?|risks?|"
    r"acceptance\s+criteria|requirements?|deliverables?|verification|test\s+plan|non-goals?)\b",
    re.IGNORECASE,
)


def _normalize_issue_number(raw: str) -> str:
    return str(raw or "").strip().lstrip("#")


def _living_cache_dir(cwd: pathlib.Path | None = None) -> pathlib.Path:
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return pathlib.Path(env_ops) / "github_living_cache"
    base = cwd if cwd is not None else pathlib.Path.cwd()
    return base / ".ops" / "github_living_cache"


def _candidate_issue_cache_paths(
    cache_dir: pathlib.Path,
    repo: str,
    issue_num: str,
) -> list[pathlib.Path]:
    """Return unified flat and nested ``github_living_cache`` candidate paths."""
    slug = repo.replace("/", "__")
    return [
        cache_dir / f"{slug}_issue_{issue_num}.json",
        cache_dir / "issues" / f"{issue_num}.json",
        cache_dir / f"issue_{issue_num}.json",
    ]


def _extract_cache_timestamp(data: dict[str, Any], path: pathlib.Path) -> float | None:
    """Extract epoch timestamp from flat or nested living-issue cache records."""
    from datetime import datetime, timezone

    for key in ("cached_at", "fetched_at", "updated_at"):
        raw = data.get(key)
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str) and raw.strip():
            iso = raw.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    try:
        return float(path.stat().st_mtime)
    except OSError:
        return None


def _load_cached_issue(
    repo: str,
    issue_num: str,
    *,
    cwd: pathlib.Path | None = None,
    ttl_s: float = _ISSUE_CACHE_TTL_S,
    closed_ttl_s: float = _CLOSED_ISSUE_CACHE_TTL_S,
) -> dict[str, Any] | None:
    cache_dir = _living_cache_dir(cwd)
    if not cache_dir.is_dir():
        return None
    norm_repo = str(repo or "").strip().lower()
    now = time.time()
    best: tuple[float, dict[str, Any]] | None = None
    for path in _candidate_issue_cache_paths(cache_dir, repo, issue_num):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        cached_repo = str(data.get("repo") or "").strip().lower()
        if norm_repo and cached_repo and cached_repo != norm_repo:
            continue
        payload = data.get("issue") if isinstance(data.get("issue"), dict) else data
        if not isinstance(payload, dict):
            continue
        state = str(payload.get("state") or "").strip().upper()
        if not state:
            continue
        ts = _extract_cache_timestamp(data, path)
        age = (now - ts) if ts is not None else (max(float(ttl_s), float(closed_ttl_s)) + 1.0)
        eff_ttl = min(float(ttl_s), float(closed_ttl_s)) if state != "OPEN" else float(ttl_s)
        if age <= eff_ttl and (best is None or age < best[0]):
            best = (age, payload)
    return best[1] if best is not None else None


def _store_cached_issue(
    repo: str,
    issue_num: str,
    issue_data: dict[str, Any],
    *,
    cwd: pathlib.Path | None = None,
) -> None:
    try:
        cache_dir = _living_cache_dir(cwd)
        cache_dir.mkdir(parents=True, exist_ok=True)
        slug = repo.replace("/", "__")
        now = time.time()
        record = {"cached_at": now, "repo": repo, "issue": issue_data}
        encoded = json.dumps(record, indent=2)
        target = cache_dir / f"{slug}_issue_{issue_num}.json"
        target.write_text(encoded, encoding="utf-8")
        # Keep existing nested living-cache entries synchronized to avoid stale hits.
        nested_target = cache_dir / "issues" / f"{issue_num}.json"
        if nested_target.is_file():
            try:
                existing = json.loads(nested_target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
            if isinstance(existing, dict):
                existing["cached_at"] = now
                existing["repo"] = repo
                existing["issue"] = issue_data
                nested_target.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    except OSError:
        return


_GH_AUTH_401_RE = re.compile(
    r"(?:\bhttp\s*401\b|\b401\s+unauthorized\b|\bbad\s+credentials\b|\bauthentication\s+failed\b)",
    re.IGNORECASE,
)
_GH_TRANSIENT_ERR_RE = re.compile(
    r"(?:tls\s+handshake\s+timeout|i/o\s+timeout|timed\s+out|timeout|"
    r"connection\s+reset|temporary\s+failure|unexpected\s+eof|\beof\b|"
    r"ssl|http\s*50[234]\b|bad\s+gateway|service\s+unavailable|gateway\s+timeout)",
    re.IGNORECASE,
)
_GH_AUTH_LOGIN_HINT = "HTTP 401 Unauthorized — run `gh auth login` to refresh GitHub CLI credentials."


def _classify_gh_fetch_error(exc: BaseException) -> tuple[str, str | None]:
    """Classify a ``gh issue view`` error into ``auth_401``, ``transient``, or ``permanent``."""
    msg = str(exc or "")
    if _GH_AUTH_401_RE.search(msg):
        return "auth_401", _GH_AUTH_LOGIN_HINT
    if isinstance(exc, TimeoutError) or _GH_TRANSIENT_ERR_RE.search(msg):
        return "transient", None
    return "permanent", None


def _fetch_issue_metadata(
    repo: str,
    issue_num: str,
    *,
    cwd: pathlib.Path | None = None,
    ttl_s: float = _ISSUE_CACHE_TTL_S,
    closed_ttl_s: float = _CLOSED_ISSUE_CACHE_TTL_S,
    force_refresh: bool = False,
    max_attempts: int = 3,
    base_delay_s: float = 0.25,
    max_delay_s: float = 2.0,
    sleep_fn: Any = None,
) -> dict[str, Any] | None:
    cached_closed: dict[str, Any] | None = None
    if not force_refresh:
        cached = _load_cached_issue(
            repo,
            issue_num,
            cwd=cwd,
            ttl_s=ttl_s,
            closed_ttl_s=closed_ttl_s,
        )
        if cached is not None:
            cached_state = str(cached.get("state") or "").strip().upper()
            if cached_state == "OPEN":
                return cached
            # Auto-revalidate cached CLOSED/non-OPEN states once against live GH.
            cached_closed = cached
    attempts = max(1, int(max_attempts))
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    last_exc: BaseException | None = None
    last_hint: str | None = None
    data: Any = None

    for attempt in range(attempts):
        try:
            raw = gh_board.run_gh([
                "issue", "view", str(issue_num), "-R", repo,
                "--json", "number,state,title,body,labels",
            ])
            data = json.loads(raw)
            last_exc = None
            break
        except (OSError, ValueError, RuntimeError) as exc:
            last_exc = exc
            kind, hint = _classify_gh_fetch_error(exc)
            last_hint = hint
            if kind == "auth_401":
                break
            if kind == "transient" and attempt < attempts - 1:
                delay = min(float(max_delay_s), float(base_delay_s) * (2**attempt))
                if delay > 0:
                    sleeper(delay)
                continue
            break

    if last_exc is not None:
        ctx = f"{repo}#{issue_num}"
        if last_hint:
            ctx = f"{ctx} | remediation: {last_hint}"
        record_degraded_organ(
            "gh_issue_living_spec_fetch",
            last_exc,
            context=ctx,
            emit_stderr=False,
        )
        return cached_closed
    if not isinstance(data, dict):
        return cached_closed
    _store_cached_issue(repo, issue_num, data, cwd=cwd)
    return data


def _s0_evaluate_issue_spec_quality(issue_data: dict[str, Any]) -> tuple[bool, list[str]]:
    """Deterministic S0 fallback evaluator for issue living-spec quality."""
    reasons: list[str] = []
    title = str(issue_data.get("title") or "").strip()
    body = str(issue_data.get("body") or "").strip()
    if not title or _HOLLOW_BODY_RE.match(title):
        reasons.append("title is a hollow stub")
    if not body or _HOLLOW_BODY_RE.match(body) or len(body) < 40:
        reasons.append("body is missing or too short for a living spec")
    elif not _STRUCTURED_SECTION_RE.search(body):
        reasons.append("body is missing structured sections or behavioral acceptance criteria")
    return (len(reasons) == 0), reasons


def _evaluate_issue_spec_quality(issue_data: dict[str, Any]) -> tuple[bool, list[str]]:
    """Evaluate issue spec quality via spec_quality_guard.evaluate_spec_quality_s0 or S0 fallback."""
    try:
        from fractalpus.board_cells import spec_quality_guard

        title = str(issue_data.get("title") or "")
        body = str(issue_data.get("body") or "")
        raw_labels = issue_data.get("labels") or []
        labels: list[str] = []
        for item in raw_labels:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    labels.append(name)
            elif item is not None:
                name = str(item).strip()
                if name:
                    labels.append(name)
        result = spec_quality_guard.evaluate_spec_quality_s0(title, body, labels=labels)
        if isinstance(result, dict):
            return bool(result.get("passed", False)), [
                str(r) for r in (result.get("reasons") or [])
            ]
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        record_degraded_organ(
            "spec_quality_guard_fallback",
            exc,
            context="_evaluate_issue_spec_quality",
            emit_stderr=False,
        )
    return _s0_evaluate_issue_spec_quality(issue_data)


def _enforce_gh_issue_binding(
    *,
    slot: str,
    level: str,
    epic_issue: str,
    ticket_issue: str,
    parent_issue: str = "",
    no_gh_issue: bool = False,
    hotfix: bool = False,
    cwd: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """When config declares github.repo (and enforce_issue_binding is true), L1/L2 bind --epic/--issue and L3 binds --issue or --parent-issue.

    Also verifies cached/live OPEN state and living-spec quality (with L3 parent-issue
    semantic skip and ``--hotfix`` fast-lane recording ``needs:post-incident-enrichment``).
    """
    if no_gh_issue:
        return None
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2", "l3"):
        return None
    gh_cfg = config_loader.resolve_github(cwd=cwd)
    if not gh_cfg.get("enforce_issue_binding", True):
        return None
    gh_repo = str(gh_cfg.get("repo") or "").strip()
    if not gh_repo:
        return None
    has_epic = bool(str(epic_issue or "").strip())
    has_issue = bool(str(ticket_issue or "").strip())
    has_parent = bool(str(parent_issue or "").strip())
    if norm_lvl == "l3":
        if not (has_issue or has_parent):
            raise BusUserError(
                f"Refusing to launch L3 slot {slot!r} without GitHub Issue binding "
                f"(missing --issue or --parent-issue; `github.repo={gh_repo!r}`).",
                exit_code=2,
                hint=(
                    "L3 leaves inherit their parent L2/Epic issue via `--parent-issue <N>` "
                    "or bind `--issue <M>`, pass `--standalone-issue <M>` for standalone tasks, "
                    f"or pass `--no-gh-issue` strictly for repo-meta chores. {_MINIMAL_MANIFEST_HINT}"
                ),
            )
    elif not (has_epic and has_issue):
        missing = [name for flag, name in ((has_epic, "--epic"), (has_issue, "--issue")) if not flag]
        raise BusUserError(
            f"Refusing to launch {norm_lvl.upper()} slot {slot!r} without GitHub Issue binding "
            f"(missing {' and '.join(missing)}; `github.repo={gh_repo!r}`).",
            exit_code=2,
            hint=(
                "Plan on GitHub Epics & Sub-Issues via `fractalpus board` first and pass "
                "`--epic <N> --issue <M>` (`epic_issue`/`ticket_issue` in manifest; for an L1 "
                "Epic owner you may pass `--epic <N> --issue <N>`), pass `--standalone-issue <M>` "
                "for standalone tasks, or pass `--no-gh-issue` strictly for repo-meta chores. "
                f"{_MINIMAL_MANIFEST_HINT}"
            ),
        )

    target_issue_num = _normalize_issue_number(ticket_issue if has_issue else parent_issue)
    inherited_parent_only = bool(norm_lvl == "l3" and has_parent and not has_issue)
    labels_to_record: list[str] = []
    issue_data = _fetch_issue_metadata(gh_repo, target_issue_num, cwd=cwd) if target_issue_num else None

    if issue_data is not None:
        issue_state = str(issue_data.get("state") or "").strip().upper()
        if issue_state != "OPEN":
            raise BusUserError(
                f"Refusing to launch {norm_lvl.upper()} slot {slot!r}: bound GitHub issue "
                f"#{target_issue_num} in {gh_repo} is {issue_state or 'UNKNOWN'} (must be OPEN).",
                exit_code=2,
                hint=(
                    f"Reopen issue #{target_issue_num} or bind an OPEN issue via `--issue <N>` "
                    f"(or `--parent-issue <N>` for L3 leaves)."
                ),
            )
        if hotfix:
            labels_to_record.append("needs:post-incident-enrichment")
        elif not inherited_parent_only:
            spec_ok, spec_reasons = _evaluate_issue_spec_quality(issue_data)
            if not spec_ok:
                reason_str = "; ".join(spec_reasons) if spec_reasons else "living spec incomplete"
                raise BusUserError(
                    f"Refusing to launch {norm_lvl.upper()} slot {slot!r}: open issue "
                    f"#{target_issue_num} in {gh_repo} failed living-spec gate ({reason_str}).",
                    exit_code=2,
                    hint=f"Run `fractalpus board enrich --issue {target_issue_num}` before launching.",
                )
    elif hotfix:
        labels_to_record.append("needs:post-incident-enrichment")

    detail: dict[str, Any] = {
        "level": norm_lvl,
        "slot": slot,
        "repo": gh_repo,
        "issue": target_issue_num,
        "semantic_check_skipped": inherited_parent_only,
        "hotfix": bool(hotfix),
    }
    if labels_to_record:
        detail["required_labels"] = labels_to_record

    _emit_cell_decision_effect(
        action="enforce_gh_issue_binding",
        consumer_id="org_bus.issue_governance_consumer",
        activation_mechanism="scripts/org_bus.py:_enforce_gh_issue_binding",
        before="unbound_launch",
        after=f"bound:{norm_lvl}:{ticket_issue or parent_issue}",
        receipt_id=f"gh_bind:{slot}:{ticket_issue or parent_issue}",
        effective=True,
        detail=detail,
    )
    return detail


def check_peer_swarm_fairness_from_issues(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    peer_swarms: list[dict[str, Any]],
    open_issues: list[dict[str, Any]],
    allow_peer_takeover: bool = False,
) -> None:
    """Mechanically prevent poaching peer-swarm tickets OR starving peer swarms of first-class feature work."""
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2") or not peer_swarms:
        return
    issue_by_num = {str(it.get("number")): it for it in open_issues if isinstance(it, dict)}
    t_num = str(ticket_issue or "").strip()
    if t_num and t_num in issue_by_num and not allow_peer_takeover:
        t_lbs = {lb["name"] for lb in issue_by_num[t_num].get("labels", []) if isinstance(lb, dict) and "name" in lb}
        for peer in peer_swarms:
            owner_lb = str((peer or {}).get("owner_label") or "").strip()
            if owner_lb and owner_lb in t_lbs:
                pname = str(peer.get("name") or owner_lb)
                raise ValueError(
                    f"Refusing to poach peer-swarm ticket #{t_num} (labeled {owner_lb!r} for {pname}) on slot {slot!r}! "
                    "Leave peer feature lanes for the peer swarm, or pass `--allow-peer-takeover` ONLY after explicit operator reassignment."
                )
    for rep in gh_board.evaluate_peer_swarm_lanes(open_issues, peer_swarms):
        if not rep["healthy"]:
            relay_note = f" and post menu on Relay Issue #{rep['relay_issue']}" if rep.get("relay_issue") else ""
            raise ValueError(
                f"Anti-hogging gate blocked launching {norm_lvl.upper()} slot {slot!r}: peer swarm {rep['name']!r} "
                f"(`{rep['owner_label']}`) has only {rep['feature_count']}/{rep['min_ready_feature_tickets']} open first-class "
                f"feature tickets (hygiene/docs grunt work excluded!). Curate & label `>={rep['min_ready_feature_tickets']}` "
                f"high-agency `{rep['owner_label']}` feature tickets via `fractalpus board`{relay_note} BEFORE spawning more local shifts."
            )
    _emit_cell_decision_effect(
        action="check_peer_swarm_fairness_from_issues",
        consumer_id="org_bus.issue_governance_consumer",
        activation_mechanism="scripts/org_bus.py:check_peer_swarm_fairness_from_issues",
        before="unchecked_fairness",
        after=f"fairness_verified:{len(peer_swarms)}",
        receipt_id=f"fairness:{slot}:{ticket_issue}",
        effective=True,
        detail={"level": norm_lvl, "slot": slot, "peer_count": len(peer_swarms)},
    )


def _enforce_peer_swarm_fairness(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    no_gh_issue: bool = False,
    allow_peer_takeover: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    if no_gh_issue:
        return
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2"):
        return
    cfg = _find_org_config(cwd)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    peers = config_loader.resolve_peer_swarms(cfg=cfg)
    if not gh_repo or not peers:
        return
    issues = json.loads(
        gh_board.run_gh([
            "issue", "list", "-R", gh_repo, "--state", "open", "--limit", "100",
            "--json", "number,title,labels",
        ])
    )
    ob = get_org_bus()
    ob.check_peer_swarm_fairness_from_issues(
        slot=slot,
        level=level,
        ticket_issue=ticket_issue,
        peer_swarms=peers,
        open_issues=issues,
        allow_peer_takeover=allow_peer_takeover,
    )


_CS_CIRCUIT_NAME = "conversation_service"
_CS_CIRCUIT_REGISTRY: Any | None = None
if CircuitRegistry is not None and CircuitConfig is not None:
    _CS_CIRCUIT_REGISTRY = CircuitRegistry()
    _CS_CIRCUIT_REGISTRY.register(
        _CS_CIRCUIT_NAME,
        CircuitConfig.for_operation(
            failure_threshold=5,
            timeout_s=30.0,
            half_open_max_calls=2,
            permanent_threshold=10,
            rate_limit_base_backoff_s=1.0,
            rate_limit_max_backoff_s=60.0,
        ),
    )


def resolve_budget_ledger_path(ops_runtime_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    """Resolve the SQLite-WAL BudgetLedger database path."""
    env_path = os.environ.get("FRACTALPUS_BUDGET_LEDGER_DB", "").strip()
    if env_path:
        return pathlib.Path(env_path)
    if ops_runtime_dir is not None and str(ops_runtime_dir).strip():
        return pathlib.Path(ops_runtime_dir) / "budget_ledger.db"
    return pathlib.Path(".ops") / "budget_ledger.db"


def get_budget_ledger(
    ops_runtime_dir: pathlib.Path | str | None = None,
    *,
    default_cap_usd: float = 100.0,
) -> Any | None:
    """Open or create the SQLite-WAL BudgetLedger (fail-open returning None on error)."""
    if BudgetLedger is None:
        return None
    try:
        ob = get_org_bus()
        db_path = ob.resolve_budget_ledger_path(ops_runtime_dir)
        return BudgetLedger(db_path, default_cap_usd=default_cap_usd)
    except Exception as exc:
        record_degraded_organ(
            "budget_ledger",
            exc,
            context="get_budget_ledger",
            ops_dir=ops_runtime_dir,
        )
        return None


def budget_reserve_launch(
    agent_id: str,
    *,
    scope_key: str = "org_bus",
    estimated_usd: float = 0.05,
    lease_ttl_s: float = 300.0,
    ops_runtime_dir: pathlib.Path | str | None = None,
    ledger: Any | None = None,
) -> tuple[Any | None, Any | None]:
    """Reserve a budget lease before launching a conversation.

    Fail-open on infrastructure errors (returning ``(ledger_or_None, None)``),
    but re-raises :class:`InsufficientBudgetError` when an explicit cap is exceeded.
    """
    ob = get_org_bus()
    active_ledger = ledger if ledger is not None else ob.get_budget_ledger(ops_runtime_dir)
    if active_ledger is None:
        return None, None
    try:
        handle = active_ledger.reserve(
            str(agent_id or "org_bus"),
            str(scope_key or "org_bus"),
            float(estimated_usd),
            float(lease_ttl_s),
        )
        if handle is not None:
            res_id = str(getattr(handle, "reservation_id", "") or handle)
            _emit_cell_decision_effect(
                action="budget_reserve_launch",
                consumer_id="org_bus.budget_lease_consumer",
                activation_mechanism="scripts/org_bus.py:budget_reserve_launch",
                before="unreserved",
                after=f"reserved:{res_id}",
                receipt_id=res_id,
                effective=True,
                ops_dir=ops_runtime_dir,
                detail={
                    "agent_id": str(agent_id or "org_bus"),
                    "scope_key": str(scope_key or "org_bus"),
                    "estimated_usd": float(estimated_usd),
                },
            )
        return active_ledger, handle
    except Exception as exc:
        if (
            (InsufficientBudgetError is not None and isinstance(exc, InsufficientBudgetError))
            or type(exc).__name__ == "InsufficientBudgetError"
        ):
            raise
        record_degraded_organ(
            "budget_ledger",
            exc,
            context=f"budget_reserve_launch:{agent_id}",
            ops_dir=ops_runtime_dir,
        )
        return active_ledger, None


def budget_finalize_launch(
    ledger: Any | None,
    handle: Any | None,
    *,
    ok: bool,
    actual_usd: float | None = None,
    reason: str = "",
) -> dict[str, Any] | None:
    """Commit or roll back a budget reservation lease.

    Accepts a ``ReservationHandle``, a raw ``reservation_id`` string, or ``None``.
    Returns a JSON-safe receipt dict or ``None`` (fail-open on unexpected errors).
    """
    if ledger is None or handle is None:
        return None
    if isinstance(handle, str):
        res_id = handle.strip()
        default_est = 0.0
    else:
        res_id = str(getattr(handle, "reservation_id", "") or "").strip()
        default_est = float(getattr(handle, "estimated_usd", 0.0) or 0.0)
    if not res_id:
        return None
    try:
        if ok:
            eff_actual = float(actual_usd) if actual_usd is not None else default_est
            receipt = ledger.commit(res_id, eff_actual)
            receipt_dict: dict[str, Any] = {
                "action": "commit",
                "reservation_id": str(getattr(receipt, "reservation_id", res_id)),
                "scope_key": str(getattr(receipt, "scope_key", "")),
                "estimated_usd": float(getattr(receipt, "estimated_usd", default_est)),
                "actual_usd": float(getattr(receipt, "actual_usd", eff_actual)),
                "overage_usd": float(getattr(receipt, "overage_usd", 0.0)),
                "refund_usd": float(getattr(receipt, "refund_usd", 0.0)),
                "spent_usd_after": float(getattr(receipt, "spent_usd_after", 0.0)),
                "window_id": str(getattr(receipt, "window_id", "")),
            }
        else:
            rolled_back = bool(ledger.rollback(res_id, reason=str(reason or "")))
            receipt_dict = {
                "action": "rollback",
                "reservation_id": res_id,
                "rolled_back": rolled_back,
                "reason": str(reason or ""),
            }
            _emit_cell_decision_effect(
                action="budget_finalize_launch",
                consumer_id="org_bus.budget_lease_consumer",
                activation_mechanism="scripts/org_bus.py:budget_finalize_launch",
                before="reserved",
                after="finalized:rollback" if rolled_back else "rollback_noop",
                receipt_id=res_id,
                effective=rolled_back,
                crashed=False,
                detail={"finalize_action": receipt_dict["action"], "ok": bool(ok)},
            )
            return receipt_dict
        _emit_cell_decision_effect(
            action="budget_finalize_launch",
            consumer_id="org_bus.budget_lease_consumer",
            activation_mechanism="scripts/org_bus.py:budget_finalize_launch",
            before="reserved",
            after=f"finalized:{receipt_dict['action']}",
            receipt_id=res_id,
            effective=True,
            crashed=False,
            detail={"finalize_action": receipt_dict["action"], "ok": bool(ok)},
        )
        return receipt_dict
    except Exception as exc:
        record_degraded_organ(
            "budget_ledger",
            exc,
            context=f"budget_finalize_launch:{res_id}",
        )
        return None


def get_budget_ledger_summary(
    ops_runtime_dir: pathlib.Path | str | None = None,
    *,
    scope_key: str = "org_bus",
    ledger: Any | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe snapshot dict of the BudgetLedger state."""
    ob = get_org_bus()
    db_path = ob.resolve_budget_ledger_path(ops_runtime_dir)
    owns_ledger = False
    active_ledger = ledger
    if active_ledger is None:
        active_ledger = ob.get_budget_ledger(ops_runtime_dir)
        owns_ledger = active_ledger is not None
    if active_ledger is None:
        return {
            "available": False,
            "db_path": str(db_path),
            "scope_key": scope_key,
            "error": "BudgetLedger unavailable",
        }
    try:
        snap = active_ledger.snapshot(scope_key)
        return {
            "available": True,
            "db_path": str(db_path),
            "scope_key": str(getattr(snap, "scope_key", scope_key)),
            "window_id": str(getattr(snap, "window_id", "")),
            "cap_usd": float(getattr(snap, "cap_usd", 0.0)),
            "spent_usd": float(getattr(snap, "spent_usd", 0.0)),
            "active_reserved_usd": float(getattr(snap, "active_reserved_usd", 0.0)),
            "available_usd": float(getattr(snap, "available_usd", 0.0)),
        }
    except Exception as exc:
        record_degraded_organ(
            "budget_ledger",
            exc,
            context=f"get_budget_ledger_summary:{scope_key}",
            ops_dir=ops_runtime_dir,
        )
        return {
            "available": False,
            "db_path": str(db_path),
            "scope_key": scope_key,
            "error": str(exc),
        }
    finally:
        if owns_ledger and active_ledger is not None:
            try:
                active_ledger.close()
            except Exception as exc:
                record_degraded_organ(
                    "budget_ledger",
                    exc,
                    context="get_budget_ledger_summary.close",
                    ops_dir=ops_runtime_dir,
                )


def get_cs_circuit_registry() -> Any | None:
    """Return the module-level ConversationService CircuitRegistry."""
    return _CS_CIRCUIT_REGISTRY


def reset_cs_circuit_registry() -> None:
    """Reset the ConversationService circuit breaker state back to CLOSED."""
    if _CS_CIRCUIT_REGISTRY is not None:
        _CS_CIRCUIT_REGISTRY.reset(_CS_CIRCUIT_NAME)


def get_cs_circuit_summary() -> dict[str, Any]:
    """Return a JSON-safe snapshot of the ConversationService circuit breaker."""
    if _CS_CIRCUIT_REGISTRY is None:
        return {
            "available": False,
            "name": _CS_CIRCUIT_NAME,
            "state": "unavailable",
            "consecutive_failures": 0,
            "half_open_in_flight": 0,
            "permanently_failed": False,
            "cooldown_remaining_s": 0.0,
            "key_states": {},
        }
    try:
        snap = _CS_CIRCUIT_REGISTRY.snapshot(_CS_CIRCUIT_NAME)
        state_val = getattr(snap, "state", "unknown")
        state_str = state_val.value if hasattr(state_val, "value") else str(state_val)
        return {
            "available": True,
            "name": str(getattr(snap, "name", _CS_CIRCUIT_NAME)),
            "state": state_str,
            "consecutive_failures": int(getattr(snap, "consecutive_failures", 0)),
            "half_open_in_flight": int(getattr(snap, "half_open_in_flight", 0)),
            "permanently_failed": bool(getattr(snap, "permanently_failed", False)),
            "cooldown_remaining_s": float(getattr(snap, "cooldown_remaining_s", 0.0)),
            "key_states": dict(getattr(snap, "key_states", {}) or {}),
        }
    except Exception as exc:
        record_degraded_organ(
            "cs_circuit_breaker",
            exc,
            context="get_cs_circuit_summary",
        )
        return {
            "available": False,
            "name": _CS_CIRCUIT_NAME,
            "error": str(exc),
        }


def _parse_retry_after_header(exc: urllib.error.HTTPError) -> float | None:
    """Extract a numeric Retry-After header (in seconds) from an HTTPError if present."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception as hdr_exc:
        record_degraded_organ(
            "http_retry_after",
            hdr_exc,
            context="_parse_retry_after_header",
            emit_stderr=False,
        )
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def run_quorum_backpressure_breaker_check(
    *,
    circuit_name: str = _CS_CIRCUIT_NAME,
    failure_threshold: int = 3,
    timeout_s: float = 30.0,
    half_open_max_calls: int = 2,
    success_threshold: int = 2,
    retry_after_s: float = 12.0,
    seed: int = 42,
    verified_at_utc: str | None = None,
) -> dict[str, Any]:
    """Run the quorum backpressure breaker verifier and return its JSON-safe report dict."""
    report = verify_quorum_backpressure_breaker(
        circuit_name=circuit_name,
        failure_threshold=failure_threshold,
        timeout_s=timeout_s,
        half_open_max_calls=half_open_max_calls,
        success_threshold=success_threshold,
        retry_after_s=retry_after_s,
        seed=seed,
        verified_at_utc=verified_at_utc,
    )
    return report.to_dict()
