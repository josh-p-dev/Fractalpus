"""Verification, hygiene, and observability checks for apps/exorcist-cloud."""

from __future__ import annotations

import json
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = REPO_ROOT / "apps" / "exorcist-cloud"
SRC_DIR = APP_ROOT / "src"
PUBLIC_DIR = APP_ROOT / "public"
DASHBOARD_HTML = PUBLIC_DIR / "dashboard.html"
WRANGLER_JSONC = APP_ROOT / "wrangler.jsonc"
WORKER_TEST_MJS = APP_ROOT / "test" / "worker.test.mjs"

HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
SVG_VOID_TAGS = frozenset(
    {"circle", "ellipse", "line", "path", "polygon", "polyline", "rect", "stop", "use"}
)


def _strip_jsonc_comments(raw: str) -> str:
    """Remove // and /* ... */ comments outside JSON double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escape = False

    while i < n:
        ch = raw[i]
        nxt = raw[i + 1] if i + 1 < n else ""

        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and nxt == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                if raw[i] == "\n":
                    out.append("\n")
                i += 1
            if i + 1 >= n:
                raise ValueError("Unterminated block comment in JSONC input")
            i += 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _strip_trailing_commas(raw: str) -> str:
    """Remove trailing commas before '}' or ']' outside JSON strings."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escape = False

    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in "}]":
                i += 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def _parse_jsonc(raw: str) -> dict[str, Any]:
    cleaned = _strip_trailing_commas(_strip_jsonc_comments(raw))
    parsed = json.loads(cleaned)
    assert isinstance(parsed, dict), f"Expected JSONC root object, got {type(parsed).__name__}"
    return parsed


def _build_privacy_patterns() -> dict[str, re.Pattern[str]]:
    """Build local-path and secret regexes dynamically to avoid self-matching."""
    sep_bs = r"\\+"
    win_users = "".join([r"[A-Za-z]:", sep_bs, "Us", "ers", sep_bs])
    posix_users = "".join(["(?<![A-Za-z0-9_])", "/", "Us", "ers", "/"])
    posix_home = "".join(["(?<![A-Za-z0-9_])", "/", "ho", "me", "/"])

    openai_sk = "".join([r"\b", "s", "k-", r"[A-Za-z0-9_-]{16,}"])
    gh_classic = "".join([r"\b", "gh", "p_", r"[A-Za-z0-9]{20,}"])
    gh_fine = "".join([r"\b", "git", "hub", "_pat_", r"[A-Za-z0-9_]{20,}"])
    aws_key = "".join([r"\b", "AK", "IA", r"[0-9A-Z]{16}\b"])
    google_key = "".join([r"\b", "AI", "za", r"[0-9A-Za-z_-]{30,}"])
    slack_tok = "".join([r"\b", "xo", "x[baprs]-", r"[A-Za-z0-9-]{10,}"])
    pem_block = "".join(["-" * 5, "BEG", "IN ", r"[A-Z ]*", "PRI", "VATE ", "KEY", "-" * 5])

    return {
        "windows_user_path": re.compile(win_users),
        "posix_users_path": re.compile(posix_users),
        "posix_home_path": re.compile(posix_home),
        "sk_secret_token": re.compile(openai_sk),
        "gh_classic_token": re.compile(gh_classic),
        "gh_fine_token": re.compile(gh_fine),
        "aws_access_key": re.compile(aws_key),
        "google_api_key": re.compile(google_key),
        "slack_token": re.compile(slack_tok),
        "pem_private_key": re.compile(pem_block),
    }


def _build_invented_cap_patterns() -> dict[str, re.Pattern[str]]:
    """Build invented-cap regexes dynamically to avoid self-matching."""
    p_hc = "_".join(["HA" + "RD", "CA" + "P", ""])
    p_mw = "_".join(["MA" + "X", "WORK" + "ERS"])
    p_mt = "_".join(["MA" + "X", "TA" + "BS"])
    p_cc = "".join(["cl", "amp", "_.*_", "concur", "rency"])

    return {
        "slot_ceiling_const": re.compile(p_hc, re.IGNORECASE),
        "worker_ceiling_const": re.compile(p_mw, re.IGNORECASE),
        "tab_ceiling_const": re.compile(p_mt, re.IGNORECASE),
        "concurrency_clamp_fn": re.compile(p_cc, re.IGNORECASE),
    }


def _collect_privacy_scan_targets() -> list[Path]:
    targets: list[Path] = []
    for folder in (SRC_DIR, PUBLIC_DIR):
        assert folder.is_dir(), f"Missing expected directory: {folder}"
        targets.extend(sorted(p for p in folder.rglob("*") if p.is_file()))

    for rel in ("wrangler.jsonc", "package.json", "tsconfig.json"):
        path = APP_ROOT / rel
        assert path.is_file(), f"Missing expected file: {path}"
        targets.append(path)

    if WORKER_TEST_MJS.is_file():
        targets.append(WORKER_TEST_MJS)

    return targets


class _DashboardHTMLAuditor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.decls: list[str] = []
        self.seen_tags: set[str] = set()
        self.stack: list[str] = []
        self.tag_mismatches: list[tuple[str, list[str]]] = []
        self.external_assets: list[tuple[str, str]] = []

    def handle_decl(self, decl: str) -> None:
        self.decls.append(decl.strip())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        self.seen_tags.add(lower)
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if lower == "script":
            src = attr_map.get("src", "").strip()
            if re.match(r"^(?:https?:)?//", src, re.IGNORECASE):
                self.external_assets.append(("script[src]", src))
        elif lower == "link":
            rel_tokens = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "").strip()
            if "stylesheet" in rel_tokens and re.match(r"^(?:https?:)?//", href, re.IGNORECASE):
                self.external_assets.append(("link[rel=stylesheet]", href))

        if lower not in HTML_VOID_TAGS and lower not in SVG_VOID_TAGS:
            self.stack.append(lower)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.seen_tags.add(tag.lower())

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in HTML_VOID_TAGS or lower in SVG_VOID_TAGS:
            return
        if self.stack and self.stack[-1] == lower:
            self.stack.pop()
        else:
            self.tag_mismatches.append((lower, self.stack[-3:]))


