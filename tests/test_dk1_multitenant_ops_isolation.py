"""Behavioral and adversarial falsification tests for multi-tenant SHA-384 .ops/ isolation."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from fractalpus.bus.state_store import default_state_db_path
from fractalpus.bus.tenant_isolation import (
    TenantBoundaryViolation,
    assert_within_tenant_root,
    derive_tenant_id,
    resolve_isolated_ops_dir,
)

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def test_state_store_uses_isolated_tenant_ops_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo-state"
    repo.mkdir()
    tid = derive_tenant_id(repo)
    db_path = default_state_db_path(tmp_path / "tenants", tenant_id=tid)
    assert db_path.name == "swarm_state.db"
    assert db_path.parent.name == ".ops"
    assert tid in db_path.parts


def test_two_distinct_repos_get_distinct_deterministic_sha384_ids_and_ops_roots(
    tmp_path: Path,
) -> None:
    repo_a = tmp_path / "repo-alpha"
    repo_b = tmp_path / "repo-beta"
    shared_base = tmp_path / "tenants"
    repo_a.mkdir()
    repo_b.mkdir()
    shared_base.mkdir()

    tid_a1 = derive_tenant_id(repo_a)
    tid_a2 = derive_tenant_id(str(repo_a))
    tid_b = derive_tenant_id(repo_b)

    assert _SHA384_HEX_RE.fullmatch(tid_a1)
    assert _SHA384_HEX_RE.fullmatch(tid_b)
    assert tid_a1 == tid_a2
    assert tid_a1 != tid_b

    ops_a = resolve_isolated_ops_dir(shared_base, tid_a1)
    ops_b = resolve_isolated_ops_dir(shared_base, tid_b)

    assert ops_a != ops_b
    assert ops_a.is_relative_to(shared_base.resolve())
    assert ops_b.is_relative_to(shared_base.resolve())
    assert ops_a.name == ".ops"
    assert ops_b.name == ".ops"


@pytest.mark.parametrize("bad_root", ["", "   ", "\t\n", "repo\x00evil"])
def test_derive_tenant_id_rejects_empty_whitespace_and_null_bytes(bad_root: str) -> None:
    with pytest.raises(TenantBoundaryViolation):
        derive_tenant_id(bad_root)


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        "../escape",
        "a" * 64,  # SHA-256 length, not SHA-384
        "a" * 95,
        "a" * 97,
        "A" * 96,  # uppercase rejected
        "g" * 96,  # non-hex rejected
        ("a" * 40) + "/" + ("b" * 55),
        ("a" * 40) + "\x00" + ("b" * 55),
    ],
)
def test_resolve_isolated_ops_dir_rejects_invalid_tenant_ids(
    tmp_path: Path, bad_id: str
) -> None:
    with pytest.raises(TenantBoundaryViolation):
        resolve_isolated_ops_dir(tmp_path, bad_id)


def test_assert_within_tenant_root_allows_nested_child(tmp_path: Path) -> None:
    tenant_root = tmp_path / "tenant-root"
    tenant_root.mkdir()
    nested = tenant_root / ".ops" / "locks" / "bus.lock"
    resolved = assert_within_tenant_root(nested, tenant_root)
    assert resolved.is_relative_to(tenant_root.resolve())

    rel_resolved = assert_within_tenant_root(".ops/state.json", tenant_root)
    assert rel_resolved.is_relative_to(tenant_root.resolve())


def test_assert_within_tenant_root_rejects_traversal_and_null_and_outside_abs(
    tmp_path: Path,
) -> None:
    tenant_root = tmp_path / "tenant-root"
    outside = tmp_path / "outside-secret"
    tenant_root.mkdir()
    outside.mkdir()

    with pytest.raises(TenantBoundaryViolation):
        assert_within_tenant_root("../escape", tenant_root)

    with pytest.raises(TenantBoundaryViolation):
        assert_within_tenant_root(tenant_root / ".." / "outside-secret", tenant_root)

    with pytest.raises(TenantBoundaryViolation):
        assert_within_tenant_root(".ops/bad\x00name", tenant_root)

    with pytest.raises(TenantBoundaryViolation):
        assert_within_tenant_root(outside / "token.txt", tenant_root)


def test_assert_within_tenant_root_rejects_external_symlink(tmp_path: Path) -> None:
    tenant_root = tmp_path / "tenant-root"
    outside_dir = tmp_path / "outside-dir"
    tenant_root.mkdir()
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("sensitive", encoding="utf-8")

    link_path = tenant_root / "escape_link"
    try:
        os.symlink(secret_file, link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation unavailable in this environment: {exc}")

    with pytest.raises(TenantBoundaryViolation):
        assert_within_tenant_root(link_path, tenant_root)
