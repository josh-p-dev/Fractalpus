"""Unit tests for scripts/_sibling_loader.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_SPEC = importlib.util.spec_from_file_location("_sibling_loader_under_test", _HELPER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MODULE
_SPEC.loader.exec_module(_MODULE)
load_sibling_module = _MODULE.load_sibling_module
try_load_sibling_module = _MODULE.try_load_sibling_module


def _cleanup_module(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delitem(sys.modules, name, raising=False)


def test_load_valid_sibling_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod_name = "_test_sibling_valid_mod"
    _cleanup_module(monkeypatch, mod_name)
    (tmp_path / f"{mod_name}.py").write_text("ANSWER = 42\n", encoding="utf-8")

    try:
        mod = load_sibling_module(mod_name, base_dir=tmp_path)
        assert mod.ANSWER == 42
        assert sys.modules[mod_name] is mod
    finally:
        sys.modules.pop(mod_name, None)


def test_load_returns_cached_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod_name = "_test_sibling_cached_mod"
    _cleanup_module(monkeypatch, mod_name)
    (tmp_path / f"{mod_name}.py").write_text("TOKEN = object()\n", encoding="utf-8")

    try:
        first = load_sibling_module(mod_name, base_dir=tmp_path)
        second = load_sibling_module(mod_name, base_dir=tmp_path)
        assert second is first
    finally:
        sys.modules.pop(mod_name, None)


def test_exec_failure_rolls_back_sys_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "_test_sibling_failing_mod"
    _cleanup_module(monkeypatch, mod_name)
    (tmp_path / f"{mod_name}.py").write_text(
        "raise RuntimeError('boom during exec')\n",
        encoding="utf-8",
    )

    try:
        with pytest.raises(RuntimeError, match="boom during exec"):
            load_sibling_module(mod_name, base_dir=tmp_path)
        assert mod_name not in sys.modules
    finally:
        sys.modules.pop(mod_name, None)


def test_missing_file_raises_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "_test_sibling_missing_mod"
    _cleanup_module(monkeypatch, mod_name)

    try:
        with pytest.raises(ImportError, match=mod_name):
            load_sibling_module(mod_name, base_dir=tmp_path)
        assert mod_name not in sys.modules
    finally:
        sys.modules.pop(mod_name, None)


def test_invalid_spec_raises_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "_test_sibling_invalid_spec_mod"
    _cleanup_module(monkeypatch, mod_name)
    monkeypatch.setattr(importlib.util, "spec_from_file_location", lambda *a, **kw: None)

    try:
        with pytest.raises(ImportError, match=mod_name):
            load_sibling_module(mod_name, base_dir=tmp_path)
        assert mod_name not in sys.modules
    finally:
        sys.modules.pop(mod_name, None)


def test_custom_cache_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod_name = "_test_sibling_real_name"
    cache_key = "_test_sibling_custom_cache_key"
    _cleanup_module(monkeypatch, mod_name)
    _cleanup_module(monkeypatch, cache_key)
    (tmp_path / f"{mod_name}.py").write_text("VALUE = 'cached'\n", encoding="utf-8")

    try:
        mod = load_sibling_module(mod_name, base_dir=tmp_path, cache_name=cache_key)
        assert mod.VALUE == "cached"
        assert sys.modules[cache_key] is mod
        assert mod_name not in sys.modules
    finally:
        sys.modules.pop(cache_key, None)
        sys.modules.pop(mod_name, None)


def test_try_load_sibling_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ok_name = "_test_sibling_try_ok"
    fail_name = "_test_sibling_try_fail"
    missing_name = "_test_sibling_try_missing"
    for name in (ok_name, fail_name, missing_name):
        _cleanup_module(monkeypatch, name)

    (tmp_path / f"{ok_name}.py").write_text("OK = True\n", encoding="utf-8")
    (tmp_path / f"{fail_name}.py").write_text("raise RuntimeError('nope')\n", encoding="utf-8")

    try:
        loaded = try_load_sibling_module(ok_name, base_dir=tmp_path)
        assert loaded is not None
        assert loaded.OK is True
        assert try_load_sibling_module(missing_name, base_dir=tmp_path) is None
        assert try_load_sibling_module(fail_name, base_dir=tmp_path) is None
        assert missing_name not in sys.modules
        assert fail_name not in sys.modules
    finally:
        for name in (ok_name, fail_name, missing_name):
            sys.modules.pop(name, None)
