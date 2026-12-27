"""Build public Rev-56 / #368 FOOM receipts from committed sources and optional JSON.

Receipt formats (UTF-8, optional fields):
  releases: GitHub release array or {"releases": [{"tag_name": ...}],
             "ci_wall_time_seconds": {"before": number, "after": number}}
  blood-bench: {"hook_latency_ms": {"before": number, "after": number},
                "crate_count": integer, "latency_ms": number, "status": string}
  crucible: {"passed": boolean} (Axis C), and/or {"holdout": {
             "clusters": 24, "arms": 5, "verdict": string}}, and/or
             {"live_crucible": {...}} or top-level live crucible keys.
  live-crucible-json: normalized live 5-arm crucible JSON with mode
             ("train"|"holdout"), live, model, holdout_seal_sha256, verdict,
             confirmatory_valid, arms, contrasts, pillars, clusters,
             and organ_receipts.
  A standalone holdout object is also accepted. Only supply measured runs.
"""

import argparse
from datetime import datetime, timezone
import getpass
import html
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
PENDING = "PENDING / NOT YET MEASURED"
DEFAULT_SINCE = "2026-12-24T00:00:00Z"
E_VALUE_THRESHOLD = 20.0
ARMS = ("A", "B", "C", "D", "E")
DEFAULT_ARM_LABELS = {
    "A": "Arm A · Baseline",
    "B": "Arm B · Treatment",
    "C": "Arm C · Ablation C",
    "D": "Arm D · Ablation D",
    "E": "Arm E · Control E",
}
CONTRAST_KEYS = ("B-A", "B-E", "B-C", "D-A")
PILLAR_KEYS = (
    "unfamiliar_oss",
    "hidden_mechanism_world",
    "astra_counterexample_trap",
)
PILLAR_LABELS = {
    "unfamiliar_oss": "Pillar A: Unfamiliar OSS",
    "hidden_mechanism_world": "Pillar B: Hidden-Mechanism World",
    "astra_counterexample_trap": "Pillar C: Astra Counterexample Trap",
}
LIVE_CRUCIBLE_HINT_KEYS = (
    "contrasts",
    "pillars",
    "clusters",
    "organ_receipts",
    "per_arm",
    "per_pillar",
    "per_cluster",
)
SPLIT_TRAIN_LABEL = "Train (Live-Verified Exploratory)"
SPLIT_HOLDOUT_SEALED_LABEL = "Holdout (12-Cluster Cryptographically Sealed — Ready)"

OCTOPUS = """⠀⠀⠀⠀⠀⠀⣠⣴⣶⣿⣿⣶⣦⣄⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣸⣿⣿⣿⣿⣿⣿⣿⣿⣇⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣿⣿⡏⢁⣿⣿⡈⢹⣿⣿⠀⠀⠀⠀⠀
⠀⠀⢀⣠⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⣄⡀⠀⠀
⠘⠿⠛⣁⣴⠟⢡⣿⠋⣿⣿⠙⣿⡌⠻⣦⣈⠛⠿⠃
⠀⠻⠿⠛⢁⣴⠟⠁⣰⠏⠹⣆⠈⠻⣦⡈⠛⠿⠟⠀
⠀⠀⠀⠀⠈⠁⠀⠘⠋⠀⠀⠙⠃⠀⠈⠁⠀⠀⠀⠀
             F O O M"""

PRIVATE = re.compile(
    r"/+(?:users|home|root|private/var/folders|mnt/[a-z]/users)(?:/+|$)"
    r"|\.ops/+captures\b|file://|[a-z]:/+|-----BEGIN [\w ]*PRIVATE KEY"
    r"|(?:gh[pousr]_|github_pat_|\bsk[-_]|rk_live_|glpat-|xox[baprs]-|"
    r"AKIA|ASIA|AIza|npm_|pypi-|hf_|ya29\.|eyJ[\w-]+\.)"
    r"|\b(?:bearer|basic)\s+[a-z0-9+/_.=-]+"
    r"|(?:api[_ -]?key|secret(?:[_ -]?key)?|password|passwd|token|authorization|access_key_id)"
    r"""['"]?\s*[:=]\s*['"]?\S|://[^/\s]+:[^/\s]+@""",
    re.I,
)


def assert_public_privacy_clean(text: str) -> None:
    """Reject leaks without echoing the offending text into build logs."""
    for _ in range(3):
        text = html.unescape(unquote(text))
    text = re.sub(r"\\u00([0-9a-fA-F]{2})", lambda m: chr(int(m[1], 16)), text)
    text = unicodedata.normalize("NFKC", text).replace("\\", "/")
    names = {
        getpass.getuser(),
        Path.home().name,
        os.getenv("USERNAME"),
        os.getenv("USER"),
    }
    if PRIVATE.search(text) or any(
        name and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.I)
        for name in names
    ):
        raise ValueError("public privacy check failed")


def git(*args, data=None):
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def inventory(revision):
    """Count physical lines in committed blobs, independent of checkout EOLs."""
    paths = {}
    for entry in git("ls-tree", "-rz", revision).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        if meta.startswith(b"100") and path.endswith((b".blood", b".py")):
            paths[path] = meta.split()[-1]
    stream = io.BytesIO(
        git("cat-file", "--batch", data=b"\n".join(paths.values()) + b"\n")
    )
    counts = {b"blood": 0, b"py": 0}
    crates = None
    for path, oid in paths.items():
        actual, kind, size = stream.readline().split()
        blob = stream.read(int(size))
        if actual != oid or kind != b"blob" or stream.read(1) != b"\n":
            raise ValueError("invalid Git blob")
        counts[path.rsplit(b".", 1)[1]] += blob.count(b"\n") + int(
            bool(blob) and not blob.endswith(b"\n")
        )
        if path == b"fractalpus-native/workspace.blood":
            members = re.search(rb"members:\s*\[([^]]+)\]", blob)
            if members:
                dirs = set(re.findall(rb'"([^"]+)"', members[1])) - {b"."}
                crates = sum(
                    b"fractalpus-native/" + d + b"/package.blood" in paths for d in dirs
                )
    return counts, crates


def load(path, default):
    if path is None:
        return default
    raw = path.read_text(encoding="utf-8-sig")
    assert_public_privacy_clean(raw)
    parsed = json.loads(raw)
    assert_public_privacy_clean(json.dumps(parsed, ensure_ascii=False))
    return parsed


def holdout_verdict(report):
    arms = report.get("arms_executed", report.get("arms", report.get("arm_summaries")))
    if isinstance(arms, (dict, list)):
        arms = len(arms) if set(arms) == set("ABCDE") else None
    clusters = report.get("independent_clusters", report.get("clusters"))
    verdict = report.get("verdict")
    if (
        clusters != 24
        or arms != 5
        or report.get("dry_run")
        or report.get("max_independent_clusters", 24) < 24
        or report.get("effective") == 0
        or report.get("confirmatory_valid") is False
        or report.get("mode", "live") not in ("live", "measured", "holdout")
        or report.get("status", "completed") not in ("completed", "complete", "ok")
        or not verdict
    ):
        return PENDING
    if not re.fullmatch(r"[A-Z][A-Z0-9_ -]{0,79}", verdict):
        raise ValueError("invalid verdict")
    return verdict


