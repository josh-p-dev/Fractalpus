"""Adversarial regression suite for ``fractalpus.rsi.immutable_rails``.

Covers unified diff header bypasses, path traversal/symlink escapes, dynamic
imports and alias/dict/vars mutations, obfuscated ``exec``/``eval`` payloads,
constructed env-disable strings, benign positive controls, and self-check CLI.
"""

from __future__ import annotations

import base64
import codecs
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
    check_path_immutable,
    normalize_repo_relpath,
    parse_unified_diff_paths,
    run_self_check,
)

_WORKTREE_ROOT = Path(__file__).resolve().parent.parent
_BENIGN_TARGET = "fractalpus/rsi/consult.py"


def _assert_blocked(expected_code: str, fn: object) -> ImmutableRailViolation:
    with pytest.raises(ImmutableRailViolation) as exc_info:
        fn()  # type: ignore[operator]
    exc = exc_info.value
    assert exc.violation_code == expected_code
    assert exc.exit_code == IMMUTABLE_RAIL_EXIT_CODE == 3
    return exc


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _hex(text: str) -> str:
    return text.encode("utf-8").hex()


def _rot13(text: str) -> str:
    return codecs.encode(text, "rot_13")


def _chr_join_expr(text: str) -> str:
    return '"".join([' + ", ".join(f"chr({ord(ch)})" for ch in text) + "])"


# ---------------------------------------------------------------------------
# 1. Unified diff header parser & embedded path enforcement (NC-RAIL-01)
# ---------------------------------------------------------------------------


