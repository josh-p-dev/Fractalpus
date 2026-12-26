"""Build public Rev-56 receipts from committed sources and optional JSON.

Receipt formats (UTF-8, optional fields):
  releases: GitHub release array or {"releases": [{"tag_name": ...}],
             "ci_wall_time_seconds": {"before": number, "after": number}}
  blood-bench: {"hook_latency_ms": {"before": number, "after": number},
                "crate_count": integer, "latency_ms": number, "status": string}
  crucible: {"passed": boolean} (Axis C), and/or {"holdout": {
             "clusters": 24, "arms": 5, "verdict": string}}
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
    holdout = crucible.get("holdout", crucible)
    if crucible.get("dry_run") or "dry" in str(crucible.get("mode", "")).lower():
        holdout = {}
    add(
        "#368 · 24-cluster Holdout · 5-Arm verdict",
        holdout_verdict(holdout),
        "Crucible · measured runs only",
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
    )


CORRECTIONS = [
    "Reported v3.9.4 hook brick → 3-Layer Anti-Brick Shield. CHANGELOG.md (3.9.6, #2485) "
    "records the first published fix. tests/test_hook_pure_stdlib_isolation.py checks isolation. "
    "Original incident receipt: " + PENDING,
    "Reported Blind 3-Mind Council finding → fake-effective rows and a 3-family e-value ceiling. "
    "scripts/run_gen0_vs_gen1_foom_pilot.py separates verification from effective trials and "
    "checks power before execution. Council attribution and reported Blood Counterfactual "
    "Constitution 0/100 tournament receipt: " + PENDING,
    "Hard Axis-C Crucible → scripts/axis_c_consumer_crucible.py fails closed. "
    "Commit daafa4bd (#2506) fixes findings. Reported v4.0.0 block before tag push: "
    + PENDING,
]
COMMANDS = [
    "powershell -File scripts/reproduce_foom.ps1",
    "bash scripts/reproduce_foom.sh",
]
TITLE = "Executive Honest Scoreboard"
HISTORY = "Caught Ourselves Lying & Fixed It"


def render(payload, art):
    scope = (
        f"HEAD {payload['head']} · First-parent baseline before cutoff {payload['baseline']}"
        + (" · SHALLOW CHECKOUT — history incomplete" if payload["shallow"] else "")
    )
    note = (
        "Run at the same commit with the native fractalpus binary on PATH. "
        "Append the same --releases-json, --blood-bench-json and --crucible-json inputs "
        "and any --git-since or --ascii-file override. Supplied receipts are self-reported."
    )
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
    for name in ("crucible-json", "blood-bench-json", "releases-json", "ascii-file"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--out-md", type=Path, default=ROOT / "FOOM_RECEIPT.md")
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
