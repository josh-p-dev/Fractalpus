"""Behavioral parity and zero-circular-import tests for EW-3 #8858 strangler-fig extraction."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

from fractalpus import capability_discovery as cd
from fractalpus import local_self_upgrade as lsu
from fractalpus.strangler_cells import upgrade_and_capability_helpers as helpers


def test_strangler_cells_package_marker_exists() -> None:
    init_path = Path(helpers.__file__).resolve().parent / "__init__.py"
    assert init_path.is_file()


def test_zero_circular_imports_fresh_interpreter() -> None:
    import_sequences = [
        "import fractalpus.strangler_cells",
        "import fractalpus.strangler_cells.upgrade_and_capability_helpers; import fractalpus.local_self_upgrade; import fractalpus.capability_discovery",
        "import fractalpus.local_self_upgrade; import fractalpus.capability_discovery; import fractalpus.strangler_cells",
        "import fractalpus.capability_discovery; import fractalpus.local_self_upgrade; import fractalpus.strangler_cells",
    ]
    for stmt in import_sequences:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", stmt],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed import sequence {stmt!r}: {proc.stderr}"


def test_local_self_upgrade_helper_parity() -> None:
    # is_malformed_entry_name
    for name in ("", ".", "..", "foo ", "bar.", "a:b", "c<d", "e\x00f", "valid_name.py"):
        assert lsu._is_malformed_entry_name(name) == helpers.is_malformed_entry_name(name)

    # parse_semver_tuple & is_proven_older_version
    assert lsu._parse_semver_tuple("v1.2.3") == (1, 2, 3, 1)
    assert lsu._parse_semver_tuple("1.2.3-rc.1") == (1, 2, 3, 0)
    assert lsu._parse_semver_tuple("not-a-version") is None
    assert lsu._is_proven_older_version("1.2.3", "1.2.4") is True
    assert lsu._is_proven_older_version("1.2.3-rc.1", "1.2.3") is True
    assert lsu._is_proven_older_version("1.2.3", "1.2.3") is False
    assert lsu._is_proven_older_version("1.2.3-rc.1", "1.2.3-rc.2") is False

    # cmdline helpers
    assert lsu._is_exact_mcp_serve_cmdline("fractalpus mcp serve") is True
    assert lsu._is_exact_mcp_serve_cmdline("python -B -m fractalpus mcp serve") is True
    assert lsu._is_exact_mcp_serve_cmdline("python -m other mcp serve") is False
    assert lsu._extract_version_from_proc({"version": "1.0.0", "cmdline": "fractalpus --version=1.0.0"}) == "1.0.0"
    assert lsu._extract_version_from_proc({"version": "1.0.0", "cmdline": "fractalpus --version 2.0.0"}) == ""

    # stripped path failure formatting
    info = {
        "stripped_path_canary_ok": False,
        "stripped_path_failure_kind": "transient_cpu_load_timeout",
        "canary_5of5_ok": True,
        "native_deny_parity_ok": True,
        "stripped_path_canary": {
            "error": "timeout",
            "results": [{"entry": "hook_a", "ok": False, "exit_code": 1}],
        },
    }
    assert lsu._format_stripped_path_canary_failures(info) == ["timeout", "hook_a: exit_code=1"]
    assert "transient_cpu_load_timeout" in lsu._format_stripped_path_failure_note(info)

    # ISO timestamp parsing
    assert lsu._parse_iso_timestamp_seconds("2027-01-01T00:00:00Z") == helpers.parse_iso_timestamp_seconds(
        "2027-01-01T00:00:00+00:00"
    )
    assert lsu._parse_iso_timestamp_seconds("bad-ts") is None


def test_extract_wheel_verification_digests_parity(tmp_path: Path) -> None:
    whl = tmp_path / "sample.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("fractalpus/__init__.py", "x = 1\n")
        zf.writestr("fractalpus/cli.py", "def main(): pass\n")
    direct = helpers.extract_wheel_verification_digests(
        whl, canonical_members=lsu._WHEEL_CANONICAL_VERIFY_MEMBERS
    )
    delegated = lsu._extract_wheel_verification_digests(whl)
    assert delegated == direct
    assert "__init__.py" in delegated


def test_capability_discovery_helper_parity() -> None:
    # extract_str_list
    assert cd._extract_str_list([" Foo ", "bar", "FOO", 123, ""]) == ["foo", "bar"]

    # apply_banned_policy_layer
    g_allow: set[str] = set()
    p_allow: dict[str, set[str]] = {}
    subs = cd._apply_banned_policy_layer(
        ["bad-model"],
        g_allow,
        p_allow,
        {
            "mode": "merge",
            "universal_substrings": ["worse-model"],
            "allow_overrides": {"codex": ["allowed-model"]},
        },
    )
    assert subs is not None
    assert "bad-model" in subs and "worse-model" in subs
    assert "allowed-model" in p_allow["codex"]

    # sanitize_provider_entry
    prov = {"enabled": False, "default_model": "bad-model-v1"}
    cd._sanitize_provider_entry("other", prov, ("bad-model",), frozenset(), {})
    assert prov["default_model"] is None
    assert prov["default_model_scrubbed"] is True

    # tokenize_context & extract_context_tokens
    tokens, blob = cd._extract_context_tokens({"task": "fix upgrade_helper bug", "tags": ["ci"]})
    assert "upgrade" in tokens and "helper" in tokens and "ci" in tokens
    assert "upgrade_helper" in blob

    # normalize_provenance_and_metadata
    prov_str, meta = cd._normalize_provenance_and_metadata(
        {"source": "synthetic_test", "note": "x"},
        metadata={"dry_run": True},
    )
    assert prov_str == "synthetic_test"
    assert meta["note"] == "x" and meta["dry_run"] is True

    # score_capability
    scored = cd._score_capability(
        "ci-unblock",
        "smartscript",
        "enabled",
        "unblock failing ci checks",
        {"ci", "unblock"},
        "ci-unblock failing ci",
    )
    assert scored["relevance_score"] > 5.0
    assert "exact_id_match" in scored["match_reasons"]

    # parse_yaml_frontmatter
    fm = cd._parse_yaml_frontmatter("---\nname: demo\ndescription: >\n  hello\n  world\n---\nbody")
    assert fm == {"name": "demo", "description": "hello world"}