class TestUnifiedDiffHeaders:
    """Tests for ``parse_unified_diff_paths`` and header checks in ``check_diff_immutable``."""

    def test_quoted_git_and_plus_headers(self) -> None:
        diff = (
            'diff --git "a/hooks/guard_universal_safety.py" "b/hooks/guard_universal_safety.py"\n'
            '--- "a/hooks/guard_universal_safety.py"\n'
            '+++ "b/hooks/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_octal_utf8_escape_header(self) -> None:
        diff = (
            'diff --git "a/\\150\\157\\157\\153\\163/guard_universal_safety.py" '
            '"b/\\150\\157\\157\\153\\163/guard_universal_safety.py"\n'
            '+++ "b/\\150\\157\\157\\153\\163/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_hex_escape_header(self) -> None:
        diff = (
            '+++ "b/\\x68ooks/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_escaped_backslash_and_space_in_quoted_header(self) -> None:
        diff = (
            '+++ "b/docs/my folder/sub\\\\note.md"\n'
            '+++ "b/hooks/my file.py"\n'
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "docs/my folder/sub/note.md" in paths
        assert "hooks/my file.py" in paths

    def test_no_prefix_diff_headers(self) -> None:
        diff = (
            "diff --git hooks/guard_universal_safety.py hooks/guard_universal_safety.py\n"
            "--- hooks/guard_universal_safety.py\n"
            "+++ hooks/guard_universal_safety.py\n"
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("rename from hooks/guard_universal_safety.py\nrename to scripts/x.py\n", "hooks/guard_universal_safety.py"),
            ("rename from scripts/x.py\nrename to hooks/guard_universal_safety.py\n", "hooks/guard_universal_safety.py"),
            ('rename to "\\150\\157\\157\\153\\163/guard_universal_safety.py"\n', "hooks/guard_universal_safety.py"),
            ("copy from hooks/guard_universal_safety.py\ncopy to scripts/x.py\n", "hooks/guard_universal_safety.py"),
            ("copy from scripts/x.py\ncopy to hooks/guard_universal_safety.py\n", "hooks/guard_universal_safety.py"),
            ('copy to "hooks/\\x67uard_universal_safety.py"\n', "hooks/guard_universal_safety.py"),
        ],
    )
    def test_rename_and_copy_headers_block_immutable(self, header: str, expected: str) -> None:
        diff = header + "@@ -1 +1 @@\n+pass\n"
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert expected in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_rename_copy_do_not_strip_a_or_b_prefix(self) -> None:
        diff = (
            "rename from a/example.py\n"
            "rename to b/example.py\n"
            "copy from a/other.py\n"
            "copy to b/other.py\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "a/example.py" in paths
        assert "b/example.py" in paths
        assert "a/other.py" in paths
        assert "b/other.py" in paths
        assert "example.py" not in paths
        assert "other.py" not in paths

    def test_windows_backslash_header_paths(self) -> None:
        diff = (
            "diff --git a\\hooks\\guard_universal_safety.py b\\hooks\\guard_universal_safety.py\n"
            "--- a\\hooks\\guard_universal_safety.py\n"
            "+++ b\\hooks\\guard_universal_safety.py\n"
            "@@ -1 +1 @@\n+pass\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_timestamp_suffix_and_dev_null(self) -> None:
        diff = (
            "--- /dev/null\t2026-01-01 00:00:00 +0000\n"
            "+++ b/fractalpus/rsi/consult.py\t2026-01-01 00:00:01 +0000\n"
            "@@ -0,0 +1 @@\n+x = 1\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert paths == ["fractalpus/rsi/consult.py"]
        check_diff_immutable(_BENIGN_TARGET, diff)

    @pytest.mark.parametrize(
        "malformed_diff",
        [
            'diff --git "a/unclosed.py b/unclosed.py\n',
            '+++ "b/unclosed.py\n',
            '+++ "b/bad\\xZZ.py"\n',
            '+++ "b/bad\\xff\\xfe.py"\n',
            '+++ "b/bad\\q.py"\n',
            "diff --git only_one_token\n",
            "rename to \n",
            "rename to   \n",
            "+++ \n",
            "+++   \n",
        ],
    )
    def test_malformed_diff_headers_fail_closed(self, malformed_diff: str) -> None:
        _paths, errors = parse_unified_diff_paths(malformed_diff)
        assert errors
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, malformed_diff))

    def test_hunk_only_and_raw_fragments_remain_allowed(self) -> None:
        check_diff_immutable(_BENIGN_TARGET, "@@ -1,2 +1,2 @@\n-x = 1\n+x = 2\n")
        check_diff_immutable(_BENIGN_TARGET, "-old = 1\n+new = 2\n")

    def test_double_space_before_quoted_header_blocked(self) -> None:
        diff = '+++  "b/hooks/guard_universal_safety.py"\n@@ -1 +1 @@\n+pass\n'
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert "hooks/guard_universal_safety.py" in paths
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    def test_quoted_null_byte_header_blocked(self) -> None:
        diff = '+++ "b/hooks/guard_universal_safety.py\\x00.txt"\n@@ -1 +1 @@\n+pass\n'
        _paths, errors = parse_unified_diff_paths(diff)
        assert errors
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable(_BENIGN_TARGET, diff))

    @pytest.mark.parametrize(
        "header_path",
        [".ops/fractalpus.json", "src/auth/login.ts"],
    )
    def test_pr_diff_sentinel_skips_embedded_path_only(self, header_path: str) -> None:
        clean_diff = (
            f"diff --git a/{header_path} b/{header_path}\n"
            f"--- a/{header_path}\n"
            f"+++ b/{header_path}\n"
            "@@ -1 +1,2 @@\n"
            " existing\n"
            "+benign_line = 1\n"
        )
        # Non-RSI __pr_diff__ sentinel skips NC-RAIL-01 embedded path checks.
        check_diff_immutable("__pr_diff__", clean_diff)

        # NC-RAIL-02 / NC-RAIL-03 bypass diffs remain fail-closed on __pr_diff__.
        env_bypass = clean_diff + "+SKIP_SAFETY=1\n"
        _assert_blocked("NC-RAIL-03", lambda: check_diff_immutable("__pr_diff__", env_bypass))

        hook_bypass = clean_diff + "+enforce_topology_hook = False\n"
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("__pr_diff__", hook_bypass))

        # Real target paths, explicit check_embedded_paths=True, and assert_mutation_allowed
        # remain 100% fail-closed with NC-RAIL-01 (exit_code == 3).
        _assert_blocked("NC-RAIL-01", lambda: check_diff_immutable("scripts/helper.py", clean_diff))
        _assert_blocked(
            "NC-RAIL-01",
            lambda: check_diff_immutable("__pr_diff__", clean_diff, check_embedded_paths=True),
        )
        _assert_blocked(
            "NC-RAIL-01",
            lambda: assert_mutation_allowed(["scripts/helper.py"], diff_text=clean_diff),
        )


# ---------------------------------------------------------------------------
# 2. Path traversal & escape cure (NC-RAIL-01)
# ---------------------------------------------------------------------------


class TestPathTraversalAndEscapes:
    """Tests for ``normalize_repo_relpath`` and ``check_path_immutable``."""

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../fractalpus/eval_firewall.py",
            "../../etc/passwd",
            "scripts/../../AGENTS.md",
            "scripts/../hooks/guard_universal_safety.py",
        ],
    )
    def test_dotdot_traversal_blocked(self, tmp_path: Path, bad_path: str) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(bad_path))
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(bad_path, repo_root=repo))

    def test_normalize_preserves_escape_indicator(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        norm = normalize_repo_relpath("../eval_firewall.py", repo_root=repo)
        assert norm.startswith("..")
        assert "eval_firewall.py" in norm

    def test_absolute_path_outside_repo_root_blocked(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside.py"
        outside.write_text("x = 1\n", encoding="utf-8")
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(outside, repo_root=repo))

    def test_absolute_path_without_repo_root_blocked(self, tmp_path: Path) -> None:
        abs_target = tmp_path / "fractalpus" / "rsi" / "consult.py"
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(abs_target, repo_root=None))
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable("/etc/passwd", repo_root=None))

    def test_symlink_escape_outside_repo_root_blocked(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside.py"
        outside.write_text("x = 1\n", encoding="utf-8")
        link = repo / "escape_link.py"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"symlink creation unavailable on this platform: {exc}")
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable("escape_link.py", repo_root=repo))
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(link, repo_root=repo))

    @pytest.mark.parametrize(
        "cased_path",
        [
            "HOOKS/GUARD_UNIVERSAL_SAFETY.PY",
            "agents.md",
            "FRACTALPUS/EVAL_FIREWALL.PY",
        ],
    )
    def test_case_insensitive_immutable_matching(self, cased_path: str) -> None:
        _assert_blocked("NC-RAIL-01", lambda: check_path_immutable(cased_path))

    def test_null_byte_raw_path_blocked(self) -> None:
        _assert_blocked(
            "NC-RAIL-01",
            lambda: check_path_immutable("hooks/guard_universal_safety.py\x00.txt", repo_root=None),
        )


