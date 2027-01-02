"""Unit tests for HZ-3 (#9410) board common helpers normalization & hygiene verifier."""
from __future__ import annotations

import ast
import pathlib

import pytest

from fractalpus.board_cells import _common
from fractalpus.board_cells import board_common_hygiene_verifier as verifier


def _win_path(*parts: str) -> str:
    drive = "C" + ":"
    return drive + "\\" + "\\".join(parts)


def _macos_home(user: str, *parts: str) -> str:
    prefix = "/" + "Us" + "ers/" + user
    return prefix if not parts else prefix + "/" + "/".join(parts)


def _linux_home(user: str, *parts: str) -> str:
    prefix = "/" + "ho" + "me/" + user
    return prefix if not parts else prefix + "/" + "/".join(parts)


def _unc_path(server: str, share: str, *parts: str) -> str:
    base = "\\\\" + server + "\\" + share
    return base if not parts else base + "\\" + "\\".join(parts)


class TestNormalizeBoardPath:
    def test_normalizes_separators_and_prefixes(self) -> None:
        assert verifier.normalize_board_path("  ./fractalpus//board_cells\\_common.py  ") == (
            "fractalpus/board_cells/_common.py"
        )
        assert verifier.normalize_board_path("a/b/../c.py") == "a/c.py"
        assert verifier.normalize_board_path(".") == "."

    def test_relativizes_inside_repo_root(self) -> None:
        repo_root = "/workspace/repo"
        assert verifier.normalize_board_path("/workspace/repo/src/mod.py", repo_root=repo_root) == (
            "src/mod.py"
        )
        assert verifier.normalize_board_path("/workspace/repo", repo_root=repo_root) == "."

    def test_relativizes_windows_path_inside_repo_root(self) -> None:
        root = _win_path("work", "repo")
        inside = _win_path("work", "repo", "src", "app.py")
        assert verifier.normalize_board_path(inside, repo_root=root) == "src/app.py"

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "a\x00b",
            "../escape.py",
            "a/../../escape.py",
            "..\\escape.py",
            "/abs/without/root.py",
        ],
    )
    def test_rejects_invalid_or_escaping_paths(self, bad: str) -> None:
        with pytest.raises(ValueError):
            verifier.normalize_board_path(bad)

    def test_rejects_non_string(self) -> None:
        with pytest.raises(ValueError):
            verifier.normalize_board_path(123)  # type: ignore[arg-type]

    def test_rejects_absolute_outside_repo_root(self) -> None:
        with pytest.raises(ValueError):
            verifier.normalize_board_path("/etc/passwd", repo_root="/workspace/repo")
        with pytest.raises(ValueError):
            verifier.normalize_board_path(
                _win_path("other", "file.py"),
                repo_root=_win_path("work", "repo"),
            )


class TestVerifyPathNormalization:
    def test_clean_paths_pass(self) -> None:
        report = verifier.verify_path_normalization([
            "fractalpus/board_cells/_common.py",
            "tests/test_hz3_board_common_hygiene_verifier.py",
        ])
        assert report["ok"] is True
        assert report["checked_count"] == 2
        assert report["findings"] == []
        assert report["normalized_paths"] == [
            "fractalpus/board_cells/_common.py",
            "tests/test_hz3_board_common_hygiene_verifier.py",
        ]
        assert "T" in report["checked_at"]

    def test_flags_traversal_absolute_and_unnormalized(self) -> None:
        report = verifier.verify_path_normalization([
            "../secret.txt",
            "a\\..\\..\\b.txt",
            "/etc/hosts",
            _win_path("temp", "out.txt"),
            _unc_path("srv", "share", "x.txt"),
            "  ./foo//bar\\baz.py  ",
            "",
            "bad\x00path",
            42,  # type: ignore[list-item]
        ])
        assert report["ok"] is False
        codes = {f["code"] for f in report["findings"]}
        assert verifier.PATH_TRAVERSAL_ESCAPE in codes
        assert verifier.PATH_ABSOLUTE_ESCAPE in codes
        assert verifier.PATH_WHITESPACE_UNNORMALIZED in codes
        assert verifier.PATH_BACKSLASH_UNNORMALIZED in codes
        assert verifier.PATH_DUPLICATE_SLASH in codes
        assert verifier.PATH_DOT_SLASH_PREFIX in codes
        assert verifier.PATH_INVALID in codes

    def test_repo_root_accepts_inside_and_flags_outside(self) -> None:
        repo_root = "/workspace/project"
        report = verifier.verify_path_normalization(
            ["/workspace/project/docs/readme.md", "/outside/file.txt"],
            repo_root=repo_root,
        )
        assert report["ok"] is False
        assert report["normalized_paths"] == ["docs/readme.md"]
        codes = [f["code"] for f in report["findings"]]
        assert codes == [verifier.PATH_OUTSIDE_REPO_ROOT]

    def test_invalid_container_flagged(self) -> None:
        report = verifier.verify_path_normalization("not-a-sequence")  # type: ignore[arg-type]
        assert report["ok"] is False
        assert report["checked_count"] == 0
        assert report["findings"][0]["code"] == verifier.PATH_INVALID


