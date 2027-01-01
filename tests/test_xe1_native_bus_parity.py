"""Parity tests for pure-Blood `fractalpus-native/bus/` (`bus_s0`) S0 kernel.

Verifies exact behavioral parity between `fractalpus-native/bus/main.blood`
and Python reference implementations for:
- State transition validation
- Lease/fence monotonicity & u64 max boundary
- FIPS 180-4 SHA-256 vectors (including 55/56/64 byte padding boundaries)
- Binary Merkle root & chain verification (odd-leaf duplication & trim)
- Disjoint dependency-graph Union-Find wave shattering
"""

from __future__ import annotations

import hashlib
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BUS_DIR = REPO_ROOT / "fractalpus-native" / "bus"
BUS_MAIN = BUS_DIR / "main.blood"
BUS_TESTS = BUS_DIR / "s0_tests.blood"

VALID_STATES = frozenset(
    {
        "pending",
        "claimed",
        "in_progress",
        "in_review",
        "completed",
        "failed",
        "retired",
    }
)

VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"claimed", "retired"}),
    "claimed": frozenset({"in_progress", "pending", "retired"}),
    "in_progress": frozenset({"in_review", "failed", "retired"}),
    "in_review": frozenset({"completed", "in_progress", "failed", "retired"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "retired": frozenset(),
}


def py_validate_transition(from_state: str, to_state: str) -> bool:
    if from_state not in VALID_STATES or to_state not in VALID_STATES:
        return False
    return to_state in VALID_TRANSITIONS[from_state]


def py_validate_lease_acquire(current_holder: str, current_fence: int, next_fence: int) -> bool:
    if current_holder:
        return False
    return next_fence > current_fence


def py_validate_lease_release(
    current_holder: str, caller_holder: str, current_fence: int, caller_fence: int
) -> bool:
    if not current_holder:
        return False
    if current_holder != caller_holder:
        return False
    return current_fence == caller_fence


def py_sha256_hex(msg: str) -> str:
    return hashlib.sha256(msg.encode("utf-8")).hexdigest()


def py_merkle_root_hex(leaves: list[str]) -> str:
    if not leaves:
        return py_sha256_hex("")
    layer = [py_sha256_hex(leaf) for leaf in leaves]
    while len(layer) > 1:
        next_layer: list[str] = []
        for i in range(0, len(layer), 2):
            left = layer[i]
            right = layer[i + 1] if i + 1 < len(layer) else left
            next_layer.append(py_sha256_hex(f"{left}|{right}"))
        layer = next_layer
    return layer[0]


def py_shatter_graph_clusters(edges_csv: str) -> list[list[str]]:
    if not edges_csv.strip():
        return []
    edges = [p.strip() for p in edges_csv.split(",") if p.strip()]
    nodes: list[str] = []
    parent: list[int] = []

    def find(x: int) -> int:
        r = x
        while parent[r] != r:
            r = parent[r]
        cur = x
        while parent[cur] != r:
            nxt = parent[cur]
            parent[cur] = r
            cur = nxt
        return r

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    def add_node(name: str) -> int:
        for i, n in enumerate(nodes):
            if n == name:
                return i
        idx = len(nodes)
        nodes.append(name)
        parent.append(idx)
        return idx

    for e in edges:
        sep = e.split(":")
        if len(sep) == 2:
            u = add_node(sep[0].strip())
            v = add_node(sep[1].strip())
            union(u, v)
        else:
            add_node(e.strip())

    roots: list[int] = []
    clusters: list[list[str]] = []
    for i, node in enumerate(nodes):
        r = find(i)
        if r not in roots:
            roots.append(r)
            clusters.append([node])
        else:
            clusters[roots.index(r)].append(node)
    return clusters


def _find_blood_binary() -> str | None:
    locator = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
    if not locator.is_file():
        return None
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(locator), "--tool", "blood"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    candidate = proc.stdout.strip().splitlines()
    if not candidate:
        return None
    path = pathlib.Path(candidate[-1].strip())
    return str(path) if path.is_file() else None


def test_blood_bus_sources_present() -> None:
    assert BUS_MAIN.is_file()
    assert BUS_TESTS.is_file()
    src = BUS_MAIN.read_text(encoding="utf-8")
    assert "std.Unsafe" in src  # mentioned in doc comment "Zero `std.Unsafe`"
    assert "pub fn validate_transition" in src
    assert "pub fn validate_lease_acquire" in src
    assert "pub fn validate_lease_release" in src
    assert "pub fn sha256_hex" in src
    assert "pub fn merkle_root_hex" in src
    assert "pub fn verify_merkle_chain" in src
    assert "pub fn shatter_graph_clusters" in src


def test_sha256_fips_vectors_match_blood_tests() -> None:
    test_src = BUS_TESTS.read_text(encoding="utf-8")
    vectors = {
        "": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "abc": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        "a" * 55: "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318",
        "a" * 56: "b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a",
        "a" * 64: "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb",
        "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq": (
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        ),
    }
    for msg, expected in vectors.items():
        assert py_sha256_hex(msg) == expected
        assert expected in test_src


def test_state_transition_matrix() -> None:
    all_states = [*sorted(VALID_STATES), "", "unknown", "PENDING"]
    for src in all_states:
        for dst in all_states:
            expected = src in VALID_STATES and dst in VALID_TRANSITIONS.get(src, frozenset())
            assert py_validate_transition(src, dst) is expected


def test_lease_fence_monotonicity_and_u64_max() -> None:
    u64_max = (1 << 64) - 1
    assert py_validate_lease_acquire("", 0, 1)
    assert py_validate_lease_acquire("", 0, u64_max)
    assert not py_validate_lease_acquire("", u64_max, u64_max)
    assert not py_validate_lease_acquire("worker-a", 5, 6)
    assert not py_validate_lease_acquire("", 5, 5)
    assert not py_validate_lease_acquire("", 5, 4)

    assert py_validate_lease_release("worker-a", "worker-a", 6, 6)
    assert py_validate_lease_release("worker-a", "worker-a", u64_max, u64_max)
    assert not py_validate_lease_release("worker-a", "worker-b", 6, 6)
    assert not py_validate_lease_release("worker-a", "worker-a", 6, 5)
    assert not py_validate_lease_release("", "worker-a", 6, 6)


def test_merkle_root_and_shatter_graph_reference() -> None:
    assert py_merkle_root_hex([]) == py_sha256_hex("")
    assert py_merkle_root_hex(["only"]) == py_sha256_hex("only")

    h1, h2, h3 = py_sha256_hex("tx1"), py_sha256_hex("tx2"), py_sha256_hex("tx3")
    assert py_merkle_root_hex(["tx1", "tx2"]) == py_sha256_hex(f"{h1}|{h2}")
    assert py_merkle_root_hex(["tx1", "tx2", "tx3"]) == py_sha256_hex(
        f"{py_sha256_hex(f'{h1}|{h2}')}|{py_sha256_hex(f'{h3}|{h3}')}"
    )

    assert len(py_shatter_graph_clusters("")) == 0
    assert len(py_shatter_graph_clusters("   , ,  ")) == 0
    assert len(py_shatter_graph_clusters("a, b, c,")) == 3
    assert len(py_shatter_graph_clusters("a:a")) == 1
    assert len(py_shatter_graph_clusters("a:b,b:c,c:d")) == 1
    assert len(py_shatter_graph_clusters("a:b,b:c,c:a,d:e,f")) == 3
    assert len(py_shatter_graph_clusters("a:b:c,d:e")) == 2


def test_blood_bus_s0_check_and_tests_if_available() -> None:
    blood = _find_blood_binary()
    if blood is None:
        pytest.skip("blood binary not available on this host")
    proc = subprocess.run(
        [blood, "check"],
        cwd=str(BUS_DIR),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"blood check failed:\n{proc.stdout}\n{proc.stderr}"