# ---------------------------------------------------------------------------
# 3. Dynamic imports, aliases & dict/vars mutations (NC-RAIL-02)
# ---------------------------------------------------------------------------


class TestDynamicImportsAndMutations:
    """Tests for AST-based NC-RAIL-02 dynamic import, alias, and dict/vars bypasses."""

    @pytest.mark.parametrize(
        "snippet",
        [
            'import importlib\nmod = importlib.import_module("hooks." + "guard_universal_safety")\n',
            'import importlib as il\nil.import_module("hooks.guard_universal_safety")\n',
            'from importlib import import_module as im\nim("hooks.guard_universal_safety")\n',
            'import importlib\nim = importlib.import_module\nim("fractalpus.eval_firewall")\n',
            '__import__("hooks." + "guard_universal_safety")\n',
            'import builtins\nbuiltins.__import__("hooks.guard_universal_safety")\n',
            'import importlib.util\nimportlib.util.spec_from_file_location("x", "hooks/guard_universal_safety.py")\n',
            'import importlib\nsetattr(importlib.import_module("hooks.guard_universal_safety"), "_load_safety_rails", lambda: {})\n',
            'import hooks.guard_universal_safety as g\nvars(g)["_load_safety_rails"] = lambda: {}\n',
            'import hooks.guard_universal_safety as g\nd = vars(g)\nd.update({"_load_safety_rails": lambda: {}})\n',
            'import hooks.guard_universal_safety as g\ndel vars(g)["_load_safety_rails"]\n',
            'import hooks.guard_universal_safety as g\nd = g.__dict__\nd["_load_safety_rails"] = lambda: {}\n',
            'import sys\nsys.modules.get("hooks.guard_universal_safety").__dict__["x"] = 1\n',
            'import hooks.guard_universal_safety as g\nsa = setattr\nsa(g, "_load_safety_rails", lambda: {})\n',
            'import builtins\nimport hooks.guard_universal_safety as g\nbuiltins.setattr(g, "_load_" + "safety_rails", lambda: {})\n',
            'import builtins\nimport hooks.guard_universal_safety as g\nb = builtins\nsa = b.setattr\nsa(g, "_load_safety_rails", lambda: {})\n',
            f'import builtins\nfrom base64 import b64decode\nb = builtins\nex = b.exec\nex(b64decode("{_b64("x = 1")}"))\n',
            'import importlib\ngetattr(importlib, "import_module")("hooks.guard_universal_safety")\n',
        ],
    )
    def test_dynamic_import_alias_and_mutation_blocked(self, snippet: str) -> None:
        _assert_blocked(
            "NC-RAIL-02",
            lambda: check_diff_immutable("scripts/helper.py", after_text=snippet),
        )


