"""Evolving project-role registry and lifecycle CLI cell (roles)."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

try:
    from fractalpus.roles import evolver as _roles_evolver  # type: ignore[import-not-found]
except ImportError:
    _roles_evolver = None  # type: ignore[assignment]

try:
    from fractalpus.roles import outcomes as _roles_outcomes  # type: ignore[import-not-found]
except ImportError:
    _roles_outcomes = None  # type: ignore[assignment]

try:
    from fractalpus.roles import registry as _roles_registry  # type: ignore[import-not-found]
except ImportError:
    _roles_registry = None  # type: ignore[assignment]

PRIORITY = 100
ROLE_SPEC_MAX_CHARS = 1200
DEFAULT_TTL_DAYS = 30
VALID_STATES = ("active", "shadow", "retired")

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _slugify(value: str) -> str:
    cleaned = _SLUG_RE.sub("-", value.strip().lower()).strip("-")
    return cleaned or "project-role"


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _roles_dir(repo_root: Path) -> Path:
    return repo_root / ".ops" / "roles"


def _outcomes_path(repo_root: Path) -> Path:
    return _roles_dir(repo_root) / "outcomes.jsonl"


def _bandit_state_path(repo_root: Path) -> Path:
    return _roles_dir(repo_root) / "bandit_state.json"


def _retired_dir(repo_root: Path) -> Path:
    return _roles_dir(repo_root) / "_retired"


def _discovery_tiers(repo_root: Path) -> list[tuple[str, Path]]:
    return [
        ("repo_ops", repo_root / ".ops" / "roles"),
        ("repo_fractalpus", repo_root / ".fractalpus" / "roles"),
        ("repo_pcp", repo_root / "pcp" / "roles"),
        ("plugin_pcp", _plugin_root() / "pcp" / "roles"),
    ]


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_lines: list[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        for line in text_lines:
            print(line)


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [
            item.strip().strip('"').strip("'")
            for item in inner.split(",")
            if item.strip()
        ]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "none"):
        return None
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    fm_raw, body = match.group(1), match.group(2)
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in fm_raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            item = _parse_yaml_scalar(stripped[2:])
            existing = meta.setdefault(current_list_key, [])
            if isinstance(existing, list):
                existing.append(str(item))
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        if not key:
            continue
        if not rest.strip():
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_yaml_scalar(rest)
    return meta, body


def _format_frontmatter(meta: dict[str, Any], body: str) -> str:
    lines: list[str] = ["---"]
    ordered_keys = (
        "role_id",
        "version",
        "state",
        "max_chars",
        "domain_globs",
        "stack_signals",
        "reason",
        "expiry_utc",
    )
    seen: set[str] = set()
    for key in ordered_keys:
        if key in meta:
            seen.add(key)
            _append_yaml_field(lines, key, meta[key])
    for key in sorted(meta.keys()):
        if key not in seen:
            _append_yaml_field(lines, key, meta[key])
    lines.append("---")
    body_clean = body.strip()
    if body_clean:
        lines.append("")
        lines.append(body_clean)
    lines.append("")
    return "\n".join(lines)


def _append_yaml_field(lines: list[str], key: str, value: Any) -> None:
    if isinstance(value, list):
        if not value:
            lines.append(f"{key}: []")
        else:
            lines.append(f"{key}:")
            for item in value:
                lines.append(f'  - "{str(item).replace(chr(34), chr(39))}"')
    elif isinstance(value, bool):
        lines.append(f"{key}: {'true' if value else 'false'}")
    elif isinstance(value, (int, float)):
        lines.append(f"{key}: {value}")
    elif value is None:
        lines.append(f"{key}: null")
    else:
        escaped = str(value).replace('"', "'")
        lines.append(f'{key}: "{escaped}"')


def _load_role_file(path: Path, tier: str) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_frontmatter(raw_text)
    role_id = str(meta.get("role_id") or path.stem).strip()
    raw_version = meta.get("version", 1)
    try:
        version = int(raw_version)
    except (TypeError, ValueError):
        version = 1
    state = str(meta.get("state") or "active").strip().lower()
    if state not in VALID_STATES:
        state = "active"
    raw_max_chars = meta.get("max_chars", ROLE_SPEC_MAX_CHARS)
    try:
        max_chars = int(raw_max_chars)
    except (TypeError, ValueError):
        max_chars = ROLE_SPEC_MAX_CHARS
    domain_globs = meta.get("domain_globs")
    if not isinstance(domain_globs, list):
        domain_globs = []
    stack_signals = meta.get("stack_signals")
    if not isinstance(stack_signals, list):
        stack_signals = []
    char_count = len(raw_text)
    effective_cap = min(ROLE_SPEC_MAX_CHARS, max_chars) if max_chars > 0 else ROLE_SPEC_MAX_CHARS
    firewall_ok = char_count <= ROLE_SPEC_MAX_CHARS and max_chars <= ROLE_SPEC_MAX_CHARS
    return {
        "role_id": role_id,
        "slug": path.stem,
        "version": version,
        "state": state,
        "max_chars": max_chars,
        "effective_max_chars": effective_cap,
        "domain_globs": [str(g) for g in domain_globs],
        "stack_signals": [str(s) for s in stack_signals],
        "reason": str(meta.get("reason") or ""),
        "expiry_utc": meta.get("expiry_utc"),
        "discovery_tier": tier,
        "path": str(path),
        "char_count": char_count,
        "firewall_ok": firewall_ok,
        "firewall_status": "ok" if firewall_ok else "violation",
        "frontmatter": meta,
        "body": body.strip(),
        "raw_text": raw_text,
    }


def _discover_roles(repo_root: Path) -> list[dict[str, Any]]:
    if _roles_registry is not None and hasattr(_roles_registry, "discover_roles"):
        discovered = _roles_registry.discover_roles(repo_root)
        if isinstance(discovered, list):
            return discovered
    found: dict[str, dict[str, Any]] = {}
    for tier, tier_dir in _discovery_tiers(repo_root):
        if not tier_dir.is_dir():
            continue
        for md_path in sorted(tier_dir.glob("*.md")):
            if not md_path.is_file():
                continue
            spec = _load_role_file(md_path, tier)
            role_id = spec["role_id"]
            if role_id not in found:
                found[role_id] = spec
    return sorted(found.values(), key=lambda r: r["role_id"])


def _load_outcomes(repo_root: Path) -> list[dict[str, Any]]:
    if _roles_outcomes is not None and hasattr(_roles_outcomes, "load_outcomes"):
        loaded = _roles_outcomes.load_outcomes(repo_root)
        if isinstance(loaded, list):
            return loaded
    path = _outcomes_path(repo_root)
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _load_bandit_state(repo_root: Path) -> dict[str, Any]:
    if _roles_outcomes is not None and hasattr(_roles_outcomes, "load_bandit_state"):
        loaded = _roles_outcomes.load_bandit_state(repo_root)
        if isinstance(loaded, dict):
            return loaded
    path = _bandit_state_path(repo_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _compute_role_metrics(
    role_id: str,
    outcomes: list[dict[str, Any]],
    bandit_state: dict[str, Any],
) -> dict[str, Any]:
    state_roles = bandit_state.get("roles", bandit_state) if isinstance(bandit_state, dict) else {}
    entry = state_roles.get(role_id, {}) if isinstance(state_roles, dict) else {}
    if not isinstance(entry, dict):
        entry = {}

    role_outcomes = [r for r in outcomes if str(r.get("role_id") or "") == role_id]
    successes = 0
    failures = 0
    scar_recurrence = 0
    for rec in role_outcomes:
        val = rec.get("reward")
        ok = rec.get("ok")
        outcome = str(rec.get("outcome") or "").lower()
        if ok is True or outcome in ("pass", "success", "win") or (
            isinstance(val, (int, float)) and val > 0.5
        ):
            successes += 1
        elif ok is False or outcome in ("fail", "failure", "loss", "scar") or (
            isinstance(val, (int, float)) and val <= 0.5
        ):
            failures += 1
        if rec.get("scar") or rec.get("scar_recurrence") or outcome == "scar":
            scar_recurrence += 1

    trials = int(entry.get("trials", successes + failures))
    alpha = float(entry.get("alpha", 1.0 + successes))
    beta = float(entry.get("beta", 1.0 + failures))
    denom = alpha + beta
    posterior_mean = float(entry.get("posterior_mean", alpha / denom if denom > 0 else 0.5))
    e_value = float(entry.get("e_value", 1.0))
    scars = int(entry.get("scar_recurrence", scar_recurrence))
    roi = round(posterior_mean, 4)

    return {
        "role_id": role_id,
        "alpha": round(alpha, 4),
        "beta": round(beta, 4),
        "posterior_mean": round(posterior_mean, 4),
        "trials": trials,
        "e_value": round(e_value, 4),
        "scar_recurrence": scars,
        "roi": roi,
        "source": "bandit_state" if entry else ("outcomes_jsonl" if role_outcomes else "prior"),
    }


def _scan_stack_and_scars(repo_root: Path) -> tuple[list[str], list[str], list[str]]:
    stack_signals: list[str] = []
    domain_globs: list[str] = []
    scar_signals: list[str] = []

    manifests: list[tuple[str, str, list[str]]] = [
        ("pyproject.toml", "python:pyproject.toml", ["**/*.py", "pyproject.toml"]),
        ("package.json", "node:package.json", ["**/*.ts", "**/*.js", "package.json"]),
        ("Cargo.toml", "rust:Cargo.toml", ["**/*.rs", "Cargo.toml"]),
        ("go.mod", "go:go.mod", ["**/*.go", "go.mod"]),
    ]
    for filename, signal, globs in manifests:
        if (repo_root / filename).is_file():
            stack_signals.append(signal)
            for glob in globs:
                if glob not in domain_globs:
                    domain_globs.append(glob)

    blood_files = sorted(repo_root.glob("*.blood"))
    if blood_files:
        stack_signals.append(f"blood:{blood_files[0].name}")
        if "*.blood" not in domain_globs:
            domain_globs.append("*.blood")

    ops_dir = repo_root / ".ops"
    if ops_dir.is_dir():
        for name in ("scars.jsonl", "scars.md", "SCARS.md"):
            scar_file = ops_dir / name
            if scar_file.is_file():
                scar_signals.append(f".ops/{name}")

    if not stack_signals:
        stack_signals.append("generic:repo")
    if not domain_globs:
        domain_globs.append("**/*")

    return stack_signals, domain_globs, scar_signals


def _build_role_draft(
    repo_root: Path,
    *,
    role_id: str | None = None,
    slug: str | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
) -> dict[str, Any]:
    stack_signals, domain_globs, scar_signals = _scan_stack_and_scars(repo_root)
    repo_slug = _slugify(repo_root.name or "project")
    resolved_slug = _slugify(slug or role_id or f"{repo_slug}-specialist")
    resolved_role_id = (role_id or resolved_slug).strip()
    expiry = _format_utc(_utc_now() + timedelta(days=max(1, int(ttl_days))))

    reason_parts = [f"S0 stack scan detected {', '.join(stack_signals)}"]
    if scar_signals:
        reason_parts.append(f"scar signals: {', '.join(scar_signals)}")
    reason = "; ".join(reason_parts)

    meta: dict[str, Any] = {
        "role_id": resolved_role_id,
        "version": 1,
        "state": "shadow",
        "max_chars": ROLE_SPEC_MAX_CHARS,
        "domain_globs": domain_globs,
        "stack_signals": stack_signals,
        "reason": reason,
        "expiry_utc": expiry,
    }
    body_lines = [
        f"# Role: {resolved_role_id}",
        "",
        "Scope: apply repository conventions for detected stack signals.",
        f"Stack: {', '.join(stack_signals)}",
    ]
    if scar_signals:
        body_lines.append(f"Scars: review {', '.join(scar_signals)} before edits.")
    body_lines.append("Guardrail: keep changes minimal, tested, and within domain globs.")
    body = "\n".join(body_lines)
    content = _format_frontmatter(meta, body)
    if len(content) > ROLE_SPEC_MAX_CHARS:
        overflow = len(content) - ROLE_SPEC_MAX_CHARS
        trimmed_body = body[: max(0, len(body) - overflow - 4)].rstrip()
        content = _format_frontmatter(meta, trimmed_body)

    target_path = _roles_dir(repo_root) / f"{resolved_slug}.md"
    return {
        "role_id": resolved_role_id,
        "slug": resolved_slug,
        "version": 1,
        "state": "shadow",
        "max_chars": ROLE_SPEC_MAX_CHARS,
        "domain_globs": domain_globs,
        "stack_signals": stack_signals,
        "scar_signals": scar_signals,
        "reason": reason,
        "expiry_utc": expiry,
        "path": str(target_path),
        "char_count": len(content),
        "firewall_ok": len(content) <= ROLE_SPEC_MAX_CHARS,
        "firewall_status": "ok" if len(content) <= ROLE_SPEC_MAX_CHARS else "violation",
        "content": content,
    }


def _handle_list(args: argparse.Namespace, repo_root: Path) -> int:
    roles = _discover_roles(repo_root)
    outcomes = _load_outcomes(repo_root)
    bandit_state = _load_bandit_state(repo_root)
    rows: list[dict[str, Any]] = []
    text_lines: list[str] = []
    for role in roles:
        metrics = _compute_role_metrics(role["role_id"], outcomes, bandit_state)
        row = {
            "role_id": role["role_id"],
            "slug": role["slug"],
            "discovery_tier": role["discovery_tier"],
            "state": role["state"],
            "version": role["version"],
            "char_count": role["char_count"],
            "max_chars": role["max_chars"],
            "firewall_ok": role["firewall_ok"],
            "firewall_status": role["firewall_status"],
            "expiry_utc": role["expiry_utc"],
            "path": role["path"],
            "roi": metrics["roi"],
            "metrics": metrics,
        }
        rows.append(row)
        text_lines.append(
            f"{row['role_id']} tier={row['discovery_tier']} state={row['state']} "
            f"v{row['version']} chars={row['char_count']}/{ROLE_SPEC_MAX_CHARS} "
            f"roi={row['roi']:.4f}"
        )
    if not text_lines:
        text_lines.append("roles list: no roles discovered")
    payload = {
        "ok": True,
        "command": "roles list",
        "repo": str(repo_root),
        "count": len(rows),
        "roles": rows,
    }
    _emit(args, payload, text_lines)
    return 0


def _handle_mint(args: argparse.Namespace, repo_root: Path) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    ttl_days = int(getattr(args, "ttl_days", DEFAULT_TTL_DAYS))
    role_id = getattr(args, "role_id", None)
    slug = getattr(args, "slug", None)

    draft = _build_role_draft(
        repo_root,
        role_id=str(role_id).strip() if role_id else None,
        slug=str(slug).strip() if slug else None,
        ttl_days=ttl_days,
    )
    if not draft["firewall_ok"]:
        raise ValueError(
            f"RoleSpecV1 firewall violation: {draft['char_count']} > {ROLE_SPEC_MAX_CHARS} chars"
        )

    target_path = Path(draft["path"])
    wrote = False
    if not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(draft["content"], encoding="utf-8")
        wrote = True

    payload = {
        "ok": True,
        "command": "roles mint",
        "repo": str(repo_root),
        "dry_run": dry_run,
        "wrote": wrote,
        **draft,
    }
    mode = "dry-run" if dry_run else "created"
    _emit(
        args,
        payload,
        [
            (f"roles mint {mode}: role_id={draft['role_id']} path={draft['path']} "
            f"chars={draft['char_count']}/{ROLE_SPEC_MAX_CHARS} "
            f"stack={','.join(draft['stack_signals'])}")
        ],
    )
    return 0


def _handle_inspect(args: argparse.Namespace, repo_root: Path) -> int:
    target_id = str(getattr(args, "role_id", "") or "").strip()
    if not target_id:
        raise ValueError("role_id is required for inspect")
    roles = _discover_roles(repo_root)
    match = next(
        (r for r in roles if r["role_id"] == target_id or r["slug"] == target_id),
        None,
    )
    if match is None:
        raise FileNotFoundError(f"Role not found: {target_id}")
    outcomes = _load_outcomes(repo_root)
    bandit_state = _load_bandit_state(repo_root)
    metrics = _compute_role_metrics(match["role_id"], outcomes, bandit_state)
    payload = {
        "ok": True,
        "command": "roles inspect",
        "repo": str(repo_root),
        "role_id": match["role_id"],
        "slug": match["slug"],
        "version": match["version"],
        "state": match["state"],
        "discovery_tier": match["discovery_tier"],
        "path": match["path"],
        "char_count": match["char_count"],
        "max_chars": ROLE_SPEC_MAX_CHARS,
        "firewall_ok": match["firewall_ok"],
        "firewall_status": match["firewall_status"],
        "domain_globs": match["domain_globs"],
        "stack_signals": match["stack_signals"],
        "reason": match["reason"],
        "expiry_utc": match["expiry_utc"],
        "metrics": metrics,
        "raw_text": match["raw_text"],
    }
    text_lines = [
        f"role_id: {match['role_id']} (v{match['version']}, {match['state']})",
        f"discovery_tier: {match['discovery_tier']}",
        f"path: {match['path']}",
        f"firewall: {match['firewall_status']} ({match['char_count']}/{ROLE_SPEC_MAX_CHARS} chars)",
        (f"metrics: alpha={metrics['alpha']} beta={metrics['beta']} "
        f"mean={metrics['posterior_mean']} trials={metrics['trials']} e_value={metrics['e_value']}"),
        "",
        match["raw_text"].rstrip(),
    ]
    _emit(args, payload, text_lines)
    return 0


def _handle_score(args: argparse.Namespace, repo_root: Path) -> int:
    filter_id = str(getattr(args, "role_id", "") or "").strip()
    roles = _discover_roles(repo_root)
    outcomes = _load_outcomes(repo_root)
    bandit_state = _load_bandit_state(repo_root)

    role_ids = [r["role_id"] for r in roles]
    state_roles = bandit_state.get("roles", bandit_state) if isinstance(bandit_state, dict) else {}
    if isinstance(state_roles, dict):
        for rid in sorted(state_roles.keys()):
            if isinstance(state_roles[rid], dict) and rid not in role_ids:
                role_ids.append(rid)
    for rec in outcomes:
        rid = str(rec.get("role_id") or "").strip()
        if rid and rid not in role_ids:
            role_ids.append(rid)

    if filter_id:
        role_ids = [rid for rid in role_ids if rid == filter_id]

    scores = [_compute_role_metrics(rid, outcomes, bandit_state) for rid in role_ids]
    text_lines = [
        f"{s['role_id']} alpha={s['alpha']:.4f} beta={s['beta']:.4f} "
        f"mean={s['posterior_mean']:.4f} trials={s['trials']} "
        f"e_value={s['e_value']:.4f} scars={s['scar_recurrence']}"
        for s in scores
    ]
    if not text_lines:
        text_lines.append("roles score: no matching roles")
    payload = {
        "ok": True,
        "command": "roles score",
        "repo": str(repo_root),
        "count": len(scores),
        "scores": scores,
    }
    _emit(args, payload, text_lines)
    return 0


def _handle_evolve(args: argparse.Namespace, repo_root: Path) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    filter_id = str(getattr(args, "role_id", "") or "").strip()

    if _roles_evolver is not None and hasattr(_roles_evolver, "evolve_roles"):
        delegated = _roles_evolver.evolve_roles(
            repo_root,
            role_id=filter_id or None,
            dry_run=dry_run,
        )
        if isinstance(delegated, dict):
            payload = {"ok": True, "command": "roles evolve", **delegated}
            _emit(args, payload, [f"roles evolve: delegated ({len(delegated.get('drafts', []))} drafts)"])
            return 0

    roles = _discover_roles(repo_root)
    candidates = [r for r in roles if r["state"] in ("active", "shadow")]
    if filter_id:
        candidates = [
            r for r in candidates if r["role_id"] == filter_id or r["slug"] == filter_id
        ]

    drafts: list[dict[str, Any]] = []
    text_lines: list[str] = []
    for role in candidates:
        next_version = int(role["version"]) + 1
        meta = dict(role["frontmatter"])
        meta["role_id"] = role["role_id"]
        meta["version"] = next_version
        meta["state"] = "shadow"
        meta["max_chars"] = min(ROLE_SPEC_MAX_CHARS, int(role["max_chars"]))
        meta["reason"] = f"S0 shadow evolution draft v{role['version']} -> v{next_version}"
        if not meta.get("expiry_utc"):
            meta["expiry_utc"] = _format_utc(_utc_now() + timedelta(days=DEFAULT_TTL_DAYS))
        content = _format_frontmatter(meta, role["body"])
        draft_path = _roles_dir(repo_root) / f"{role['slug']}.v{next_version}.shadow.md"
        wrote = False
        if not dry_run:
            draft_path.parent.mkdir(parents=True, exist_ok=True)
            draft_path.write_text(content, encoding="utf-8")
            wrote = True
        entry = {
            "role_id": role["role_id"],
            "from_version": int(role["version"]),
            "to_version": next_version,
            "state": "shadow",
            "provenance": "s0_deterministic",
            "unkeyed_status": "UNVERIFIED_OFFLINE",
            "path": str(draft_path),
            "char_count": len(content),
            "firewall_ok": len(content) <= ROLE_SPEC_MAX_CHARS,
            "wrote": wrote,
        }
        drafts.append(entry)
        text_lines.append(
            f"{entry['role_id']} v{entry['from_version']}->v{entry['to_version']} "
            f"state=shadow provenance=s0_deterministic status=UNVERIFIED_OFFLINE"
        )

    if not text_lines:
        text_lines.append("roles evolve: no eligible active/shadow roles")
    payload = {
        "ok": True,
        "command": "roles evolve",
        "repo": str(repo_root),
        "dry_run": dry_run,
        "provenance": "s0_deterministic",
        "unkeyed_status": "UNVERIFIED_OFFLINE",
        "count": len(drafts),
        "drafts": drafts,
    }
    _emit(args, payload, text_lines)
    return 0


def _handle_prune(args: argparse.Namespace, repo_root: Path) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    roles_dir = _roles_dir(repo_root)
    retired_dir = _retired_dir(repo_root)
    now = _utc_now()
    outcomes = _load_outcomes(repo_root)
    bandit_state = _load_bandit_state(repo_root)

    pruned: list[dict[str, Any]] = []
    text_lines: list[str] = []
    if roles_dir.is_dir():
        for md_path in sorted(roles_dir.glob("*.md")):
            if not md_path.is_file():
                continue
            spec = _load_role_file(md_path, "repo_ops")
            reason: str | None = None
            expiry = _parse_utc(spec.get("expiry_utc"))
            if expiry is not None and expiry < now:
                reason = f"expired ({spec['expiry_utc']})"
            elif spec["state"] == "retired":
                reason = "state=retired"
            else:
                metrics = _compute_role_metrics(spec["role_id"], outcomes, bandit_state)
                if metrics["trials"] > 0 and metrics["posterior_mean"] == 0.0:
                    reason = "zero_effective"
            if reason is None:
                continue
            dest = retired_dir / md_path.name
            moved = False
            if not dry_run:
                retired_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(md_path), str(dest))
                moved = True
            pruned.append(
                {
                    "role_id": spec["role_id"],
                    "from_path": str(md_path),
                    "to_path": str(dest),
                    "reason": reason,
                    "moved": moved,
                }
            )
            action = "would prune" if dry_run else "pruned"
            text_lines.append(f"{action} {spec['role_id']} -> {dest} ({reason})")

    if not text_lines:
        text_lines.append("roles prune: nothing to prune")
    payload = {
        "ok": True,
        "command": "roles prune",
        "repo": str(repo_root),
        "dry_run": dry_run,
        "count": len(pruned),
        "pruned": pruned,
    }
    _emit(args, payload, text_lines)
    return 0


def cmd_roles(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "roles_command", "") or "").strip()
    repo_root = Path(getattr(args, "repo", None) or ".").resolve()
    try:
        if subcmd == "list":
            return _handle_list(args, repo_root)
        if subcmd == "mint":
            return _handle_mint(args, repo_root)
        if subcmd == "inspect":
            return _handle_inspect(args, repo_root)
        if subcmd == "score":
            return _handle_score(args, repo_root)
        if subcmd == "evolve":
            return _handle_evolve(args, repo_root)
        if subcmd == "prune":
            return _handle_prune(args, repo_root)
        raise ValueError(f"Unknown roles subcommand: {subcmd!r}")
    except (ValueError, FileNotFoundError) as exc:
        _emit(
            args,
            {
                "ok": False,
                "command": f"roles {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            [f"error: {exc}"],
        )
        return 2
    except OSError as exc:
        _emit(
            args,
            {
                "ok": False,
                "command": f"roles {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            [f"error: {exc}"],
        )
        return 1


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=".", help="Repository root directory (default: .).")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def _attach_subcommands(p_roles: argparse.ArgumentParser) -> None:
    sub = p_roles.add_subparsers(dest="roles_command", required=True)

    p_list = sub.add_parser("list", help="List discovered roles with tier, state, version, and ROI.")
    _add_common_args(p_list)
    p_list.set_defaults(func=cmd_roles)

    p_mint = sub.add_parser("mint", help="Scan repo stack/scars and mint a RoleSpecV1 role file.")
    _add_common_args(p_mint)
    p_mint.add_argument("--role-id", dest="role_id", default=None, help="Explicit role identifier.")
    p_mint.add_argument("--slug", default=None, help="Filename slug under .ops/roles/.")
    p_mint.add_argument(
        "--ttl-days",
        dest="ttl_days",
        type=int,
        default=DEFAULT_TTL_DAYS,
        help=f"TTL in days for expiry_utc (default: {DEFAULT_TTL_DAYS}).",
    )
    p_mint.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview draft without writing.")
    p_mint.set_defaults(func=cmd_roles)

    p_inspect = sub.add_parser("inspect", help="Inspect a role spec, firewall status, and metrics.")
    p_inspect.add_argument("role_id", help="Role ID or filename slug to inspect.")
    _add_common_args(p_inspect)
    p_inspect.set_defaults(func=cmd_roles)

    p_score = sub.add_parser("score", help="Show Thompson/e-value posteriors and scar recurrence.")
    _add_common_args(p_score)
    p_score.add_argument("--role-id", dest="role_id", default=None, help="Filter to a single role ID.")
    p_score.set_defaults(func=cmd_roles)

    p_evolve = sub.add_parser("evolve", help="Draft shadow-verified vN -> vN+1 role evolution.")
    _add_common_args(p_evolve)
    p_evolve.add_argument("--role-id", dest="role_id", default=None, help="Filter to a single role ID.")
    p_evolve.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview draft without writing.")
    p_evolve.set_defaults(func=cmd_roles)

    p_prune = sub.add_parser("prune", help="Move expired or retired roles into .ops/roles/_retired/.")
    _add_common_args(p_prune)
    p_prune.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview moves without modifying disk.")
    p_prune.set_defaults(func=cmd_roles)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus roles",
        description="Discover, mint, inspect, score, evolve, and prune project roles.",
    )
    _attach_subcommands(parser)
    return parser


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> set[str]:
    skip = set(skip_cmds or ())
    if "roles" in skip:
        return set()
    p_roles = subparsers.add_parser(
        "roles",
        help="Discover, mint, inspect, score, evolve, and prune project roles.",
    )
    _attach_subcommands(p_roles)
    return {"roles"}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if not raw_argv or raw_argv[0] != "roles":
        return None
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return cmd_roles(args)


COMMAND_SPEC = CommandSpec(
    name="roles",
    help="Discover, mint, inspect, score, evolve, and prune project roles.",
    register_parser=register_parser,
    handler=cmd_roles,
    passthrough=True,
    dispatch=passthrough_dispatch,
    priority=PRIORITY,
)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "COMMAND_SPEC",
    "ROLE_SPEC_MAX_CHARS",
    "cmd_roles",
    "passthrough_dispatch",
    "register_parser",
)