def test_jsonc_parser_preserves_urls_and_strips_comments() -> None:
    sample = (
        "{\n"
        "  // line comment\n"
        '  "endpoint": "https://example.com/a//b/*c*/",\n'
        "  /* block\n"
        "     comment */\n"
        '  "items": [1, 2, ],\n'
        "}\n"
    )
    parsed = _parse_jsonc(sample)
    assert parsed["endpoint"] == "https://example.com/a//b/*c*/"
    assert parsed["items"] == [1, 2]


def test_wrangler_jsonc_contract() -> None:
    assert WRANGLER_JSONC.is_file(), f"Missing {WRANGLER_JSONC}"
    config = _parse_jsonc(WRANGLER_JSONC.read_text(encoding="utf-8"))

    assert config["compatibility_date"] == "2026-12-27"
    assert config["observability"]["enabled"] is True
    assert config["observability"]["traces"]["enabled"] is True

    bindings = config["durable_objects"]["bindings"]
    assert isinstance(bindings, list) and bindings
    matching_bindings = [
        b
        for b in bindings
        if b.get("name") == "EXORCISM_COORDINATOR"
        and b.get("class_name") == "ExorcismCoordinatorDO"
    ]
    assert matching_bindings, (
        "Expected EXORCISM_COORDINATOR -> ExorcismCoordinatorDO binding, "
        f"got: {bindings!r}"
    )

    migrations = config["migrations"]
    assert isinstance(migrations, list) and migrations
    assert any(
        "ExorcismCoordinatorDO" in m.get("new_sqlite_classes", [])
        for m in migrations
        if isinstance(m, dict)
    ), f"Expected SQLite DO migration for ExorcismCoordinatorDO, got: {migrations!r}"

    assert config["assets"]["directory"] == "./public"


def test_node_worker_suite() -> None:
    assert WORKER_TEST_MJS.is_file(), f"Missing Node worker test suite: {WORKER_TEST_MJS}"
    proc = subprocess.run(
        ["node", "--test", "apps/exorcist-cloud/test/worker.test.mjs"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node worker suite failed (exit {proc.returncode}).\n"
        f"--- STDOUT ---\n{proc.stdout}\n"
        f"--- STDERR ---\n{proc.stderr}"
    )


def test_hard_privacy_rail_scan() -> None:
    targets = _collect_privacy_scan_targets()
    assert targets, "Privacy scan target list must not be empty"
    patterns = _build_privacy_patterns()
    violations: list[str] = []

    for path in targets:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for label, pattern in patterns.items():
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                violations.append(f"{rel}:{line_no} matched {label}")

    assert not violations, "Hard Privacy Rail violations found:\n" + "\n".join(violations)


def test_zero_invented_concurrency_caps_in_src() -> None:
    assert SRC_DIR.is_dir(), f"Missing source directory: {SRC_DIR}"
    ts_files = sorted(SRC_DIR.rglob("*.ts"))
    assert ts_files, f"No TypeScript sources found under {SRC_DIR}"

    patterns = _build_invented_cap_patterns()
    violations: list[str] = []

    for path in ts_files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for label, pattern in patterns.items():
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                violations.append(f"{rel}:{line_no} matched {label}")

    assert not violations, "Invented concurrency cap patterns found:\n" + "\n".join(violations)


def test_dashboard_html_structure_self_contained_and_xss_hygiene() -> None:
    assert DASHBOARD_HTML.is_file(), f"Missing {DASHBOARD_HTML}"
    html_text = DASHBOARD_HTML.read_text(encoding="utf-8")

    auditor = _DashboardHTMLAuditor()
    auditor.feed(html_text)
    auditor.close()

    assert any(d.lower() == "doctype html" for d in auditor.decls), (
        f"Expected <!DOCTYPE html>, saw declarations: {auditor.decls!r}"
    )
    required_tags = {"html", "head", "body", "style", "script"}
    missing_tags = required_tags - auditor.seen_tags
    assert not missing_tags, f"Missing required HTML tags: {sorted(missing_tags)}"
    assert not auditor.tag_mismatches, f"Mismatched HTML tags: {auditor.tag_mismatches!r}"
    assert not auditor.stack, f"Unclosed HTML tags at EOF: {auditor.stack!r}"
    assert not auditor.external_assets, (
        f"Dashboard must be self-contained; found external assets: {auditor.external_assets!r}"
    )

    required_references = (
        "/api/exorcise",
        "/api/scorecard",
        "/api/metabolic-roi",
        "/api/capsules",
        "#368",
        "MetabolicLedger",
        "Kokoro-82M",
        "GeniusCapsuleV1",
    )
    missing_refs = [ref for ref in required_references if ref not in html_text]
    assert not missing_refs, f"Dashboard missing required references: {missing_refs}"

    xss_sink_pattern = re.compile(r"\b(?:innerHTML|outerHTML|document\.write)\b")
    xss_hits = [
        f"line {html_text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}"
        for m in xss_sink_pattern.finditer(html_text)
    ]
    assert not xss_hits, "Forbidden DOM XSS sinks found in dashboard.html:\n" + "\n".join(xss_hits)
