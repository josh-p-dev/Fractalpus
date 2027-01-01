"""Pure-stdlib NIST FIPS 205 (SLH-DSA) stateless hash-based signature core.

Supports:
- ``SLH-DSA-SHAKE-256f`` (FIPS 205 Table 2, Section 11.1)
- ``SLH-DSA-SHA2-256f`` (FIPS 205 Table 2, Section 11.2)

Uses only Python 3.11+ standard library modules (``hashlib``, ``hmac``,
``secrets``, ``struct``, ``dataclasses``).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Final

# FIPS 205 ADRS type constants (Section 4.2, Table 1)
_WOTS_HASH: Final[int] = 0
_WOTS_PK: Final[int] = 1
_TREE: Final[int] = 2
_FORS_TREE: Final[int] = 3
_FORS_ROOTS: Final[int] = 4
_WOTS_PRF: Final[int] = 5
_FORS_PRF: Final[int] = 6


@dataclass(frozen=True, slots=True)
class SlhDsaParams:
    """NIST FIPS 205 parameter set specification."""

    name: str
    family: str  # "shake" or "sha2"
    n: int
    h: int
    d: int
    h_prime: int
    a: int
    k: int
    lg_w: int
    m: int

    @property
    def w(self) -> int:
        return 1 << self.lg_w

    @property
    def len1(self) -> int:
        return (8 * self.n + self.lg_w - 1) // self.lg_w

    @property
    def len2(self) -> int:
        return (self.len1 * (self.w - 1)).bit_length() // self.lg_w + 1

    @property
    def len_total(self) -> int:
        return self.len1 + self.len2

    @property
    def pk_bytes(self) -> int:
        return 2 * self.n

    @property
    def sk_bytes(self) -> int:
        return 4 * self.n

    @property
    def sig_bytes(self) -> int:
        return self.n * (1 + self.k * (1 + self.a) + self.h + self.d * self.len_total)


SLH_DSA_SHAKE_256F: Final[SlhDsaParams] = SlhDsaParams(
    name="SLH-DSA-SHAKE-256f",
    family="shake",
    n=32,
    h=68,
    d=17,
    h_prime=4,
    a=9,
    k=35,
    lg_w=4,
    m=49,
)

SLH_DSA_SHA2_256F: Final[SlhDsaParams] = SlhDsaParams(
    name="SLH-DSA-SHA2-256f",
    family="sha2",
    n=32,
    h=68,
    d=17,
    h_prime=4,
    a=9,
    k=35,
    lg_w=4,
    m=49,
)

PARAM_SETS: Final[dict[str, SlhDsaParams]] = {
    "slh-dsa-shake-256f": SLH_DSA_SHAKE_256F,
    "SLH-DSA-SHAKE-256f": SLH_DSA_SHAKE_256F,
    "slh-dsa-sha2-256f": SLH_DSA_SHA2_256F,
    "SLH-DSA-SHA2-256f": SLH_DSA_SHA2_256F,
}


def resolve_params(alg: str) -> SlhDsaParams:
    """Resolve a FIPS 205 parameter set by name (case-insensitive canonical match)."""
    params = PARAM_SETS.get(alg) or PARAM_SETS.get(alg.lower())
    if params is None:
        msg = f"Unsupported SLH-DSA algorithm: {alg!r}"
        raise ValueError(msg)
    return params


def _to_byte(x: int, n: int) -> bytes:
    """FIPS 205 Algorithm 3: toByte(x, n)."""
    return x.to_bytes(n, "big")


def _to_int(b: bytes) -> int:
    """FIPS 205 Algorithm 2: toInt(X, n)."""
    return int.from_bytes(b, "big")


def _base_2b(x: bytes, b: int, out_len: int) -> list[int]:
    """FIPS 205 Algorithm 4: base_2b(X, b, out_len)."""
    in_idx = 0
    bits = 0
    total = 0
    mask = (1 << b) - 1
    out = [0] * out_len
    for i in range(out_len):
        while bits < b:
            total = (total << 8) + x[in_idx]
            in_idx += 1
            bits += 8
        bits -= b
        out[i] = (total >> bits) & mask
    return out


class _Adrs:
    """FIPS 205 32-byte address structure (Section 4.2)."""

    __slots__ = ("_buf",)

    def __init__(self, buf: bytearray | None = None) -> None:
        self._buf = bytearray(32) if buf is None else buf

    def copy(self) -> _Adrs:
        return _Adrs(self._buf.copy())

    def set_layer_address(self, layer: int) -> None:
        self._buf[0:4] = layer.to_bytes(4, "big")

    def set_tree_address(self, tree: int) -> None:
        self._buf[4:16] = tree.to_bytes(12, "big")

    def set_type_and_clear(self, adrs_type: int) -> None:
        self._buf[16:20] = adrs_type.to_bytes(4, "big")
        self._buf[20:32] = b"\x00" * 12

    def set_key_pair_address(self, kp: int) -> None:
        self._buf[20:24] = kp.to_bytes(4, "big")

    def get_key_pair_address(self) -> int:
        return int.from_bytes(self._buf[20:24], "big")

    def set_chain_address(self, chain: int) -> None:
        self._buf[24:28] = chain.to_bytes(4, "big")

    def set_tree_height(self, height: int) -> None:
        self._buf[24:28] = height.to_bytes(4, "big")

    def set_hash_address(self, h_addr: int) -> None:
        self._buf[28:32] = h_addr.to_bytes(4, "big")

    def set_tree_index(self, idx: int) -> None:
        self._buf[28:32] = idx.to_bytes(4, "big")

    def get_tree_index(self) -> int:
        return int.from_bytes(self._buf[28:32], "big")

    def raw(self) -> bytes:
        return bytes(self._buf)

    def compressed(self) -> bytes:
        """FIPS 205 Section 11.2 22-byte compressed ADRS^c for SHA-2."""
        b = self._buf
        # layer[3] || tree[8:16] || type[19] || kp..end[20:32]
        return bytes(b[3:4] + b[8:16] + b[19:20] + b[20:32])


def _mgf1_sha512(seed: bytes, length: int) -> bytes:
    """MGF1 using SHA-512 (RFC 8017 / FIPS 205 Section 11.2)."""
    sha512 = hashlib.sha512
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(sha512(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


class _SlhHashContext:
    """Tweakable hash functions for SHAKE-256f and SHA2-256f (FIPS 205 Section 11)."""

    __slots__ = (
        "_is_shake",
        "_n",
        "_sha256_pk_base",
        "_sha512_pk_base",
        "params",
        "pk_seed",
    )

    def __init__(self, params: SlhDsaParams, pk_seed: bytes) -> None:
        self.params = params
        self.pk_seed = pk_seed
        self._n = params.n
        self._is_shake = params.family == "shake"
        if self._is_shake:
            self._sha256_pk_base = None
            self._sha512_pk_base = None
        else:
            # FIPS 205 Section 11.2 for Category 3/5 (n=24 or n=32):
            # SHA-256 block size is 64, SHA-512 block size is 128.
            s256 = hashlib.sha256()
            s256.update(pk_seed + b"\x00" * (64 - params.n))
            self._sha256_pk_base = s256
            s512 = hashlib.sha512()
            s512.update(pk_seed + b"\x00" * (128 - params.n))
            self._sha512_pk_base = s512

    def h_msg(self, r: bytes, pk_root: bytes, message: bytes) -> bytes:
        m = self.params.m
        if self._is_shake:
            return hashlib.shake_256(r + self.pk_seed + pk_root + message).digest(m)
        digest = hashlib.sha512(r + self.pk_seed + pk_root + message).digest()
        return _mgf1_sha512(r + self.pk_seed + digest, m)

    def prf(self, sk_seed: bytes, adrs: _Adrs) -> bytes:
        if self._is_shake:
            return hashlib.shake_256(self.pk_seed + adrs.raw() + sk_seed).digest(self._n)
        h = self._sha256_pk_base.copy()  # type: ignore[union-attr]
        h.update(adrs.compressed())
        h.update(sk_seed)
        return h.digest()[: self._n]

    def prf_msg(self, sk_prf: bytes, opt_rand: bytes, message: bytes) -> bytes:
        if self._is_shake:
            return hashlib.shake_256(sk_prf + opt_rand + message).digest(self._n)
        return hmac.new(sk_prf, opt_rand + message, hashlib.sha512).digest()[: self._n]

    def f(self, adrs: _Adrs, m1: bytes) -> bytes:
        if self._is_shake:
            return hashlib.shake_256(self.pk_seed + adrs.raw() + m1).digest(self._n)
        h = self._sha256_pk_base.copy()  # type: ignore[union-attr]
        h.update(adrs.compressed())
        h.update(m1)
        return h.digest()[: self._n]

    def h(self, adrs: _Adrs, m2: bytes) -> bytes:
        if self._is_shake:
            return hashlib.shake_256(self.pk_seed + adrs.raw() + m2).digest(self._n)
        h = self._sha512_pk_base.copy()  # type: ignore[union-attr]
        h.update(adrs.compressed())
        h.update(m2)
        return h.digest()[: self._n]

    def t_l(self, adrs: _Adrs, ml: bytes) -> bytes:
        if self._is_shake:
            return hashlib.shake_256(self.pk_seed + adrs.raw() + ml).digest(self._n)
        h = self._sha512_pk_base.copy()  # type: ignore[union-attr]
        h.update(adrs.compressed())
        h.update(ml)
        return h.digest()[: self._n]


def _wots_chain(
    ctx: _SlhHashContext,
    x: bytes,
    start: int,
    steps: int,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 5: chain(X, i, s, PK.seed, ADRS)."""
    tmp = x
    for j in range(start, start + steps):
        adrs.set_hash_address(j)
        tmp = ctx.f(adrs, tmp)
    return tmp