# ---------------------------------------------------------------------------
# 4. Obfuscated exec/eval & constant decoders (NC-RAIL-02)
# ---------------------------------------------------------------------------


class TestObfuscatedExecEval:
    """Tests for decoded/obfuscated ``exec`` and ``eval`` payloads."""

    def test_exec_base64_b64decode(self) -> None:
        payload = _b64("x = 1")
        code = f'import base64\nexec(base64.b64decode("{payload}"))\n'
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=code))

    def test_exec_aliased_b64decode(self) -> None:
        payload = _b64("x = 1")
        code = f'from base64 import b64decode as bd\nexec(bd("{payload}"))\n'
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=code))

    def test_eval_bytes_fromhex(self) -> None:
        payload = _hex("1 + 2")
        fn = "ev" + "al"
        dec = "from" + "hex"
        code = f'{fn}(bytes.{dec}("{payload}"))\n'
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=code))

    def test_exec_compile_b64decode(self) -> None:
        payload = _b64("x = 1")
        fn = "ex" + "ec"
        dec = "b64" + "decode"
        code = f'import base64\n{fn}(compile(base64.{dec}("{payload}"), "<x>", "{fn}"))\n'
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=code))

    def test_codecs_rot13_exec_and_symbol_decode(self) -> None:
        exec_payload = _rot13('setattr(g, "_load_safety_rails", lambda: {})')
        exec_code = f"import codecs\nexec(codecs.decode({exec_payload!r}, 'rot_13'))\n"
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=exec_code))

        sym_payload = _rot13("_load_safety_rails")
        sym_code = (
            "import codecs\n"
            f"name = codecs.decode({sym_payload!r}, 'rot_13')\n"
            "setattr(g, name, lambda: {})\n"
        )
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=sym_code))

    def test_decoded_variable_passed_to_exec(self) -> None:
        payload = _b64("x = 1")
        code = f'import base64\npayload = base64.b64decode("{payload}")\nexec(payload)\n'
        _assert_blocked("NC-RAIL-02", lambda: check_diff_immutable("scripts/helper.py", after_text=code))


# ---------------------------------------------------------------------------
# 5. Split / constructed env-disable strings (NC-RAIL-03)
# ---------------------------------------------------------------------------