class TestPublicHygieneRedaction:
    def test_detects_unredacted_host_prefixes(self) -> None:
        win_sample = "Error at " + _win_path("dev", "repo", "file.py")
        mac_sample = "Config in " + _macos_home("alice", "proj")
        lin_sample = "Cache at " + _linux_home("bob", ".cache")

        win_hits = verifier.detect_unredacted_host_prefixes(win_sample)
        assert [h["code"] for h in win_hits] == [verifier.HOST_PREFIX_WINDOWS_DRIVE]

        mac_hits = verifier.detect_unredacted_host_prefixes(mac_sample)
        assert [h["code"] for h in mac_hits] == [verifier.HOST_PREFIX_MACOS_HOME]

        lin_hits = verifier.detect_unredacted_host_prefixes(lin_sample)
        assert [h["code"] for h in lin_hits] == [verifier.HOST_PREFIX_LINUX_HOME]

    def test_allows_redacted_placeholders_relative_paths_and_urls(self) -> None:
        safe_values = [
            "<LOCAL_PATH>/file.py",
            "<REPO_ROOT>/fractalpus/board_cells/_common.py",
            "<USER_HOME>/.config/app",
            "~/projects/demo",
            "fractalpus/board_cells/_common.py",
            "https://github.com/josh-p-dev/Fractalpus/issues/9410",
            "https://example.com/" + "ho" + "me/docs",
            "/" + "Us" + "ers/<USER>/repo",
        ]
        report = verifier.verify_public_hygiene_redaction(safe_values)
        assert report["ok"] is True
        assert report["checked_count"] == len(safe_values)
        assert report["findings"] == []

    def test_nested_mapping_and_sequence_detection(self) -> None:
        payload = {
            "meta": {
                "ok": "relative/path.py",
                "nested_list": [
                    "clean text",
                    {"leak": _linux_home("dev", "src")},
                ],
            },
            _macos_home("carol"): "bad key",
            "count": 3,
            "flag": True,
        }
        report = verifier.verify_public_hygiene_redaction(payload)
        assert report["ok"] is False
        codes = {f["code"] for f in report["findings"]}
        assert verifier.HOST_PREFIX_LINUX_HOME in codes
        assert verifier.HOST_PREFIX_MACOS_HOME in codes
        locations = {f["location"] for f in report["findings"]}
        assert "$.meta.nested_list[1].leak" in locations
        assert any(loc.endswith("<key>") for loc in locations)

    def test_invalid_container_flagged(self) -> None:
        report = verifier.verify_public_hygiene_redaction("bare string")  # type: ignore[arg-type]
        assert report["ok"] is False
        assert report["findings"][0]["code"] == verifier.HYGIENE_INVALID_INPUT


class TestCombinedAndCommonHook:
    def test_verify_board_common_hygiene_and_common_hook(self) -> None:
        direct = verifier.verify_board_common_hygiene(
            paths=["fractalpus/board_cells/_common.py"],
            texts={"note": "https://github.com/org/repo"},
        )
        hooked = _common.verify_common_hygiene(
            paths=["fractalpus/board_cells/_common.py"],
            texts={"note": "https://github.com/org/repo"},
        )
        assert direct["ok"] is True
        assert hooked["ok"] is True
        assert hooked["path_report"]["ok"] is True
        assert hooked["hygiene_report"]["ok"] is True
        assert hooked["findings"] == []

    def test_common_hook_surfaces_failures(self) -> None:
        report = _common.verify_common_hygiene(
            paths=["../escape.py"],
            texts=[_win_path("Users", "someone", "secret.txt")],
        )
        assert report["ok"] is False
        assert report["path_report"]["ok"] is False
        assert report["hygiene_report"]["ok"] is False
        codes = {f["code"] for f in report["findings"]}
        assert verifier.PATH_TRAVERSAL_ESCAPE in codes
        assert verifier.HOST_PREFIX_WINDOWS_DRIVE in codes

    def test_module_uses_stdlib_and_no_datetime_utc_import(self) -> None:
        mod_path = pathlib.Path(verifier.__file__)
        source = mod_path.read_text(encoding="utf-8")
        assert "from datetime import UTC" not in source
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "datetime":
                names = {alias.name for alias in node.names}
                assert "UTC" not in names