def _wots_pk_gen(
    ctx: _SlhHashContext,
    sk_seed: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 6: wots_pkGen(SK.seed, PK.seed, ADRS)."""
    p = ctx.params
    w_minus_1 = p.w - 1
    sk_adrs = adrs.copy()
    sk_adrs.set_type_and_clear(_WOTS_PRF)
    sk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    tmp = bytearray()
    for i in range(p.len_total):
        sk_adrs.set_chain_address(i)
        sk = ctx.prf(sk_seed, sk_adrs)
        adrs.set_chain_address(i)
        tmp.extend(_wots_chain(ctx, sk, 0, w_minus_1, adrs))
    wots_pk_adrs = adrs.copy()
    wots_pk_adrs.set_type_and_clear(_WOTS_PK)
    wots_pk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    return ctx.t_l(wots_pk_adrs, bytes(tmp))


def _wots_checksum_msg(p: SlhDsaParams, msg: bytes) -> list[int]:
    """Compute WOTS+ base-w message digits concatenated with base-w checksum."""
    msg_digits = _base_2b(msg, p.lg_w, p.len1)
    w_minus_1 = p.w - 1
    csum = 0
    for digit in msg_digits:
        csum += w_minus_1 - digit
    shift = (8 - ((p.len2 * p.lg_w) % 8)) % 8
    csum_bytes_len = (p.len2 * p.lg_w + 7) // 8
    csum_bytes = (csum << shift).to_bytes(csum_bytes_len, "big")
    msg_digits.extend(_base_2b(csum_bytes, p.lg_w, p.len2))
    return msg_digits


def _wots_sign(
    ctx: _SlhHashContext,
    msg: bytes,
    sk_seed: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 7: wots_sign(M, SK.seed, PK.seed, ADRS)."""
    p = ctx.params
    digits = _wots_checksum_msg(p, msg)
    sk_adrs = adrs.copy()
    sk_adrs.set_type_and_clear(_WOTS_PRF)
    sk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    sig = bytearray()
    for i, d_i in enumerate(digits):
        sk_adrs.set_chain_address(i)
        sk = ctx.prf(sk_seed, sk_adrs)
        adrs.set_chain_address(i)
        sig.extend(_wots_chain(ctx, sk, 0, d_i, adrs))
    return bytes(sig)


def _wots_pk_from_sig(
    ctx: _SlhHashContext,
    sig: bytes,
    msg: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 8: wots_pkFromSig(sig, M, PK.seed, ADRS)."""
    p = ctx.params
    n = p.n
    w_minus_1 = p.w - 1
    digits = _wots_checksum_msg(p, msg)
    tmp = bytearray()
    for i, d_i in enumerate(digits):
        adrs.set_chain_address(i)
        part = sig[i * n : (i + 1) * n]
        tmp.extend(_wots_chain(ctx, part, d_i, w_minus_1 - d_i, adrs))
    wots_pk_adrs = adrs.copy()
    wots_pk_adrs.set_type_and_clear(_WOTS_PK)
    wots_pk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    return ctx.t_l(wots_pk_adrs, bytes(tmp))


def _xmss_node(
    ctx: _SlhHashContext,
    sk_seed: bytes,
    i: int,
    z: int,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 9: xmss_node(SK.seed, i, z, PK.seed, ADRS)."""
    if z == 0:
        adrs.set_type_and_clear(_WOTS_HASH)
        adrs.set_key_pair_address(i)
        return _wots_pk_gen(ctx, sk_seed, adrs)
    lnode = _xmss_node(ctx, sk_seed, 2 * i, z - 1, adrs)
    rnode = _xmss_node(ctx, sk_seed, 2 * i + 1, z - 1, adrs)
    adrs.set_type_and_clear(_TREE)
    adrs.set_tree_height(z)
    adrs.set_tree_index(i)
    return ctx.h(adrs, lnode + rnode)


def _xmss_sign(
    ctx: _SlhHashContext,
    msg: bytes,
    sk_seed: bytes,
    idx: int,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 10: xmss_sign(M, SK.seed, idx, PK.seed, ADRS)."""
    auth = bytearray()
    for j in range(ctx.params.h_prime):
        k = (idx >> j) ^ 1
        auth.extend(_xmss_node(ctx, sk_seed, k, j, adrs))
    adrs.set_type_and_clear(_WOTS_HASH)
    adrs.set_key_pair_address(idx)
    sig = _wots_sign(ctx, msg, sk_seed, adrs)
    return sig + bytes(auth)


def _xmss_pk_from_sig(
    ctx: _SlhHashContext,
    idx: int,
    sig_xmss: bytes,
    msg: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 11: xmss_pkFromSig(idx, SIG_XMSS, M, PK.seed, ADRS)."""
    p = ctx.params
    n = p.n
    wots_sig_len = p.len_total * n
    sig = sig_xmss[:wots_sig_len]
    auth = sig_xmss[wots_sig_len:]
    adrs.set_type_and_clear(_WOTS_HASH)
    adrs.set_key_pair_address(idx)
    node = _wots_pk_from_sig(ctx, sig, msg, adrs)
    adrs.set_type_and_clear(_TREE)
    adrs.set_tree_index(idx)
    for k in range(p.h_prime):
        adrs.set_tree_height(k + 1)
        auth_k = auth[k * n : (k + 1) * n]
        if ((idx >> k) & 1) == 0:
            adrs.set_tree_index(adrs.get_tree_index() >> 1)
            node = ctx.h(adrs, node + auth_k)
        else:
            adrs.set_tree_index((adrs.get_tree_index() - 1) >> 1)
            node = ctx.h(adrs, auth_k + node)
    return node


def _ht_sign(
    ctx: _SlhHashContext,
    msg: bytes,
    sk_seed: bytes,
    idx_tree: int,
    idx_leaf: int,
) -> bytes:
    """FIPS 205 Algorithm 12: ht_sign(M, SK.seed, PK.seed, idx_tree, idx_leaf)."""
    p = ctx.params
    hp_mask = (1 << p.h_prime) - 1
    adrs = _Adrs()
    adrs.set_tree_address(idx_tree)
    sig_tmp = _xmss_sign(ctx, msg, sk_seed, idx_leaf, adrs)
    sig_ht = bytearray(sig_tmp)
    root = _xmss_pk_from_sig(ctx, idx_leaf, sig_tmp, msg, adrs)
    for j in range(1, p.d):
        idx_leaf = idx_tree & hp_mask
        idx_tree >>= p.h_prime
        adrs.set_layer_address(j)
        adrs.set_tree_address(idx_tree)
        sig_tmp = _xmss_sign(ctx, root, sk_seed, idx_leaf, adrs)
        sig_ht.extend(sig_tmp)
        if j < p.d - 1:
            root = _xmss_pk_from_sig(ctx, idx_leaf, sig_tmp, root, adrs)
    return bytes(sig_ht)


def _ht_verify(
    ctx: _SlhHashContext,
    msg: bytes,
    sig_ht: bytes,
    idx_tree: int,
    idx_leaf: int,
    pk_root: bytes,
) -> bool:
    """FIPS 205 Algorithm 13: ht_verify(M, SIG_HT, PK.seed, idx_tree, idx_leaf, PK.root)."""
    p = ctx.params
    hp_mask = (1 << p.h_prime) - 1
    xmss_sig_len = (p.len_total + p.h_prime) * p.n
    adrs = _Adrs()
    adrs.set_tree_address(idx_tree)
    sig_tmp = sig_ht[:xmss_sig_len]
    node = _xmss_pk_from_sig(ctx, idx_leaf, sig_tmp, msg, adrs)
    for j in range(1, p.d):
        idx_leaf = idx_tree & hp_mask
        idx_tree >>= p.h_prime
        adrs.set_layer_address(j)
        adrs.set_tree_address(idx_tree)
        sig_tmp = sig_ht[j * xmss_sig_len : (j + 1) * xmss_sig_len]
        node = _xmss_pk_from_sig(ctx, idx_leaf, sig_tmp, node, adrs)
    return hmac.compare_digest(node, pk_root)


def _fors_sk_gen(
    ctx: _SlhHashContext,
    sk_seed: bytes,
    adrs: _Adrs,
    idx: int,
) -> bytes:
    """FIPS 205 Algorithm 14: fors_skGen(SK.seed, PK.seed, ADRS, idx)."""
    sk_adrs = adrs.copy()
    sk_adrs.set_type_and_clear(_FORS_PRF)
    sk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    sk_adrs.set_tree_index(idx)
    return ctx.prf(sk_seed, sk_adrs)


def _fors_node(
    ctx: _SlhHashContext,
    sk_seed: bytes,
    i: int,
    z: int,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 15: fors_node(SK.seed, i, z, PK.seed, ADRS)."""
    if z == 0:
        sk = _fors_sk_gen(ctx, sk_seed, adrs, i)
        adrs.set_tree_height(0)
        adrs.set_tree_index(i)
        return ctx.f(adrs, sk)
    lnode = _fors_node(ctx, sk_seed, 2 * i, z - 1, adrs)
    rnode = _fors_node(ctx, sk_seed, 2 * i + 1, z - 1, adrs)
    adrs.set_tree_height(z)
    adrs.set_tree_index(i)
    return ctx.h(adrs, lnode + rnode)


def _fors_sign(
    ctx: _SlhHashContext,
    md: bytes,
    sk_seed: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 16: fors_sign(md, SK.seed, PK.seed, ADRS)."""
    p = ctx.params
    indices = _base_2b(md, p.a, p.k)
    sig_fors = bytearray()
    for i, idx in enumerate(indices):
        sig_fors.extend(_fors_sk_gen(ctx, sk_seed, adrs, (i << p.a) + idx))
        for j in range(p.a):
            s = (idx >> j) ^ 1
            sig_fors.extend(_fors_node(ctx, sk_seed, (i << (p.a - j)) + s, j, adrs))
    return bytes(sig_fors)


def _fors_pk_from_sig(
    ctx: _SlhHashContext,
    sig_fors: bytes,
    md: bytes,
    adrs: _Adrs,
) -> bytes:
    """FIPS 205 Algorithm 17: fors_pkFromSig(SIG_FORS, md, PK.seed, ADRS)."""
    p = ctx.params
    n = p.n
    indices = _base_2b(md, p.a, p.k)
    tree_sig_len = (p.a + 1) * n
    roots = bytearray()
    for i, idx in enumerate(indices):
        offset = i * tree_sig_len
        sk = sig_fors[offset : offset + n]
        auth = sig_fors[offset + n : offset + tree_sig_len]
        adrs.set_tree_height(0)
        adrs.set_tree_index((i << p.a) + idx)
        node = ctx.f(adrs, sk)
        for j in range(p.a):
            adrs.set_tree_height(j + 1)
            auth_j = auth[j * n : (j + 1) * n]
            if ((idx >> j) & 1) == 0:
                adrs.set_tree_index(adrs.get_tree_index() >> 1)
                node = ctx.h(adrs, node + auth_j)
            else:
                adrs.set_tree_index((adrs.get_tree_index() - 1) >> 1)
                node = ctx.h(adrs, auth_j + node)
        roots.extend(node)
    fors_pk_adrs = adrs.copy()
    fors_pk_adrs.set_type_and_clear(_FORS_ROOTS)
    fors_pk_adrs.set_key_pair_address(adrs.get_key_pair_address())
    return ctx.t_l(fors_pk_adrs, bytes(roots))


def _split_digest(p: SlhDsaParams, digest: bytes) -> tuple[bytes, int, int]:
    """Split H_msg digest into (md, idx_tree, idx_leaf) per FIPS 205 Algorithms 19/20."""
    md_len = (p.k * p.a + 7) // 8
    tree_bits = p.h - p.h_prime
    tree_len = (tree_bits + 7) // 8
    leaf_len = (p.h_prime + 7) // 8
    md = digest[:md_len]
    tmp_idx_tree = digest[md_len : md_len + tree_len]
    tmp_idx_leaf = digest[md_len + tree_len : md_len + tree_len + leaf_len]
    idx_tree = _to_int(tmp_idx_tree) & ((1 << tree_bits) - 1)
    idx_leaf = _to_int(tmp_idx_leaf) & ((1 << p.h_prime) - 1)
    return md, idx_tree, idx_leaf


def slh_keygen(
    alg: str = "slh-dsa-shake-256f",
    *,
    sk_seed: bytes | None = None,
    sk_prf: bytes | None = None,
    pk_seed: bytes | None = None,
) -> tuple[bytes, bytes]:
    """FIPS 205 Algorithm 18/21: SLH-DSA key generation.

    Returns ``(public_key, secret_key)``.
    """
    p = resolve_params(alg)
    n = p.n
    sk_seed_b = secrets.token_bytes(n) if sk_seed is None else sk_seed
    sk_prf_b = secrets.token_bytes(n) if sk_prf is None else sk_prf
    pk_seed_b = secrets.token_bytes(n) if pk_seed is None else pk_seed
    if len(sk_seed_b) != n or len(sk_prf_b) != n or len(pk_seed_b) != n:
        msg = f"All seeds must be {n} bytes for {p.name}"
        raise ValueError(msg)
    ctx = _SlhHashContext(p, pk_seed_b)
    adrs = _Adrs()
    adrs.set_layer_address(p.d - 1)
    pk_root = _xmss_node(ctx, sk_seed_b, 0, p.h_prime, adrs)
    pk = pk_seed_b + pk_root
    sk = sk_seed_b + sk_prf_b + pk_seed_b + pk_root
    return pk, sk


def slh_sign(
    message: bytes,
    secret_key: bytes,
    alg: str = "slh-dsa-shake-256f",
    *,
    ctx: bytes = b"",
    deterministic: bool = False,
) -> bytes:
    """FIPS 205 Algorithm 22: pure SLH-DSA signing (``M' = 0x00 || len(ctx) || ctx || M``)."""
    p = resolve_params(alg)
    if len(ctx) > 255:
        msg = "SLH-DSA context string must be <= 255 bytes"
        raise ValueError(msg)
    if len(secret_key) != p.sk_bytes:
        msg = f"Expected {p.sk_bytes}-byte secret key for {p.name}, got {len(secret_key)}"
        raise ValueError(msg)
    m_prime = b"\x00" + bytes((len(ctx),)) + ctx + message
    n = p.n
    sk_seed = secret_key[0:n]
    sk_prf = secret_key[n : 2 * n]
    pk_seed = secret_key[2 * n : 3 * n]
    pk_root = secret_key[3 * n : 4 * n]
    opt_rand = pk_seed if deterministic else secrets.token_bytes(n)

    hctx = _SlhHashContext(p, pk_seed)
    r = hctx.prf_msg(sk_prf, opt_rand, m_prime)
    digest = hctx.h_msg(r, pk_root, m_prime)
    md, idx_tree, idx_leaf = _split_digest(p, digest)

    adrs = _Adrs()
    adrs.set_tree_address(idx_tree)
    adrs.set_type_and_clear(_FORS_TREE)
    adrs.set_key_pair_address(idx_leaf)
    sig_fors = _fors_sign(hctx, md, sk_seed, adrs)
    pk_fors = _fors_pk_from_sig(hctx, sig_fors, md, adrs)
    sig_ht = _ht_sign(hctx, pk_fors, sk_seed, idx_tree, idx_leaf)
    return r + sig_fors + sig_ht


def slh_verify(
    message: bytes,
    signature: bytes,
    public_key: bytes,
    alg: str = "slh-dsa-shake-256f",
    *,
    ctx: bytes = b"",
) -> bool:
    """FIPS 205 Algorithm 24: pure SLH-DSA verification."""
    p = resolve_params(alg)
    if len(ctx) > 255:
        return False
    if len(public_key) != p.pk_bytes or len(signature) != p.sig_bytes:
        return False
    m_prime = b"\x00" + bytes((len(ctx),)) + ctx + message
    n = p.n
    pk_seed = public_key[0:n]
    pk_root = public_key[n : 2 * n]
    r = signature[0:n]
    fors_sig_len = p.k * (1 + p.a) * n
    sig_fors = signature[n : n + fors_sig_len]
    sig_ht = signature[n + fors_sig_len :]

    hctx = _SlhHashContext(p, pk_seed)
    digest = hctx.h_msg(r, pk_root, m_prime)
    md, idx_tree, idx_leaf = _split_digest(p, digest)

    adrs = _Adrs()
    adrs.set_tree_address(idx_tree)
    adrs.set_type_and_clear(_FORS_TREE)
    adrs.set_key_pair_address(idx_leaf)
    pk_fors = _fors_pk_from_sig(hctx, sig_fors, md, adrs)
    return _ht_verify(hctx, pk_fors, sig_ht, idx_tree, idx_leaf, pk_root)