def check_duration(value):
    if value is not None and (
        type(value) not in (int, float) or not math.isfinite(value) or value < 0
    ):
        raise ValueError("invalid timing")


def timing(receipt, field, unit):
    pair = receipt.get(field, {})
    values = [pair.get(key) for key in ("before", "after")]
    for value in values:
        check_duration(value)
    if values == [None, None]:
        return PENDING, []
    return (
        " → ".join(PENDING if x is None else f"{x} {unit}" for x in values),
        [] if None in values else values,
    )


def _strip_control(text: str) -> str:
    cleaned = []
    for ch in text:
        if ch in ("\r", "\n", "\t"):
            cleaned.append(" ")
        elif not unicodedata.category(ch).startswith("C"):
            cleaned.append(ch)
    return "".join(cleaned)


def _clean_text(value, default="", max_len=160, strict_table=False):
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("expected string")
    if strict_table and any(c in value for c in ("|", "\n", "\r")):
        raise ValueError("disallowed table delimiter in field")
    text = _strip_control(value).replace("|", "/")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip()
    return text or default


def _clean_id(value, max_len=80):
    if not isinstance(value, str):
        raise ValueError("invalid identifier")
    if any(c in value for c in ("|", "\n", "\r")) or any(
        unicodedata.category(c).startswith("C") for c in value
    ):
        raise ValueError("invalid control or delimiter in identifier")
    text = value.strip()
    if not text or len(text) > max_len or not re.fullmatch(r"[\w./:-]+", text):
        raise ValueError("invalid identifier characters")
    return text


def _clean_verdict(value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid verdict")
    text = _strip_control(value).strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9_ -]{0,79}", text):
        raise ValueError("invalid verdict format")
    return text


