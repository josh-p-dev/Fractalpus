"""Tests for the automated truth & privacy CI gate (#1754).

Covers:
1. Media privacy allowlist and raw capture filename blocking
   (`check_media_privacy_gate` & `scan_repo`).
2. Strict Jev honesty guard (`scan_jev_honesty_text` & `scan_repo`).
3. Live repository end-to-end compliance and allowlist schema integrity.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HYGIENE_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"
ALLOWLIST_REL = "assets/approved_media_allowlist.json"

MEDIA_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
)

EXPECTED_LIVE_ALLOWLIST_PATHS: frozenset[str] = frozenset({
    "assets/fractalpus-hero.jpg",
    "assets/lore/fractalpus-octopus-fractalis-agenticus-aug28.jpg",
    "assets/lore/por-que-no-los-dos-may22.jpg",
    "assets/ghost-in-the-shell-swarm-hands.jpg",
})

DISHONEST_JEV_CLAIMS: tuple[str, ...] = (
    "local Jev",
    "$0 Jev",
    "$0-cost Jev",
    "$0 local Jev",
    "`$0` local Jev",
    "$0-cost local Jev",
    "zero-cost Jev",
    "zero cost Jev",
    "zero-cost local Jev",
    "free local Jev",
    "runs Jev locally",
    "run Jev locally",
    "offline Jev",
)

NEGATIVE_PROHIBITION_LINES: tuple[str, ...] = (
    "NEVER 'local Jev'",
    "not a local Jev model",
    "**not** a local Jev model",
    "avoid $0 Jev",
    'assert "local jev" not in lowered',
    "cannot run Jev locally",
)

NON_MODEL_ARTIFACT_LINES: tuple[str, ...] = (
    "local jev_features",
    "local JEV config",
    "local jev cache",
    "offline Jev fallback",
    "offline jev heuristics",
)

EXEMPT_JEV_PATHS: tuple[str, ...] = (
    "scripts/check_public_hygiene.py",
    "tests/test_truth_privacy_hygiene_gate.py",
    "docs/W24B_ROUTING_ECONOMY.md",
    "docs/ROADMAP.md",
)

ENFORCED_JEV_DOC_PATHS: tuple[str, ...] = (
    "README.md",
    "docs/JEV-SETUP.md",
    "docs/NEW_DOC.md",
)


def _load_hygiene_module() -> ModuleType:
    """Load `scripts/check_public_hygiene.py` without `sys.path` mutations."""
    mod_name = "check_public_hygiene"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, str(HYGIENE_PATH))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {mod_name} from {HYGIENE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


check_public_hygiene = _load_hygiene_module()


def _copy_manifest_repo(dest: Path) -> Path:
    """Copy minimal manifest/config/preset files into a clean synthetic temp repo."""
    dest.mkdir(parents=True, exist_ok=True)
    for rel in (
        "plugin.json",
        "pyproject.toml",
        "fractalpus.config.schema.json",
        "fractalpus.config.json",
    ):
        shutil.copy2(REPO_ROOT / rel, dest / rel)
    examples_dest = dest / "examples"
    examples_dest.mkdir(parents=True, exist_ok=True)
    for preset in sorted((REPO_ROOT / "examples").glob("preset-*.json")):
        shutil.copy2(preset, examples_dest / preset.name)
    return dest


def _init_git_repo(repo: Path) -> None:
    """Initialize an isolated git repository with an initial commit."""
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _write_allowlist(repo: Path, payload: object) -> Path:
    allowlist_path = repo / ALLOWLIST_REL
    allowlist_path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        allowlist_path.write_text(payload, encoding="utf-8")
    else:
        allowlist_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return allowlist_path


def _make_entry(
    path: str,
    *,
    kind: str = "synthetic_artwork",
    approved_by: str = "maintainers",
    reason: str = "Approved non-PII synthetic test asset.",
) -> dict[str, str]:
    return {
        "path": path,
        "kind": kind,
        "approved_by": approved_by,
        "reason": reason,
    }


def _valid_allowlist(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "allowed_kinds": ["synthetic_artwork", "brand_diagram"],
        "entries": entries if entries is not None else [],
    }


def _write_file(repo: Path, rel_path: str, content: bytes | str) -> Path:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# 1. Media Privacy Gate (check_media_privacy_gate & scan_repo)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ext", MEDIA_EXTENSIONS)
def test_all_12_media_extensions_fail_when_unallowlisted(tmp_path: Path, ext: str) -> None:
    repo = _copy_manifest_repo(tmp_path / f"unallowlisted_{ext.lstrip('.')}")
    _init_git_repo(repo)
    _write_allowlist(repo, _valid_allowlist([]))

    rel_media = f"assets/sample{ext}"
    _write_file(repo, rel_media, b"\x00\x01\x02\x03binary-media")

    findings = check_public_hygiene.check_media_privacy_gate(repo)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "unallowlisted_media_asset"
        and f["path"] == rel_media
        for f in findings
    ), findings

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "unallowlisted_media_asset"
        and f["path"] == rel_media
        for f in report["findings"]
    ), report["findings"]


def test_properly_allowlisted_media_entries_pass(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "allowlisted_ok")
    _init_git_repo(repo)

    _write_file(repo, "assets/art.png", b"\x89PNG\r\n\x1a\nart")
    _write_file(repo, "assets/diagram.webp", b"RIFF\x00\x00\x00\x00WEBP")
    _write_allowlist(
        repo,
        _valid_allowlist([
            _make_entry("assets/art.png", kind="synthetic_artwork"),
            _make_entry("assets/diagram.webp", kind="brand_diagram"),
        ]),
    )

    assert check_public_hygiene.check_media_privacy_gate(repo) == []
    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []


def test_missing_allowlist_in_git_repo_with_media_fails(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "missing_allowlist")
    _init_git_repo(repo)
    _write_file(repo, "assets/untracked.jpg", b"\xff\xd8\xff\xe0jpg")

    findings = check_public_hygiene.check_media_privacy_gate(repo)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "missing_media_allowlist"
        and f["path"] == ALLOWLIST_REL
        for f in findings
    ), findings

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "missing_media_allowlist"
        and f["path"] == ALLOWLIST_REL
        for f in report["findings"]
    ), report["findings"]


@pytest.mark.parametrize(
    ("case_id", "payload"),
    [
        ("malformed_json", "{not valid json"),
        ("non_object_top_level", ["not", "an", "object"]),
        (
            "wrong_schema_version",
            {
                "schema_version": "2.0",
                "allowed_kinds": ["synthetic_artwork", "brand_diagram"],
                "entries": [],
            },
        ),
        (
            "invalid_kind_screenshot",
            _valid_allowlist([_make_entry("assets/art.png", kind="screenshot")]),
        ),
        (
            "invalid_kind_photo",
            _valid_allowlist([_make_entry("assets/art.png", kind="photo")]),
        ),
        (
            "missing_approved_by",
            _valid_allowlist([{
                "path": "assets/art.png",
                "kind": "synthetic_artwork",
                "reason": "Missing approver.",
            }]),
        ),
        (
            "empty_approved_by",
            _valid_allowlist([_make_entry("assets/art.png", approved_by="   ")]),
        ),
        (
            "missing_reason",
            _valid_allowlist([{
                "path": "assets/art.png",
                "kind": "synthetic_artwork",
                "approved_by": "maintainers",
            }]),
        ),
        (
            "empty_reason",
            _valid_allowlist([_make_entry("assets/art.png", reason="  ")]),
        ),
        (
            "duplicate_path",
            _valid_allowlist([
                _make_entry("assets/art.png"),
                _make_entry("assets/art.png", kind="brand_diagram"),
            ]),
        ),
        (
            "path_traversal_dotdot",
            _valid_allowlist([_make_entry("assets/../escape.png")]),
        ),
        (
            "backslash_path",
            _valid_allowlist([_make_entry("assets\\art.png")]),
        ),
        (
            "leading_slash_path",
            _valid_allowlist([_make_entry("/assets/art.png")]),
        ),
        (
            "forbidden_name_screenshot",
            _valid_allowlist([_make_entry("assets/ui_screenshot.png")]),
        ),
        (
            "forbidden_name_screen_capture",
            _valid_allowlist([_make_entry("assets/demo_screen_capture.mp4")]),
        ),
        (
            "forbidden_name_desktop_capture",
            _valid_allowlist([_make_entry("assets/desktop_capture_01.jpg")]),
        ),
    ],
)
def test_invalid_allowlist_cases_fail(tmp_path: Path, case_id: str, payload: object) -> None:
    repo = _copy_manifest_repo(tmp_path / f"invalid_{case_id}")
    _init_git_repo(repo)
    _write_allowlist(repo, payload)

    findings = check_public_hygiene.check_media_privacy_gate(repo)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "invalid_media_allowlist"
        and f["path"] == ALLOWLIST_REL
        for f in findings
    ), (case_id, findings)

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False, (case_id, report)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "invalid_media_allowlist"
        and f["path"] == ALLOWLIST_REL
        for f in report["findings"]
    ), (case_id, report["findings"])


def test_premerged_future_allowlist_entry_absent_on_disk_passes(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "future_allowlist")
    _init_git_repo(repo)
    future_rel = "assets/ghost-in-the-shell-swarm-hands.jpg"
    assert not (repo / future_rel).exists()
    _write_allowlist(
        repo,
        _valid_allowlist([
            _make_entry(future_rel, kind="synthetic_artwork", reason="Pre-merged future artwork."),
        ]),
    )

    assert check_public_hygiene.check_media_privacy_gate(repo) == []
    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []


@pytest.mark.parametrize(
    "rel_path",
    [
        "screenshot.png",
        "docs/My_ScreenShot_2026.PNG",
        "nested/dir/screen_capture_notes.txt",
        "assets/SCREEN_CAPTURE.mp4",
        "logs/desktop_capture_01.md",
        "media/Desktop_Capture.webp",
    ],
)
def test_raw_capture_filenames_blocked_in_non_git_dir(tmp_path: Path, rel_path: str) -> None:
    repo = _copy_manifest_repo(tmp_path / "non_git_capture")
    content: bytes | str = b"\x00\x01capture" if Path(rel_path).suffix in MEDIA_EXTENSIONS else "note\n"
    _write_file(repo, rel_path, content)

    findings = check_public_hygiene.check_media_privacy_gate(repo)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "forbidden_capture_filename"
        and f["path"] == rel_path
        for f in findings
    ), findings

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "forbidden_capture_filename"
        and f["path"] == rel_path
        for f in report["findings"]
    ), report["findings"]


@pytest.mark.parametrize(
    "rel_path",
    [
        "assets/ui_screenshot.png",
        "assets/Screen_Capture_01.jpg",
        "assets/desktop_capture.webm",
    ],
)
def test_raw_capture_filenames_blocked_even_when_allowlisted(tmp_path: Path, rel_path: str) -> None:
    repo = _copy_manifest_repo(tmp_path / "allowlisted_capture")
    _init_git_repo(repo)
    _write_file(repo, rel_path, b"\x00\x01capture")
    _write_allowlist(repo, _valid_allowlist([_make_entry(rel_path)]))

    findings = check_public_hygiene.check_media_privacy_gate(repo)
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "forbidden_capture_filename"
        and f["path"] == rel_path
        for f in findings
    ), findings
    assert any(
        f["kind"] == "privacy_media"
        and f["rule"] == "invalid_media_allowlist"
        and f["path"] == ALLOWLIST_REL
        for f in findings
    ), findings

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False


def test_exempt_test_capture_filenames_pass(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "exempt_test_captures")
    _write_file(repo, "tests/fixtures/sample_screenshot.txt", "fixture text\n")
    _write_file(repo, "tests/test_screenshot_guard.py", "def test_ok() -> None:\n    assert True\n")

    assert check_public_hygiene.check_media_privacy_gate(repo) == []
    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []


def test_non_git_temp_dir_without_allowlist_allows_generic_media(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "non_git_generic_media")
    _write_file(repo, "image.png", b"\x89PNG\r\n\x1a\ngeneric")

    assert not (repo / ".git").exists()
    assert not (repo / ALLOWLIST_REL).exists()
    assert check_public_hygiene.check_media_privacy_gate(repo) == []

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []


# ---------------------------------------------------------------------------
# 2. Strict Jev Honesty Guard (scan_jev_honesty_text & scan_repo)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("claim", DISHONEST_JEV_CLAIMS)
def test_dishonest_jev_claims_fail(claim: str) -> None:
    text = f"Fractalpus uses {claim} for fast routing.\n"
    findings = check_public_hygiene.scan_jev_honesty_text("docs/NEW_DOC.md", text)
    assert len(findings) >= 1, (claim, findings)
    assert all(
        f["kind"] == "jev_honesty" and f["rule"] == "dishonest_jev_claim"
        for f in findings
    ), findings
    assert findings[0]["path"] == "docs/NEW_DOC.md"
    assert findings[0]["line"] == 1
    assert isinstance(findings[0]["column"], int) and findings[0]["column"] >= 1


@pytest.mark.parametrize("line", NEGATIVE_PROHIBITION_LINES)
def test_jev_negative_prohibition_lines_pass(line: str) -> None:
    assert check_public_hygiene.scan_jev_honesty_text("README.md", f"{line}\n") == []


@pytest.mark.parametrize("line", NON_MODEL_ARTIFACT_LINES)
def test_jev_non_model_artifact_nouns_and_word_boundaries_pass(line: str) -> None:
    assert check_public_hygiene.scan_jev_honesty_text("docs/NEW_DOC.md", f"Check {line}.\n") == []


@pytest.mark.parametrize("rel_path", EXEMPT_JEV_PATHS)
def test_jev_exempt_paths_pass(rel_path: str) -> None:
    text = "Legacy or self-def line mentioning local Jev and $0-cost Jev and offline Jev.\n"
    assert check_public_hygiene.scan_jev_honesty_text(rel_path, text) == []
    win_path = rel_path.replace("/", "\\")
    assert check_public_hygiene.scan_jev_honesty_text(win_path, text) == []


@pytest.mark.parametrize("rel_path", ENFORCED_JEV_DOC_PATHS)
def test_jev_enforced_docs_fail_in_scan_jev_and_scan_repo(tmp_path: Path, rel_path: str) -> None:
    text = "You can rely on local Jev for zero-cost routing.\n"
    direct = check_public_hygiene.scan_jev_honesty_text(rel_path, text)
    assert any(
        f["kind"] == "jev_honesty"
        and f["rule"] == "dishonest_jev_claim"
        and f["path"] == rel_path
        for f in direct
    ), direct

    repo = _copy_manifest_repo(tmp_path / f"jev_{Path(rel_path).stem}")
    _write_file(repo, rel_path, text)
    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert any(
        f["kind"] == "jev_honesty"
        and f["rule"] == "dishonest_jev_claim"
        and f["path"] == rel_path
        for f in report["findings"]
    ), report["findings"]


def test_jev_windows_path_normalized_in_finding() -> None:
    findings = check_public_hygiene.scan_jev_honesty_text(
        "docs\\NEW_DOC.md",
        "Use free local Jev here.\n",
    )
    assert len(findings) == 1
    assert findings[0]["kind"] == "jev_honesty"
    assert findings[0]["rule"] == "dishonest_jev_claim"
    assert findings[0]["path"] == "docs/NEW_DOC.md"


# ---------------------------------------------------------------------------
# 3. Live Repository End-to-End
# ---------------------------------------------------------------------------


def test_live_repo_scan_passes_cleanly() -> None:
    report = check_public_hygiene.scan_repo(REPO_ROOT)
    assert report["ok"] is True, report["findings"]
    blocking = [f for f in report["findings"] if f.get("severity") != "warning"]
    assert blocking == [], blocking


def test_live_media_allowlist_valid_and_contains_expected_assets() -> None:
    allowlist_path = REPO_ROOT / ALLOWLIST_REL
    assert allowlist_path.is_file(), f"Missing {allowlist_path}"

    data = json.loads(allowlist_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data["schema_version"] == "1.0"
    assert set(data["allowed_kinds"]) == {"synthetic_artwork", "brand_diagram"}

    entries = data["entries"]
    assert isinstance(entries, list)

    seen_paths: set[str] = set()
    for entry in entries:
        assert isinstance(entry, dict)
        for field in ("path", "kind", "approved_by", "reason"):
            value = entry.get(field)
            assert isinstance(value, str) and value.strip(), (entry, field)
        assert entry["kind"] in {"synthetic_artwork", "brand_diagram"}
        assert entry["path"] not in seen_paths, f"Duplicate path: {entry['path']}"
        seen_paths.add(entry["path"])

    missing = EXPECTED_LIVE_ALLOWLIST_PATHS - seen_paths
    assert not missing, f"Missing expected allowlist entries: {sorted(missing)}"
