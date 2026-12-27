"""Real 3-way conflict tests for WN2-05 Semantic AST Auto-Merger."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells import (
    SemanticMergeResult,
    list_exported_symbols,
    semantic_ast_merge_python,
)


def _exec_module(source: str) -> dict[str, Any]:
    """Parse and execute merged Python source in an isolated namespace."""
    ast.parse(source)
    ns: dict[str, Any] = {}
    exec(compile(source, "<merged>", "exec"), ns)
    return ns


def test_package_export_and_discovery() -> None:
    assert "semantic_ast_merge_python" in list_exported_symbols()
    assert "SemanticMergeResult" in list_exported_symbols()
    assert callable(semantic_ast_merge_python)
    assert SemanticMergeResult is not None


def test_disjoint_line_adjacent_functions_merge_and_execute() -> None:
    base = (
        "def alpha(x: int) -> int:\n"
        "    return x + 1\n"
        "def beta(y: int) -> int:\n"
        "    return y * 2\n"
    )
    ours = (
        "def alpha(x: int) -> int:\n"
        "    return x + 10\n"
        "def beta(y: int) -> int:\n"
        "    return y * 2\n"
    )
    theirs = (
        "def alpha(x: int) -> int:\n"
        "    return x + 1\n"
        "def beta(y: int) -> int:\n"
        "    return y * 20\n"
    )
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.conflicts == ()
    assert res.merged_source is not None
    assert set(res.resolved_symbols) == {"alpha", "beta"}

    ns = _exec_module(res.merged_source)
    assert ns["alpha"](5) == 15
    assert ns["beta"](5) == 100


def test_disjoint_classes_and_new_eof_symbols_merge() -> None:
    base = (
        "class Foo:\n"
        "    def value(self) -> int:\n"
        "        return 1\n"
        "class Bar:\n"
        "    def value(self) -> int:\n"
        "        return 2\n"
    )
    ours = (
        "class Foo:\n"
        "    def value(self) -> int:\n"
        "        return 11\n"
        "class Bar:\n"
        "    def value(self) -> int:\n"
        "        return 2\n"
        "\n"
        "def added_by_ours() -> str:\n"
        "    return 'ours'\n"
    )
    theirs = (
        "class Foo:\n"
        "    def value(self) -> int:\n"
        "        return 1\n"
        "class Bar:\n"
        "    def value(self) -> int:\n"
        "        return 22\n"
        "\n"
        "class AddedByTheirs:\n"
        "    tag = 'theirs'\n"
    )
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.merged_source is not None
    ns = _exec_module(res.merged_source)
    assert ns["Foo"]().value() == 11
    assert ns["Bar"]().value() == 22
    assert ns["added_by_ours"]() == "ours"
    assert ns["AddedByTheirs"].tag == "theirs"


def test_disjoint_imports_with_future_and_dedup() -> None:
    base = (
        '"""Module doc."""\n'
        "import os\n"
        "\n"
        "def get_sep() -> str:\n"
        "    return os.sep\n"
    )
    ours = (
        '"""Module doc."""\n'
        "from __future__ import annotations\n"
        "import os\n"
        "import json\n"
        "from pathlib import Path\n"
        "\n"
        "def get_sep() -> str:\n"
        "    return os.sep\n"
    )
    theirs = (
        '"""Module doc."""\n'
        "from __future__ import annotations\n"
        "import os\n"
        "import json\n"
        "import math as m\n"
        "\n"
        "def get_sep() -> str:\n"
        "    return os.sep\n"
    )
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.merged_source is not None
    assert "from __future__ import annotations" in res.merged_source
    # Ensure future import appears right after module docstring and before os/json.
    doc_pos = res.merged_source.index('"""Module doc."""')
    fut_pos = res.merged_source.index("from __future__ import annotations")
    os_pos = res.merged_source.index("import os")
    assert doc_pos < fut_pos < os_pos
    assert res.merged_source.count("import json") == 1
    assert "import math as m" in res.merged_source
    assert "from pathlib import Path" in res.merged_source
    _exec_module(res.merged_source)


def test_conflicting_import_alias_fails_closed() -> None:
    base = "import os\n"
    ours = "import os\nimport json as codec\n"
    theirs = "import os\nimport base64 as codec\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any("alias_conflict" in c for c in res.conflicts)


def test_disjoint_import_delete_vs_modify_fails_closed() -> None:
    base = "import json as codec\n"
    ours = "import os\n"
    theirs = "import base64 as codec\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any("delete_vs_modify" in c for c in res.conflicts)


def test_disjoint_dunder_all_preserves_order_and_position() -> None:
    base = (
        '__all__ = ["base_fn"]\n'
        "\n"
        "def base_fn() -> int:\n"
        "    return 0\n"
    )
    ours = (
        '__all__ = ["base_fn", "ours_fn"]\n'
        "\n"
        "def base_fn() -> int:\n"
        "    return 0\n"
        "\n"
        "def ours_fn() -> int:\n"
        "    return 1\n"
    )
    theirs = (
        '__all__ = ["base_fn", "theirs_fn"]\n'
        "\n"
        "def base_fn() -> int:\n"
        "    return 0\n"
        "\n"
        "def theirs_fn() -> int:\n"
        "    return 2\n"
    )
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.merged_source is not None
    assert res.merged_dunder_all == ("base_fn", "ours_fn", "theirs_fn")
    assert res.merged_source.index("__all__") < res.merged_source.index("def base_fn")
    ns = _exec_module(res.merged_source)
    assert ns["__all__"] == ["base_fn", "ours_fn", "theirs_fn"]
    assert ns["ours_fn"]() == 1
    assert ns["theirs_fn"]() == 2


def test_non_literal_dunder_all_conflict_fails_closed() -> None:
    base = "__all__ = list(BASE_EXPORTS)\n"
    ours = "__all__ = list(BASE_EXPORTS) + ['a']\n"
    theirs = "__all__ = list(BASE_EXPORTS) + ['b']\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert "dunder_all_non_literal_conflict" in res.conflicts


def test_combined_import_adjacent_func_and_dunder_all_merge() -> None:
    base = (
        "import os\n"
        "\n"
        "def func_a() -> str:\n"
        "    return os.name\n"
        "def func_b() -> str:\n"
        "    return os.sep\n"
        "\n"
        '__all__ = ["func_a", "func_b"]\n'
    )
    ours = (
        "import os\n"
        "import math\n"
        "\n"
        "def func_a() -> int:\n"
        "    return int(math.sqrt(16))\n"
        "def func_b() -> str:\n"
        "    return os.sep\n"
        "\n"
        '__all__ = ["func_a", "func_b", "extra_a"]\n'
    )
    theirs = (
        "import os\n"
        "import json\n"
        "\n"
        "def func_a() -> str:\n"
        "    return os.name\n"
        "def func_b() -> str:\n"
        '    return json.dumps({"ok": True})\n'
        "\n"
        '__all__ = ["func_a", "func_b", "extra_b"]\n'
    )
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is True
    assert res.merged_source is not None
    assert res.merged_source.index("def func_b") < res.merged_source.index("__all__")
    ns = _exec_module(res.merged_source)
    assert ns["func_a"]() == 4
    assert json.loads(ns["func_b"]()) == {"ok": True}
    assert ns["__all__"] == ["func_a", "func_b", "extra_a", "extra_b"]


def test_overlapping_same_function_body_fails_closed() -> None:
    base = "def calc(x: int) -> int:\n    return x\n"
    ours = "def calc(x: int) -> int:\n    return x + 1\n"
    theirs = "def calc(x: int) -> int:\n    return x + 2\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert "symbol_overlap:calc" in res.conflicts


def test_overlapping_decorator_vs_body_and_decorator_vs_decorator_fail_closed() -> None:
    base = "@dec1\ndef work() -> int:\n    return 1\n"
    ours_dec = "@dec2\ndef work() -> int:\n    return 1\n"
    theirs_body = "@dec1\ndef work() -> int:\n    return 2\n"
    res1 = semantic_ast_merge_python(base, ours_dec, theirs_body, emit_telemetry=False)
    assert res1.merged is False
    assert "symbol_overlap:work" in res1.conflicts

    theirs_dec = "@dec3\ndef work() -> int:\n    return 1\n"
    res2 = semantic_ast_merge_python(base, ours_dec, theirs_dec, emit_telemetry=False)
    assert res2.merged is False
    assert "symbol_overlap:work" in res2.conflicts


def test_both_add_same_name_different_vs_identical_bodies() -> None:
    base = "def keep() -> int:\n    return 0\n"
    ours = base + "\ndef twin() -> int:\n    return 1\n"
    theirs_diff = base + "\ndef twin() -> int:\n    return 2\n"
    res_fail = semantic_ast_merge_python(base, ours, theirs_diff, emit_telemetry=False)
    assert res_fail.merged is False
    assert "duplicate_addition:twin" in res_fail.conflicts

    theirs_same = base + "\ndef twin() -> int:\n    return 1\n"
    res_ok = semantic_ast_merge_python(base, ours, theirs_same, emit_telemetry=False)
    assert res_ok.merged is True
    assert res_ok.merged_source is not None
    assert res_ok.merged_source.count("def twin") == 1


def test_delete_vs_modify_fails_closed() -> None:
    base = "def doomed() -> int:\n    return 1\n\ndef stay() -> int:\n    return 2\n"
    ours = "def stay() -> int:\n    return 2\n"
    theirs = "def doomed() -> int:\n    return 99\n\ndef stay() -> int:\n    return 2\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert "delete_vs_modify:doomed" in res.conflicts


def test_call_graph_hazard_signature_change_and_deletion() -> None:
    base = (
        "def helper(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "def caller() -> int:\n"
        "    return helper(1)\n"
    )
    ours_sig = (
        "def helper(x: int, y: int) -> int:\n"
        "    return x + y\n"
        "\n"
        "def caller() -> int:\n"
        "    return helper(1)\n"
    )
    theirs_caller = (
        "def helper(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "def caller() -> int:\n"
        "    return helper(1) + 10\n"
    )
    res_sig = semantic_ast_merge_python(base, ours_sig, theirs_caller, emit_telemetry=False)
    assert res_sig.merged is False
    assert any("call_graph_hazard" in c and "helper" in c for c in res_sig.conflicts)

    ours_del = "def caller() -> int:\n    return 0\n"
    theirs_new = base + "\ndef new_caller() -> int:\n    return helper(1)\n"
    res_del = semantic_ast_merge_python(base, ours_del, theirs_new, emit_telemetry=False)
    assert res_del.merged is False
    assert any("call_graph_hazard" in c and "deleted" in c for c in res_del.conflicts)


def test_call_graph_hazard_kwonly_and_class_init_and_unrelated_passes() -> None:
    base = (
        "class Widget:\n"
        "    def __init__(self, x: int) -> None:\n"
        "        self.x = x\n"
        "\n"
        "def build() -> Widget:\n"
        "    return Widget(1)\n"
        "\n"
        "def unrelated() -> int:\n"
        "    return 5\n"
    )
    ours_init = (
        "class Widget:\n"
        "    def __init__(self, x: int, *, mode: str) -> None:\n"
        "        self.x = x\n"
        "        self.mode = mode\n"
        "\n"
        "def build() -> Widget:\n"
        "    return Widget(1)\n"
        "\n"
        "def unrelated() -> int:\n"
        "    return 5\n"
    )
    theirs_build = base.replace("return Widget(1)", "return Widget(2)")
    res_fail = semantic_ast_merge_python(base, ours_init, theirs_build, emit_telemetry=False)
    assert res_fail.merged is False
    assert any("call_graph_hazard" in c and "Widget" in c for c in res_fail.conflicts)

    # Non-conflicting signature change on Widget while theirs edits unrelated().
    theirs_unrelated = base.replace("return 5", "return 50")
    res_ok = semantic_ast_merge_python(base, ours_init, theirs_unrelated, emit_telemetry=False)
    assert res_ok.merged is True
    assert res_ok.merged_source is not None
    ns = _exec_module(res_ok.merged_source)
    assert ns["unrelated"]() == 50
    w = ns["Widget"](7, mode="fast")
    assert w.x == 7 and w.mode == "fast"


def test_mutual_reference_signature_drift_fails_closed() -> None:
    base = (
        "def ping(n: int) -> int:\n"
        "    return pong(n - 1) if n > 0 else 0\n"
        "\n"
        "def pong(n: int) -> int:\n"
        "    return ping(n - 1) if n > 0 else 0\n"
    )
    ours = base.replace("def ping(n: int)", "def ping(n: int, step: int)")
    theirs = base.replace("def pong(n: int)", "def pong(n: int, scale: int)")
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert any("call_graph_hazard" in c for c in res.conflicts)


def test_conflicting_module_level_constants_and_syntax_error_fail_closed() -> None:
    base = "LIMIT = 10\n"
    ours = "LIMIT = 20\n"
    theirs = "LIMIT = 30\n"
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert "module_level_var_conflict:LIMIT" in res.conflicts

    res_syn = semantic_ast_merge_python("def ok(): pass\n", "def bad(:\n", "def ok(): pass\n", emit_telemetry=False)
    assert res_syn.merged is False
    assert any("syntax_error:ours" in c for c in res_syn.conflicts)


def test_post_merge_ast_parse_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    base = "def a() -> int:\n    return 1\n\ndef b() -> int:\n    return 2\n"
    ours = base.replace("return 1", "return 10")
    theirs = base.replace("return 2", "return 20")

    real_parse = ast.parse
    calls = {"count": 0}

    def guarded_parse(source: str, filename: str = "<unknown>", *args: Any, **kwargs: Any) -> Any:
        calls["count"] += 1
        # Fail only the 4th call (post-merge validation after base/ours/theirs).
        if calls["count"] == 4:
            raise SyntaxError("injected post-merge syntax failure")
        return real_parse(source, filename=filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", guarded_parse)
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any("post_merge_syntax_error" in c for c in res.conflicts)


def test_telemetry_emits_and_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    base = "def a() -> int:\n    return 1\n\ndef b() -> int:\n    return 2\n"
    ours = base.replace("return 1", "return 11")
    theirs = base.replace("return 2", "return 22")

    res = semantic_ast_merge_python(base, ours, theirs, file_path="mod.py", ops_dir=ops_dir, emit_telemetry=True)
    assert res.merged is True
    assert res.telemetry_emitted is True

    # Confirm real JSONL event persisted in ops_dir.
    jsonl_files = list(ops_dir.rglob("*.jsonl"))
    assert jsonl_files, f"Expected JSONL ledger output under {ops_dir}"
    combined = "\n".join(p.read_text(encoding="utf-8") for p in jsonl_files)
    assert "semantic_ast_automerger" in combined
    assert "DecisionContractV1" in combined
    assert "DecisionEffectV1" in combined

    # Fail-open when record_organ_activation raises RuntimeError.
    import fractalpus.octopus_ledger.emitter as emitter_mod

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(emitter_mod, "record_organ_activation", boom)
    res_fail_open = semantic_ast_merge_python(
        base, ours, theirs, file_path="mod.py", ops_dir=ops_dir, emit_telemetry=True
    )
    assert res_fail_open.merged is True
    assert res_fail_open.telemetry_emitted is False


def test_dunder_all_delete_vs_modify_and_clean_delete() -> None:
    base = '__all__ = ["a"]\n\ndef a() -> int:\n    return 1\n'
    ours_del = "def a() -> int:\n    return 1\n"
    theirs_mod = '__all__ = ["a", "b"]\n\ndef a() -> int:\n    return 1\n'

    res_conflict = semantic_ast_merge_python(base, ours_del, theirs_mod, emit_telemetry=False)
    assert res_conflict.merged is False
    assert res_conflict.merged_source is None
    assert "dunder_all_delete_vs_modify" in res_conflict.conflicts

    # Clean delete on ours while theirs edits an unrelated function omits __all__.
    theirs_unrelated = '__all__ = ["a"]\n\ndef a() -> int:\n    return 42\n'
    res_clean = semantic_ast_merge_python(base, ours_del, theirs_unrelated, emit_telemetry=False)
    assert res_clean.merged is True
    assert res_clean.merged_source is not None
    assert "__all__" not in res_clean.merged_source
    ns = _exec_module(res_clean.merged_source)
    assert ns["a"]() == 42


def test_duplicate_module_level_vars_fail_closed_and_preserve_untouched() -> None:
    base = "X = 1\nX = 2\n"
    ours = "X = 1\nX = 3\n"
    theirs = "X = 1\nX = 4\n"
    res_conflict = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res_conflict.merged is False
    assert res_conflict.merged_source is None
    assert "module_level_vars:ambiguous_duplicate_conflict" in res_conflict.conflicts

    # Untouched duplicate assignments stay intact when only unrelated functions change.
    base_fn = (
        "X = 1\n"
        "X = 2\n"
        "\n"
        "def f() -> int:\n"
        "    return X\n"
        "\n"
        "def g() -> int:\n"
        "    return 10\n"
    )
    ours_fn = base_fn.replace("return 10", "return 20")
    theirs_fn = base_fn.replace("def f() -> int:\n    return X", "def f() -> int:\n    return X + 1")
    res_ok = semantic_ast_merge_python(base_fn, ours_fn, theirs_fn, emit_telemetry=False)
    assert res_ok.merged is True
    assert res_ok.merged_source is not None
    assert res_ok.merged_source.count("X = 1") == 1
    assert res_ok.merged_source.count("X = 2") == 1
    ns = _exec_module(res_ok.merged_source)
    assert ns["X"] == 2
    assert ns["f"]() == 3
    assert ns["g"]() == 20


def test_class_adding_init_with_posonly_self_hazards_callers() -> None:
    base = (
        "class F:\n"
        "    pass\n"
        "\n"
        "def use() -> F:\n"
        "    return F()\n"
    )
    ours = (
        "class F:\n"
        "    def __init__(self, /, x: int) -> None:\n"
        "        self.x = x\n"
        "\n"
        "def use() -> F:\n"
        "    return F()\n"
    )
    theirs = base.replace("return F()", "res = F()\n    return res")
    res = semantic_ast_merge_python(base, ours, theirs, emit_telemetry=False)
    assert res.merged is False
    assert res.merged_source is None
    assert any("call_graph_hazard" in c and "F" in c for c in res.conflicts)