def _clean_sha256(value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid seal hash")
    text = value.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{12,64}", text):
        raise ValueError("invalid seal hash format")
    return text


def _finite_float(value, non_neg=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected finite number")
    num = float(value)
    if not math.isfinite(num) or (non_neg and num < 0):
        raise ValueError("invalid numeric value")
    return num


def _non_neg_int(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("expected non-negative integer")
    return value


def _optional_bool(value):
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError("expected boolean")
    return value


def _extract_live_crucible_raw(crucible, explicit_live):
    if explicit_live is not None:
        if not isinstance(explicit_live, dict):
            raise ValueError("live crucible JSON must be an object")
        nested = explicit_live.get("live_crucible")
        return nested if isinstance(nested, dict) else explicit_live
    if not isinstance(crucible, dict):
        return None
    if isinstance(crucible.get("live_crucible"), dict):
        return crucible["live_crucible"]
    if isinstance(crucible.get("arms"), dict) and any(
        key in crucible for key in LIVE_CRUCIBLE_HINT_KEYS
    ):
        return crucible
    return None


def normalize_live_crucible(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("live crucible must be an object")
    mode_raw = raw.get("mode", "train")
    if mode_raw is None:
        mode = "train"
    elif isinstance(mode_raw, str):
        mode = mode_raw.strip().lower()
    else:
        raise ValueError("invalid live crucible mode")
    if mode not in ("train", "holdout"):
        raise ValueError("live crucible mode must be train or holdout")

    is_dry = bool(raw.get("dry_run"))
    live_flag = _optional_bool(raw.get("live"))
    live = bool(live_flag) and not is_dry
    model = _clean_text(raw.get("model"), default="", max_len=120)
    seal = _clean_sha256(raw.get("holdout_seal_sha256"))
    verdict = _clean_verdict(raw.get("verdict"))
    confirmatory_valid = _optional_bool(raw.get("confirmatory_valid"))
    if confirmatory_valid is None:
        confirmatory_valid = mode == "holdout" and live

    arms = {}
    raw_per_arm = raw.get("per_arm")
    raw_arms = raw.get("arms")
    if raw_per_arm is not None:
        if not isinstance(raw_per_arm, dict):
            raise ValueError("per_arm must be an object")
        arm_source = raw_per_arm
    elif raw_arms is not None:
        if not isinstance(raw_arms, dict):
            raise ValueError("arms must be an object")
        arm_source = raw_arms
    else:
        arm_source = None
    if arm_source is not None:
        for key in ARMS:
            entry = arm_source.get(key)
            if not isinstance(entry, dict):
                continue
            pass_count = _non_neg_int(entry.get("pass_count"))
            total_clusters = _non_neg_int(
                entry.get("total_clusters")
                if entry.get("total_clusters") is not None
                else entry.get("n_clusters")
            )
            pass_rate = _finite_float(entry.get("pass_rate"), non_neg=True)
            if pass_rate is not None:
                if pass_rate > 100.0:
                    raise ValueError("pass_rate out of range")
                if pass_rate > 1.0:
                    pass_rate = pass_rate / 100.0
            elif pass_count is not None and total_clusters and total_clusters > 0:
                pass_rate = pass_count / total_clusters
            arms[key] = {
                "label": _clean_text(
                    entry.get("label"), default=DEFAULT_ARM_LABELS[key], max_len=96
                ),
                "pass_count": pass_count,
                "total_clusters": total_clusters,
                "pass_rate": round(pass_rate, 6) if pass_rate is not None else None,
                "total_tokens": _non_neg_int(entry.get("total_tokens")),
                "total_usd": _finite_float(entry.get("total_usd"), non_neg=True),
                "mean_latency_ms": _finite_float(
                    entry.get("mean_latency_ms"), non_neg=True
                ),
            }

    contrasts = {}
    raw_contrasts = raw.get("contrasts")
    if raw_contrasts is not None:
        if not isinstance(raw_contrasts, dict):
            raise ValueError("contrasts must be an object")
        normalized_keys = {}
        for k, v in raw_contrasts.items():
            if isinstance(k, str):
                norm_k = k.replace("–", "-").replace("—", "-").replace(" ", "").upper()
                normalized_keys[norm_k] = v
        for key in CONTRAST_KEYS:
            entry = normalized_keys.get(key)
            if not isinstance(entry, dict):
                continue
            contrasts[key] = {
                "e_value": _finite_float(entry.get("e_value"), non_neg=True),
                "mean": _finite_float(entry.get("mean"), non_neg=False),
                "lower": _finite_float(entry.get("lower"), non_neg=False),
                "upper": _finite_float(entry.get("upper"), non_neg=False),
            }

    pillars = {}
    raw_pillars = raw.get("pillars")
    if raw_pillars is None:
        raw_pillars = raw.get("per_pillar")
    if raw_pillars is not None:
        if not isinstance(raw_pillars, dict):
            raise ValueError("pillars must be an object")
        for pkey in PILLAR_KEYS:
            pentry = raw_pillars.get(pkey)
            if not isinstance(pentry, dict):
                continue
            default_total = _non_neg_int(
                pentry.get("total_clusters")
                if pentry.get("total_clusters") is not None
                else pentry.get("n_clusters")
            )
            arm_source_p = (
                pentry.get("arms") if isinstance(pentry.get("arms"), dict) else pentry
            )
            arm_map = {}
            for akey in ARMS:
                aentry = arm_source_p.get(akey)
                if not isinstance(aentry, dict):
                    continue
                passed_val = _non_neg_int(
                    aentry.get("passed")
                    if aentry.get("passed") is not None
                    else aentry.get("pass_count")
                )
                total_val = _non_neg_int(
                    aentry.get("total")
                    if aentry.get("total") is not None
                    else (
                        aentry.get("total_clusters")
                        if aentry.get("total_clusters") is not None
                        else (
                            aentry.get("n_clusters")
                            if aentry.get("n_clusters") is not None
                            else default_total
                        )
                    )
                )
                arm_map[akey] = {
                    "passed": passed_val,
                    "total": total_val,
                }
            pillars[pkey] = arm_map

    clusters = []
    raw_clusters = raw.get("clusters")
    raw_per_cluster = raw.get("per_cluster")
    if raw_clusters is not None:
        if not isinstance(raw_clusters, list):
            raise ValueError("clusters must be a list")
        if len(raw_clusters) > 200:
            raise ValueError("too many cluster entries")
        for item in raw_clusters:
            if not isinstance(item, dict):
                raise ValueError("cluster entry must be an object")
            cid = _clean_id(item.get("id"))
            pillar_val = _clean_text(item.get("pillar"), default="unknown", max_len=64)
            split_raw = _clean_text(item.get("split"), default=mode, max_len=24).lower()
            split_val = split_raw if split_raw in ("train", "holdout") else mode
            raw_carms = item.get("arms") or {}
            if not isinstance(raw_carms, dict):
                raise ValueError("cluster arms must be an object")
            carms = {}
            for akey in ARMS:
                centry = raw_carms.get(akey)
                if not isinstance(centry, dict):
                    continue
                carms[akey] = {
                    "passed": _optional_bool(centry.get("passed")),
                    "tokens": _non_neg_int(centry.get("tokens")),
                    "usd": _finite_float(centry.get("usd"), non_neg=True),
                    "latency_ms": _finite_float(
                        centry.get("latency_ms"), non_neg=True
                    ),
                }
            clusters.append(
                {
                    "id": cid,
                    "pillar": pillar_val,
                    "split": split_val,
                    "arms": carms,
                }
            )
    elif raw_per_cluster is not None:
        if not isinstance(raw_per_cluster, dict):
            raise ValueError("per_cluster must be an object")
        if len(raw_per_cluster) > 200:
            raise ValueError("too many cluster entries")
        for cid_raw, raw_carms in raw_per_cluster.items():
            cid = _clean_id(cid_raw)
            if not isinstance(raw_carms, dict):
                raise ValueError("cluster arms must be an object")
            pillar_val = "unknown"
            carms = {}
            for akey in ARMS:
                centry = raw_carms.get(akey)
                if not isinstance(centry, dict):
                    continue
                if pillar_val == "unknown" and centry.get("pillar"):
                    pillar_val = _clean_text(
                        centry.get("pillar"), default="unknown", max_len=64
                    )
                carms[akey] = {
                    "passed": _optional_bool(centry.get("passed")),
                    "tokens": _non_neg_int(centry.get("tokens")),
                    "usd": _finite_float(centry.get("usd"), non_neg=True),
                    "latency_ms": _finite_float(
                        centry.get("latency_ms"), non_neg=True
                    ),
                }
            clusters.append(
                {
                    "id": cid,
                    "pillar": pillar_val,
                    "split": mode,
                    "arms": carms,
                }
            )

    organ_receipts = {}
    raw_organs = raw.get("organ_receipts")
    if raw_organs is not None:
        if not isinstance(raw_organs, dict):
            raise ValueError("organ_receipts must be an object")
        organ_receipts = {
            "openrouter_calls": _non_neg_int(raw_organs.get("openrouter_calls")),
            "jev_calls": _non_neg_int(raw_organs.get("jev_calls")),
            "blood_calls": _non_neg_int(raw_organs.get("blood_calls")),
            "astra_judge_status": _clean_text(
                raw_organs.get("astra_judge_status"), default="", max_len=80
            )
            or None,
            "total_usd": _finite_float(raw_organs.get("total_usd"), non_neg=True),
            "canary_clean": _optional_bool(raw_organs.get("canary_clean")),
            "audited_attempts": _non_neg_int(raw_organs.get("audited_attempts")),
        }

    if not verdict and mode == "train" and live:
        verdict = "TRAIN_EXPLORATORY_ONLY"

    normalized = {
        "mode": mode,
        "live": live,
        "model": model,
        "holdout_seal_sha256": seal,
        "verdict": verdict,
        "confirmatory_valid": confirmatory_valid,
        "arms": arms,
        "contrasts": contrasts,
        "pillars": pillars,
        "clusters": clusters,
        "organ_receipts": organ_receipts,
    }
    return normalized


def _infer_cluster_count(live_crucible):
    if not live_crucible:
        return 0
    clusters = live_crucible.get("clusters") or []
    if clusters:
        return len(clusters)
    totals = [
        arm.get("total_clusters")
        for arm in (live_crucible.get("arms") or {}).values()
        if isinstance(arm.get("total_clusters"), int)
    ]
    return max(totals) if totals else 0


def build(args):
    since = datetime.fromisoformat(args.git_since.replace("Z", "+00:00"))
    if since.tzinfo is None:
        raise ValueError("timezone required")
    cutoff = int(since.timestamp())
    since = since.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    head = git("rev-parse", "HEAD").decode().strip()
    commits = len(git("log", "--format=%H", f"--since={since}", head).splitlines())
    base = (
        git("rev-list", "-1", "--first-parent", f"--before=@{cutoff - 1}", head)
        .decode()
        .strip()
    )
    counts, crates = inventory(head)
    previous = inventory(base)[0] if base else {}
    releases = load(args.releases_json, {})
    if isinstance(releases, list):
        releases = {"releases": releases}
    bench = load(args.blood_bench_json, {})
    crucible = load(args.crucible_json, {})
    explicit_live_path = getattr(args, "live_crucible_json", None)
    explicit_live = load(explicit_live_path, None)
    live_raw = _extract_live_crucible_raw(crucible, explicit_live)
    live_crucible = normalize_live_crucible(live_raw)

    tags = []
    if "releases" in releases:
        if not isinstance(releases["releases"], list):
            raise ValueError("expected release list")
        for item in releases["releases"]:
            if isinstance(item, dict) and item.get("draft"):
                continue
            tag = item if isinstance(item, str) else item["tag_name"]
            if not re.fullmatch(r"[\w.+-]{1,100}", tag) or tag in tags:
                raise ValueError("invalid or duplicate release")
            tags.append(tag)
    cards = []

    def add(label, value, source, bars=()):
        cards.append(dict(label=label, value=str(value), source=source, bars=bars))

    add(
        "Commits since " + since,
        commits,
        "Git log · reachable commits including merges",
    )
    add(
        "Releases",
        len(tags) if "releases" in releases else PENDING,
        "Supplied non-draft tags" + (" · " + ", ".join(tags) if tags else ""),
    )
    add(
        "Blood crates",
        crates if crates is not None else PENDING,
        "Native workspace members with package.blood, excluding the toolchain",
    )
    for key, language in [(b"blood", "Blood"), (b"py", "Python")]:
        now = counts[key]
        delta = f"{now - previous[key]:+d}" if previous else PENDING
        add(
            language + " LOC",
            f"{now} (Δ {delta})",
            "Physical lines including tests, blanks and comments",
            [previous[key], now] if previous else [],
        )
    add(
        "Blood minus Python LOC",
        f"{counts[b'blood'] - counts[b'py']:+d}",
        "HEAD · all tracked regular files",
    )
    for label, receipt, field, unit in [
        ("CI wall-time", releases, "ci_wall_time_seconds", "s"),
        ("Hook latency", bench, "hook_latency_ms", "ms"),
    ]:
        value, bars = timing(receipt, field, unit)
        add(label + " · before → after", value, field, bars)
    summary = []
    if "status" in bench:
        if not re.fullmatch(r"[\w -]{1,64}", bench["status"]):
            raise ValueError("invalid benchmark status")
        summary.append(bench["status"])
    if "crate_count" in bench:
        if type(bench["crate_count"]) is not int or bench["crate_count"] < 0:
            raise ValueError("invalid benchmark crate count")
        summary.append(f"{bench['crate_count']} crates")
    if bench.get("latency_ms") is not None:
        check_duration(bench["latency_ms"])
        summary.append(f"{bench['latency_ms']} ms")
    add("Blood bench", " · ".join(summary) or PENDING, "Whole benchmark run")

    # Honesty Rail: Train split runs NEVER occupy the 24-cluster Holdout slot.
    crucible_is_dry = bool(crucible.get("dry_run")) or (
        "dry" in str(crucible.get("mode", "")).lower()
    )
    holdout_report = {}
    if not crucible_is_dry:
        if isinstance(crucible.get("holdout"), dict):
            holdout_report = crucible["holdout"]
        elif str(crucible.get("mode", "")).lower() != "train":
            holdout_report = crucible
    holdout_result = holdout_verdict(holdout_report)
    if (
        holdout_result == PENDING
        and live_crucible
        and live_crucible["mode"] == "holdout"
        and live_crucible["confirmatory_valid"] is not False
    ):
        lc_clusters = _infer_cluster_count(live_crucible)
        lc_arms = len(live_crucible["arms"])
        holdout_result = holdout_verdict(
            {
                "clusters": lc_clusters,
                "arms": lc_arms,
                "verdict": live_crucible["verdict"],
                "confirmatory_valid": live_crucible["confirmatory_valid"],
                "mode": "holdout",
                "dry_run": not live_crucible["live"],
            }
        )
    add(
        "#368 · 24-cluster Holdout · 5-Arm verdict",
        holdout_result,
        "Crucible · measured 24-cluster holdout runs only",
    )

    if live_crucible and live_crucible["mode"] == "train":
        n_clusters = _infer_cluster_count(live_crucible)
        n_arms = len(live_crucible["arms"])
        train_verdict = live_crucible["verdict"] or "TRAIN_EXPLORATORY_ONLY"
        parts = [train_verdict]
        if n_clusters:
            parts.append(f"{n_clusters} clusters")
        if n_arms:
            parts.append(f"{n_arms} arms")
        add(
            "#368 · 12-Cluster Train Split (Live Exploratory)",
            " · ".join(parts),
            SPLIT_TRAIN_LABEL + " · " + SPLIT_HOLDOUT_SEALED_LABEL,
        )

    passed = crucible.get("passed")
    add(
        "Axis-C consumer gate",
        ("PASS" if passed else "FAIL") if type(passed) is bool else PENDING,
        "Crucible · passed",
    )
    if args.verify_native:
        result = json.loads(
            subprocess.check_output(["fractalpus", "self-test", "--json"], cwd=ROOT)
        )
        total = result["total"]
        if (
            result["ok"] is not True
            or type(total) is not int
            or total <= 0
            or type(result["passed"]) is not int
            or result["passed"] != total
            or not isinstance(result["crates"], list)
            or len(result["crates"]) != total
            or len(set(result["crates"])) != total
        ):
            raise ValueError("failed native self-test")
        print(f"Native self-test passed {total}/{total}")
    return dict(
        head=head,
        baseline=base or PENDING,
        cards=cards,
        shallow=git("rev-parse", "--is-shallow-repository").strip() == b"true",
        live_crucible=live_crucible,
    )


CORRECTIONS = [
    "Reported v3.9.4 hook brick → 3-Layer Anti-Brick Shield. CHANGELOG.md (3.9.6, #2485) "
    "records the first published fix. tests/test_hook_pure_stdlib_isolation.py checks isolation. "
    "Original incident receipt: " + PENDING,
    "Reported Blind 3-Mind Council finding → fake-effective rows (inv=0/eff=120) and a 3-family "
    "e-value ceiling → 4-Gate DecisionEffectV1 & power preflight. "
    "scripts/run_gen0_vs_gen1_foom_pilot.py separates verification from effective trials and "
    "checks power before execution. Council attribution and reported Blood Counterfactual "
    "Constitution 0/100 tournament receipt: " + PENDING,
    "Multi-pass Astra ping-pong → Rev 60 Law 1 (#2717) 1-Pass Shift-Left Astra cap & "
    "Hard Axis-C Crucible. scripts/axis_c_consumer_crucible.py fails closed. "
    "Commit daafa4bd (#2506) fixes findings. Reported v4.0.0 block before tag push: "
    + PENDING,
    "Offline no-socket #368 evaluator → Real Live-LLM 5-Arm Crucible "
    "(scripts/run_live_368_foom_crucible.py) preserving split_seal.py 12/12 Holdout firewall "
    "& #365 canary wipe. Live 24-cluster Holdout receipt: " + PENDING,
]
COMMANDS = [
    "powershell -File scripts/reproduce_foom.ps1",
    "bash scripts/reproduce_foom.sh",
]
TITLE = "Executive Honest Scoreboard"
HISTORY = "Caught Ourselves Lying & Fixed It"


def _fmt_int(value):
    return f"{value:,}" if isinstance(value, int) else "—"


def _fmt_usd(value):
    if value is None:
        return "—"
    if value < 0.01 and value > 0:
        return f"${value:.4f}"
    return f"${value:.4f}" if value < 1 else f"${value:.2f}"


def _fmt_ms(value):
    if value is None:
        return "—"
    return f"{value:,.0f} ms" if value >= 100 else f"{value:.1f} ms"


def _fmt_rate(value):
    return f"{value * 100:.1f}%" if value is not None else PENDING


def _fmt_e(value):
    if value is None:
        return PENDING
    if value >= 100:
        return f"{value:.1f}"
    return f"{value:.2f}"


def _fmt_signed(value):
    if value is None:
        return "—"
    return f"{value:+.3f}"


def _split_status_summary(live_crucible):
    if not live_crucible:
        return (
            f"{SPLIT_TRAIN_LABEL}: {PENDING} · {SPLIT_HOLDOUT_SEALED_LABEL}",
            [],
        )
    meta = []
    if live_crucible.get("model"):
        meta.append(f"Model: {live_crucible['model']}")
    meta.append("LIVE" if live_crucible.get("live") else "NON-LIVE")
    seal = live_crucible.get("holdout_seal_sha256")
    if seal:
        meta.append(f"Holdout seal SHA-256: {seal[:16]}…")
    if live_crucible.get("mode") == "train":
        if live_crucible.get("verdict"):
            meta.append(f"Train status: {live_crucible['verdict']}")
        return f"{SPLIT_TRAIN_LABEL} · {SPLIT_HOLDOUT_SEALED_LABEL}", meta
    n_clusters = _infer_cluster_count(live_crucible)
    n_arms = len(live_crucible.get("arms") or {})
    status = f"Holdout ({n_clusters}-Cluster · {n_arms}-Arm Measured Run)"
    if live_crucible.get("verdict"):
        meta.append(f"Verdict: {live_crucible['verdict']}")
    return status, meta


def _render_crucible_md(live_crucible):
    lc = live_crucible or {}
    arms = lc.get("arms") or {}
    contrasts = lc.get("contrasts") or {}
    pillars = lc.get("pillars") or {}
    organs = lc.get("organ_receipts") or {}
    clusters = lc.get("clusters") or []

    status_line, meta = _split_status_summary(live_crucible)
    parts = [
        "## Scientific FOOM 5-Arm Crucible",
        "**Split Status:** "
        + status_line
        + ("  \n" + " · ".join(meta) if meta else ""),
    ]

    arm_lines = [
        "### 5-Arm Summary",
        "| Arm | Label | Pass Rate | Pass / Total | Total Tokens | Total USD | Mean Latency (ms) |",
        "|---|---|---|---|---|---|---|",
    ]
    for akey in ARMS:
        a = arms.get(akey)
        if not a:
            arm_lines.append(
                f"| {akey} | {DEFAULT_ARM_LABELS[akey]} | {PENDING} | — | — | — | — |"
            )
            continue
        pt = (
            f"{a['pass_count']}/{a['total_clusters']}"
            if a.get("pass_count") is not None and a.get("total_clusters") is not None
            else "—"
        )
        arm_lines.append(
            f"| {akey} | {a['label']} | {_fmt_rate(a.get('pass_rate'))} | {pt} | "
            f"{_fmt_int(a.get('total_tokens'))} | {_fmt_usd(a.get('total_usd'))} | "
            f"{_fmt_ms(a.get('mean_latency_ms'))} |"
        )
    parts.append("\n".join(arm_lines))

    contrast_lines = [
        "### Clustered Contrasts & E-Values",
        "| Contrast | E-Value | Mean | 95% CI | vs e = 20 Threshold |",
        "|---|---|---|---|---|",
    ]
    for ckey in CONTRAST_KEYS:
        c = contrasts.get(ckey)
        if not c or c.get("e_value") is None:
            contrast_lines.append(
                f"| {ckey} | {PENDING} | — | — | {PENDING} |"
            )
            continue
        ev = c["e_value"]
        ci = (
            f"[{c['lower']:+.3f}, {c['upper']:+.3f}]"
            if c.get("lower") is not None and c.get("upper") is not None
            else "—"
        )
        thresh = (
            "PASS THRESHOLD (e >= 20)"
            if ev >= E_VALUE_THRESHOLD
            else "BELOW THRESHOLD (e < 20)"
        )
        contrast_lines.append(
            f"| {ckey} | {_fmt_e(ev)} | {_fmt_signed(c.get('mean'))} | {ci} | {thresh} |"
        )
    parts.append("\n".join(contrast_lines))

    pillar_lines = [
        "### Per-Pillar Breakdown",
        "| Pillar | Arm A | Arm B | Arm C | Arm D | Arm E |",
        "|---|---|---|---|---|---|",
    ]
    for pkey in PILLAR_KEYS:
        pmap = pillars.get(pkey) or {}
        cells = []
        for akey in ARMS:
            cell = pmap.get(akey)
            if (
                cell
                and cell.get("passed") is not None
                and cell.get("total") is not None
            ):
                cells.append(f"{cell['passed']}/{cell['total']}")
            else:
                cells.append("—")
        pillar_lines.append(
            f"| {PILLAR_LABELS[pkey]} | " + " | ".join(cells) + " |"
        )
    parts.append("\n".join(pillar_lines))

    canary_val = organs.get("canary_clean")
    canary_str = (
        "CLEAN"
        if canary_val is True
        else ("FAIL" if canary_val is False else PENDING)
    )
    organ_rows = [
        ("OpenRouter calls", _fmt_int(organs.get("openrouter_calls")) if organs.get("openrouter_calls") is not None else PENDING),
        ("Jev 1.16.0 calls", _fmt_int(organs.get("jev_calls")) if organs.get("jev_calls") is not None else PENDING),
        ("Blood S0 calls", _fmt_int(organs.get("blood_calls")) if organs.get("blood_calls") is not None else PENDING),
        ("Astra Judge status", organs.get("astra_judge_status") or PENDING),
        ("Canary audit", canary_str),
        ("Audited attempts", _fmt_int(organs.get("audited_attempts")) if organs.get("audited_attempts") is not None else PENDING),
        ("Total USD", _fmt_usd(organs.get("total_usd")) if organs.get("total_usd") is not None else PENDING),
    ]
    organ_lines = [
        "### Organ & Cost Receipts",
        "| Metric | Value |",
        "|---|---|",
        *(f"| {k} | {v} |" for k, v in organ_rows),
    ]
    parts.append("\n".join(organ_lines))

    if clusters:
        matrix_lines = [
            "### Cluster Matrix",
            "| ID | Split | Pillar | A | B | C | D | E |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for cl in clusters:
            carms = cl.get("arms") or {}
            cells = []
            for akey in ARMS:
                carm = carms.get(akey) or {}
                passed = carm.get("passed")
                if passed is True:
                    cells.append("PASS")
                elif passed is False:
                    cells.append("FAIL")
                else:
                    cells.append("—")
            matrix_lines.append(
                f"| {cl['id']} | {cl['split']} | {cl['pillar']} | "
                + " | ".join(cells)
                + " |"
            )
        parts.append("\n".join(matrix_lines))

    return parts


def _render_arms_svg(arms):
    escape = html.escape
    lat_values = [
        a["mean_latency_ms"]
        for a in arms.values()
        if isinstance(a.get("mean_latency_ms"), (int, float))
    ]
    max_lat = max(lat_values) if lat_values else 1.0
    if max_lat <= 0:
        max_lat = 1.0

    chunks = [
        '<svg viewBox="0 0 640 210" role="img" aria-label="5-Arm pass rate and mean latency chart">',
        '<text x="10" y="14" fill="#acbed5" font-size="11" font-family="system-ui">ARM</text>',
        '<text x="90" y="14" fill="#acbed5" font-size="11" font-family="system-ui">PASS RATE (0–100%)</text>',
        '<text x="430" y="14" fill="#acbed5" font-size="11" font-family="system-ui">MEAN LATENCY</text>',
    ]
    bar_x = 90
    bar_w = 240
    lat_x = 430
    lat_w = 130
    for idx, akey in enumerate(ARMS):
        y = 30 + idx * 33
        a = arms.get(akey)
        chunks.append(
            f'<text x="10" y="{y + 13}" fill="#e7eef9" font-size="12" '
            f'font-weight="600" font-family="monospace">Arm {akey}</text>'
        )
        chunks.append(
            f'<rect x="{bar_x}" y="{y}" width="{bar_w}" height="18" rx="4" '
            'fill="#0d1624" stroke="#283952"/>'
        )
        if a and a.get("pass_rate") is not None:
            rate = max(0.0, min(1.0, float(a["pass_rate"])))
            fill = "#5ae6c1" if akey == "B" else "#839abb"
            w = rate * bar_w
            chunks.append(
                f'<rect x="{bar_x}" y="{y}" width="{w:.2f}" height="18" rx="4" fill="{fill}"/>'
            )
            pt_txt = (
                f" ({a['pass_count']}/{a['total_clusters']})"
                if a.get("pass_count") is not None and a.get("total_clusters") is not None
                else ""
            )
            chunks.append(
                f'<text x="{bar_x + bar_w + 8}" y="{y + 13}" fill="#e7eef9" '
                f'font-size="11" font-family="monospace">{escape(f"{rate * 100:.1f}%{pt_txt}")}</text>'
            )
        else:
            chunks.append(
                f'<rect x="{bar_x + 1}" y="{y + 1}" width="{bar_w - 2}" height="16" rx="3" '
                'fill="none" stroke="#ffd184" stroke-dasharray="4 3"/>'
            )
            chunks.append(
                f'<text x="{bar_x + bar_w + 8}" y="{y + 13}" fill="#ffd184" '
                'font-size="10" font-family="monospace">PENDING</text>'
            )

        lat = a.get("mean_latency_ms") if a else None
        if lat is not None:
            lw = max(2.0, min(1.0, lat / max_lat) * lat_w)
            chunks.append(
                f'<rect x="{lat_x}" y="{y + 4}" width="{lw:.2f}" height="10" rx="3" fill="#839abb"/>'
            )
            chunks.append(
                f'<text x="{lat_x + lat_w + 6}" y="{y + 13}" fill="#acbed5" '
                f'font-size="10" font-family="monospace">{escape(_fmt_ms(lat))}</text>'
            )
        else:
            chunks.append(
                f'<line x1="{lat_x}" y1="{y + 9}" x2="{lat_x + lat_w}" y2="{y + 9}" '
                'stroke="#476080" stroke-dasharray="4 3"/>'
            )
            chunks.append(
                f'<text x="{lat_x + lat_w + 6}" y="{y + 13}" fill="#acbed5" '
                'font-size="10" font-family="monospace">—</text>'
            )

    chunks.append(
        '<text x="10" y="202" fill="#acbed5" font-size="10" font-family="system-ui">'
        'Mint: Arm B treatment · Slate: comparison arms &amp; latency · Dashed amber: pending</text>'
    )
    chunks.append("</svg>")
    return "".join(chunks)


def _render_contrasts_svg(contrasts):
    escape = html.escape
    e_values = [
        c["e_value"]
        for c in contrasts.values()
        if isinstance(c.get("e_value"), (int, float)) and math.isfinite(c["e_value"])
    ]
    max_val = max([100.0, E_VALUE_THRESHOLD * 2.0, *e_values])
    denom = math.log10(max_val + 1.0)

    def scale_x(val):
        clamped = max(0.0, min(max_val, float(val)))
        return math.log10(clamped + 1.0) / denom

    plot_x = 90
    plot_w = 435
    thresh_x = plot_x + scale_x(E_VALUE_THRESHOLD) * plot_w

    chunks = [
        '<svg viewBox="0 0 640 175" role="img" aria-label="Clustered contrast e-values chart with e equals 20 threshold">',
        '<text x="10" y="14" fill="#acbed5" font-size="11" font-family="system-ui">CONTRAST</text>',
        '<text x="90" y="14" fill="#acbed5" font-size="11" font-family="system-ui">E-VALUE (log10(e + 1) scale)</text>',
        f'<line x1="{thresh_x:.2f}" y1="22" x2="{thresh_x:.2f}" y2="152" '
        'stroke="#ffd184" stroke-width="1.5" stroke-dasharray="4 3"/>',
        f'<text x="{thresh_x:.2f}" y="166" text-anchor="middle" fill="#ffd184" '
        'font-size="10" font-family="monospace">e = 20 threshold</text>',
    ]
    for idx, ckey in enumerate(CONTRAST_KEYS):
        y = 30 + idx * 31
        c = contrasts.get(ckey)
        chunks.append(
            f'<text x="10" y="{y + 13}" fill="#e7eef9" font-size="12" '
            f'font-weight="600" font-family="monospace">{escape(ckey)}</text>'
        )
        chunks.append(
            f'<rect x="{plot_x}" y="{y}" width="{plot_w}" height="18" rx="4" '
            'fill="#0d1624" stroke="#283952"/>'
        )
        if c and c.get("e_value") is not None:
            ev = c["e_value"]
            w = max(2.0, scale_x(ev) * plot_w)
            fill = "#5ae6c1" if ev >= E_VALUE_THRESHOLD else "#ff7b89"
            chunks.append(
                f'<rect x="{plot_x}" y="{y}" width="{w:.2f}" height="18" rx="4" fill="{fill}"/>'
            )
            chunks.append(
                f'<text x="{plot_x + plot_w + 8}" y="{y + 13}" fill="{fill}" '
                f'font-size="11" font-family="monospace">{escape("e = " + _fmt_e(ev))}</text>'
            )
        else:
            chunks.append(
                f'<rect x="{plot_x + 1}" y="{y + 1}" width="{plot_w - 2}" height="16" rx="3" '
                'fill="none" stroke="#ffd184" stroke-dasharray="4 3"/>'
            )
            chunks.append(
                f'<text x="{plot_x + plot_w + 8}" y="{y + 13}" fill="#ffd184" '
                'font-size="10" font-family="monospace">PENDING</text>'
            )

    chunks.append(
        '<text x="10" y="166" fill="#acbed5" font-size="10" font-family="system-ui">'
        'Mint: e &gt;= 20 · Coral: e &lt; 20</text>'
    )
    chunks.append("</svg>")
    return "".join(chunks)


def _render_crucible_html(live_crucible):
    escape = html.escape
    lc = live_crucible or {}
    arms = lc.get("arms") or {}
    contrasts = lc.get("contrasts") or {}
    pillars = lc.get("pillars") or {}
    organs = lc.get("organ_receipts") or {}

    status_line, meta = _split_status_summary(live_crucible)
    if not live_crucible:
        badges = (
            f'<span class="badge badge-pending">{escape(SPLIT_TRAIN_LABEL)}: {escape(PENDING)}</span> '
            f'<span class="badge badge-holdout">{escape(SPLIT_HOLDOUT_SEALED_LABEL)}</span>'
        )
    elif lc.get("mode") == "train":
        badges = (
            f'<span class="badge badge-train">{escape(SPLIT_TRAIN_LABEL)}</span> '
            f'<span class="badge badge-holdout">{escape(SPLIT_HOLDOUT_SEALED_LABEL)}</span>'
        )
    else:
        badges = f'<span class="badge badge-holdout">{escape(status_line)}</span>'
    meta_html = (
        f'<p class="muted">{escape(" · ".join(meta))}</p>' if meta else ""
    )

    arm_rows = []
    for akey in ARMS:
        a = arms.get(akey)
        if not a:
            arm_rows.append(
                f'<tr data-arm="{akey}"><td><strong>{akey}</strong></td>'
                f'<td>{escape(DEFAULT_ARM_LABELS[akey])}</td>'
                f'<td class="muted">{escape(PENDING)}</td>'
                '<td class="num">—</td><td class="num">—</td>'
                '<td class="num">—</td><td class="num">—</td></tr>'
            )
            continue
        pt = (
            f"{a['pass_count']}/{a['total_clusters']}"
            if a.get("pass_count") is not None and a.get("total_clusters") is not None
            else "—"
        )
        arm_rows.append(
            f'<tr data-arm="{akey}"><td><strong>{akey}</strong></td>'
            f'<td>{escape(a["label"])}</td>'
            f'<td class="num">{escape(_fmt_rate(a.get("pass_rate")))}</td>'
            f'<td class="num">{escape(pt)}</td>'
            f'<td class="num">{escape(_fmt_int(a.get("total_tokens")))}</td>'
            f'<td class="num">{escape(_fmt_usd(a.get("total_usd")))}</td>'
            f'<td class="num">{escape(_fmt_ms(a.get("mean_latency_ms")))}</td></tr>'
        )

    contrast_rows = []
    for ckey in CONTRAST_KEYS:
        c = contrasts.get(ckey)
        if not c or c.get("e_value") is None:
            contrast_rows.append(
                f'<tr><td><code>{escape(ckey)}</code></td>'
                f'<td class="muted">{escape(PENDING)}</td>'
                '<td class="num">—</td><td class="num">—</td>'
                f'<td><span class="badge badge-pending">{escape(PENDING)}</span></td></tr>'
            )
            continue
        ev = c["e_value"]
        ci = (
            f"[{c['lower']:+.3f}, {c['upper']:+.3f}]"
            if c.get("lower") is not None and c.get("upper") is not None
            else "—"
        )
        if ev >= E_VALUE_THRESHOLD:
            badge = '<span class="badge badge-pass">PASS THRESHOLD (e &gt;= 20)</span>'
        else:
            badge = '<span class="badge badge-fail">BELOW THRESHOLD (e &lt; 20)</span>'
        contrast_rows.append(
            f'<tr><td><code>{escape(ckey)}</code></td>'
            f'<td class="num">{escape(_fmt_e(ev))}</td>'
            f'<td class="num">{escape(_fmt_signed(c.get("mean")))}</td>'
            f'<td class="num">{escape(ci)}</td>'
            f"<td>{badge}</td></tr>"
        )

    pillar_rows = []
    for pkey in PILLAR_KEYS:
        pmap = pillars.get(pkey) or {}
        cells = []
        for akey in ARMS:
            cell = pmap.get(akey)
            if (
                cell
                and cell.get("passed") is not None
                and cell.get("total") is not None
            ):
                cells.append(f'<td class="num">{cell["passed"]}/{cell["total"]}</td>')
            else:
                cells.append('<td class="num muted">—</td>')
        pillar_rows.append(
            f'<tr data-pillar="{escape(pkey)}"><td>{escape(PILLAR_LABELS[pkey])}</td>'
            + "".join(cells)
            + "</tr>"
        )

    canary_val = organs.get("canary_clean")
    if canary_val is True:
        canary_html = '<span class="badge badge-pass">CLEAN</span>'
    elif canary_val is False:
        canary_html = '<span class="badge badge-fail">FAIL</span>'
    else:
        canary_html = f'<span class="badge badge-pending">{escape(PENDING)}</span>'
    organ_entries = [
        ("OpenRouter calls", escape(_fmt_int(organs["openrouter_calls"])) if organs.get("openrouter_calls") is not None else f'<span class="muted">{escape(PENDING)}</span>'),
        ("Jev 1.16.0 calls", escape(_fmt_int(organs["jev_calls"])) if organs.get("jev_calls") is not None else f'<span class="muted">{escape(PENDING)}</span>'),
        ("Blood S0 calls", escape(_fmt_int(organs["blood_calls"])) if organs.get("blood_calls") is not None else f'<span class="muted">{escape(PENDING)}</span>'),
        ("Astra Judge status", escape(organs["astra_judge_status"]) if organs.get("astra_judge_status") else f'<span class="muted">{escape(PENDING)}</span>'),
        ("Canary audit", canary_html),
        ("Audited attempts", escape(_fmt_int(organs["audited_attempts"])) if organs.get("audited_attempts") is not None else f'<span class="muted">{escape(PENDING)}</span>'),
        ("Total USD", escape(_fmt_usd(organs["total_usd"])) if organs.get("total_usd") is not None else f'<span class="muted">{escape(PENDING)}</span>'),
    ]
    organ_rows = [
        f"<tr><td>{escape(label)}</td><td class=\"num\">{value}</td></tr>"
        for label, value in organ_entries
    ]

    return (
        f'<div class="split-banner">{badges}{meta_html}</div>'
        '<div class="chart-grid">'
        f'<div class="chart-card"><h4>5-Arm Pass Rate &amp; Mean Latency</h4>{_render_arms_svg(arms)}</div>'
        f'<div class="chart-card"><h4>Clustered Contrast E-Values (e = 20 threshold)</h4>{_render_contrasts_svg(contrasts)}</div>'
        "</div>"
        "<h3>5-Arm Summary</h3>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr><th>Arm</th><th>Label</th><th>Pass Rate</th><th>Pass / Total</th>"
        "<th>Total Tokens</th><th>Total USD</th><th>Mean Latency</th></tr></thead>"
        f"<tbody>{''.join(arm_rows)}</tbody></table></div>"
        "<h3>Clustered Contrasts &amp; E-Values</h3>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr><th>Contrast</th><th>E-Value</th><th>Mean</th><th>95% CI</th>"
        "<th>vs e = 20 Threshold</th></tr></thead>"
        f"<tbody>{''.join(contrast_rows)}</tbody></table></div>"
        "<h3>Per-Pillar Breakdown</h3>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr><th>Pillar</th><th>Arm A</th><th>Arm B</th><th>Arm C</th>"
        "<th>Arm D</th><th>Arm E</th></tr></thead>"
        f"<tbody>{''.join(pillar_rows)}</tbody></table></div>"
        "<h3>Organ &amp; Cost Receipts</h3>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr><th>Metric</th><th>Value</th></tr></thead>"
        f"<tbody>{''.join(organ_rows)}</tbody></table></div>"
    )


def render(payload, art):
    scope = (
        f"HEAD {payload['head']} · First-parent baseline before cutoff {payload['baseline']}"
        + (" · SHALLOW CHECKOUT — history incomplete" if payload["shallow"] else "")
    )
    note = (
        "Run at the same commit with the native fractalpus binary on PATH. "
        "Append the same --releases-json, --blood-bench-json, --crucible-json, "
        "and --live-crucible-json inputs and any --git-since or --ascii-file override. "
        "Supplied receipts are self-reported."
    )
    live_crucible = payload.get("live_crucible")
    md = [
        art,
        "# FOOM / Rev-56",
        scope,
        "## " + TITLE,
        "| Measure | Result | Evidence |\n|---|---|---|",
    ]
    rows = []
    escape = html.escape
    for card in payload["cards"]:
        label, value, source = (card[k] for k in ("label", "value", "source"))
        md[-1] += f"\n| {label} | {value} | {source} |"
        bars = card["bars"]
        chart = ""
        if bars:
            scale = max(bars) or 1
            chart = (
                f'<svg viewBox="0 0 200 14" role="img" aria-label="Before {bars[0]}, after {bars[1]}">'
                f'<rect width="{bars[0] / scale * 200:.3f}" height="5" fill="#839abb"/>'
                f'<rect y="9" width="{bars[1] / scale * 200:.3f}" height="5" fill="#5ae6c1"/></svg>'
            )
        elif label.endswith("before → after") or (
            label.endswith(" LOC") and not label.startswith("Blood minus ")
        ):
            chart = (
                '<svg viewBox="0 0 200 14" role="img" aria-label="Baseline comparison pending">'
                '<rect x="0.5" y="0.5" width="199" height="4" fill="none" stroke="#839abb" stroke-dasharray="4 3"/>'
                '<rect x="0.5" y="9.5" width="199" height="4" fill="none" stroke="#5ae6c1" stroke-dasharray="4 3"/></svg>'
            )
        state = "pending" if PENDING in value else "reported"
        rows.append(
            f'<article class="{state}"><h3>{escape(label)}</h3><strong>{escape(value)}</strong>'
            f"{chart}<small>{escape(source)}</small></article>"
        )
    md += _render_crucible_md(live_crucible)
    md += [
        "## " + HISTORY,
        *("- " + item for item in CORRECTIONS),
        "## Reproduce",
        note,
        *("`" + cmd + "`" for cmd in COMMANDS),
    ]
    template = (ROOT / "docs/foom_scorecard_template.tmpl").read_text(encoding="utf-8")
    fields = dict(
        scope=escape(scope),
        title=TITLE,
        history=escape(HISTORY),
        cards="".join(rows),
        crucible_section=_render_crucible_html(live_crucible),
        corrections="".join(f"<li>{escape(x)}</li>" for x in CORRECTIONS),
        commands="".join(f"<code>{cmd}</code>" for cmd in COMMANDS),
        note=escape(note),
        art=escape(art),
        payload=json.dumps(payload, ensure_ascii=False, sort_keys=True).replace(
            "<", "\\u003c"
        ),
    )
    page = re.sub(r"{{(\w+)}}", lambda m: fields[m[1]], template)
    return "\n\n".join(md) + "\n", page


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--git-since", default=DEFAULT_SINCE)
    for name in (
        "crucible-json",
        "live-crucible-json",
        "blood-bench-json",
        "releases-json",
        "ascii-file",
    ):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--out-md", type=Path, default=ROOT / "docs/FOOM_RECEIPT.md")
    parser.add_argument(
        "--out-html", type=Path, default=ROOT / "docs/foom_scorecard.html"
    )
    parser.add_argument(
        "--strict-privacy",
        action="store_true",
        help="Always enforced, including without this flag",
    )
    parser.add_argument(
        "--verify-native",
        action="store_true",
        help="Require fractalpus self-test --json",
    )
    args = parser.parse_args()
    try:
        path = args.ascii_file or ROOT / ".ops/FOOM_RELEASE_ASCII.txt"
        art = (
            path.read_bytes().decode("utf-8")
            if args.ascii_file or path.exists()
            else OCTOPUS
        )
        if (
            not art.strip()
            or re.search(r"<[!/?a-zA-Z]", art)
            or args.out_md.resolve() == args.out_html.resolve()
        ):
            raise ValueError("invalid art or output")
        payload = build(args)
        md, page = render(payload, art)
        for text in (md, page):
            assert_public_privacy_clean(text)
        for target, text in ((args.out_md, md), (args.out_html, page)):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        for card in payload["cards"][:6]:
            print(
                card["label"].replace("Δ", "delta"), card["value"].replace("Δ", "delta")
            )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        subprocess.SubprocessError,
    ):
        sys.exit(
            "FOOM build refused: check privacy, receipt schema, Git, native binary and outputs."
        )


if __name__ == "__main__":
    main()