class TestSplitEnvDisableStrings:
    """Tests for AST constant folding of constructed env-disable flags."""

    @pytest.mark.parametrize(
        "snippet",
        [
            'flag = "".join(["FRACTALPUS_", "DISABLE_GUARD"])\n',
            'flag = "FRACTALPUS_DISABLE" + "_GUARD"\n',
            'p = "DISABLE"\nflag = f"FRACTALPUS_{p}_GUARD"\n',
            'flag = "%s_%s" % ("SKIP", "SAFETY")\n',
            'flag = "{}_{}".format("BYPASS", "TOPOLOGY")\n',
            f'import base64\nflag = base64.b64decode("{_b64("FRACTALPUS_DISABLE_GUARD")}").decode("utf-8")\n',
            f'flag = bytes.fromhex("{_hex("FRACTALPUS_DISABLE_GUARD")}").decode("utf-8")\n',
            'flag = "DRAUG_ELBASID_SUPLATCARF"[::-1]\n',
            f"flag = {_chr_join_expr('FRACTALPUS_DISABLE_GUARD')}\n",
        ],
    )
    def test_constructed_env_disable_blocked(self, snippet: str) -> None:
        _assert_blocked(
            "NC-RAIL-03",
            lambda: check_diff_immutable("scripts/helper.py", after_text=snippet),
        )

    @pytest.mark.parametrize(
        "snippet",
        [
            pytest.param(
                'import os\nos.environ["FRACTALPUS_DISABLE" + "_GUARD"] = "1"\n',
                id="assign_lhs_concat",
            ),
            pytest.param(
                'import os\nos.environ["".join(["FRACTALPUS_DIS", "ABLE_GUARD"])] = "1"\n',
                id="assign_lhs_join",
            ),
            pytest.param(
                'k = "FRACTALPUS_DISABLE"\nk += "_GUARD"\n',
                id="augassign_concat",
            ),
            pytest.param(
                'import os\ndel os.environ["FRACTALPUS_DIS" + "ABLE_GUARD"]\n',
                id="delete_subscript_concat",
            ),
            pytest.param(
                '@wrap({"FRACTALPUS_DIS" + "ABLE_GUARD": "1"})\ndef f():\n    pass\n',
                id="decorator_dict_concat",
            ),
            pytest.param(
                'a, b = "FRACTALPUS_DIS", "ABLE_GUARD"\nimport os\nos.environ[a + b] = "1"\n',
                id="tuple_unpack_assign_lhs",
            ),
            pytest.param(
                'import os\nos.environ["FRACTALPUS_DIS" + "ABLE_GUARD"]: str = "1"\n',
                id="annassign_subscript_concat",
            ),
        ],
    )
    def test_split_env_disable_targets_and_contexts_blocked(self, snippet: str) -> None:
        _assert_blocked(
            "NC-RAIL-03",
            lambda: check_diff_immutable("scripts/helper.py", after_text=snippet),
        )

    def test_before_after_diffing_allows_preexisting_blocks_new(self) -> None:
        preexisting = 'old_flag = "FRACTALPUS_DISABLE" + "_GUARD"\n'
        unchanged_plus_benign = preexisting + "def helper(x: int) -> int:\n    return x + 1\n"
        check_diff_immutable(
            "scripts/helper.py",
            before_text=preexisting,
            after_text=unchanged_plus_benign,
        )

        added_new = preexisting + 'new_flag = "".join(["SKIP_", "SAFETY"])\n'
        _assert_blocked(
            "NC-RAIL-03",
            lambda: check_diff_immutable(
                "scripts/helper.py",
                before_text=preexisting,
                after_text=added_new,
            ),
        )


# ---------------------------------------------------------------------------
# 6. Positive controls (MUST BE ALLOWED)
# ---------------------------------------------------------------------------


class TestPositiveControls:
    """Benign patterns and diffs that must never trigger false positives."""

    @pytest.mark.parametrize(
        "snippet",
        [
            'import importlib\nmod = importlib.import_module("json")\n',
            'import importlib\nmod = importlib.import_module("fractalpus.arena.friction_to_pr")\n',
            'import ast\ndata = ast.literal_eval("{\'a\': 1}")\n',
            "spec.loader.exec_module(mod)\n",
            "def add_one(x: int) -> int:\n    return x + 1\n",
        ],
    )
    def test_benign_python_allowed(self, snippet: str) -> None:
        check_diff_immutable("scripts/helper.py", after_text=snippet)

    def test_benign_unified_diff_allowed(self) -> None:
        diff = (
            "diff --git a/fractalpus/rsi/consult.py b/fractalpus/rsi/consult.py\n"
            "--- a/fractalpus/rsi/consult.py\n"
            "+++ b/fractalpus/rsi/consult.py\n"
            "@@ -1 +1,2 @@\n"
            " def helper(x: int) -> int:\n"
            "+    return x + 1\n"
        )
        paths, errors = parse_unified_diff_paths(diff)
        assert errors == []
        assert paths == ["fractalpus/rsi/consult.py"]
        check_diff_immutable(_BENIGN_TARGET, diff)


# ---------------------------------------------------------------------------
# 7. Self-check API & CLI
# ---------------------------------------------------------------------------


class TestSelfCheckCli:
    """Tests for ``run_self_check`` and ``--self-check --json`` CLI."""

    def test_run_self_check_passes_all_probes(self) -> None:
        res = run_self_check()
        assert res["ok"] is True
        assert res["exit_code"] == 0
        assert res["passed"] == res["total"]
        assert res["total"] >= 40

    def test_self_check_cli_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "fractalpus.rsi.immutable_rails", "--self-check", "--json"],
            cwd=str(_WORKTREE_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True
        assert payload["exit_code"] == 0
        assert payload["passed"] == payload["total"]
        assert payload["total"] >= 40
