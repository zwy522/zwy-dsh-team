#!/usr/bin/env python3
"""Round-2 systematic comparison for wide-dynamic-range FP64 Ozaki-II.

Builds on the preliminary study (`fp64_wide_dynamic_study.py`) and compares:
  1. baseline single-scale Ozaki-II with more moduli s (s = 14..49);
  2. K-block block-scaled Ozaki-II (B = 4..64 at s = 16, plus B = 2, 1 fallback);
  3. row/column exponent-interval grouping, two variants:
       - global intervals: g = (emax - e) // delta  (bins of <= delta exponent levels)
       - within-row/column sorted greedy clusters of span <= delta-1 (ids 0,1,...)
     for budget delta = 4/5/8/12/16, with s(delta) = 16,16,17,18,19 (lossless
     groups) and with s = 16 (lossy groups, certificate covers lost bits);
  4. adaptive refinement is studied in `fp64_wide_dyn_adaptive.py` (imports this
     module's engine).

Unified statistics per (case, method): error/tol, #outputs over tolerance,
certificate bound/tol, #outputs whose certificate bound exceeds tolerance,
passes, moduli s, group count, intra-group exponent span, hardware cost =
passes * s / 16.

Definition notes
----------------
* FP64 values are carried as raw 64-bit patterns; all arithmetic that forms the
  result is Python integer/Fraction arithmetic (no native FP64 arithmetic).
* Exponent: unbiased e = er - 1023 using `ozcore_fp64_ref.parts_for_scale`
  (subnormals normalised; zeros are excluded from groups).
* Group scaling: the same tight 8-bit / borrow Ceil-magnitude scaler as the
  reference (`tight_shift_bits`), applied to the group's own elements.
* A pass is one M x N x K GEMM over the tile for a group pair (g,h):
  A_pass[i,k] = qA[i,k] if gA(i,k)=g else 0, B_pass[k,j] = qB[k,j] if
  gB(k,j)=h else 0.  Each pass uses s moduli.  For global bins the pair key is
  (global bin id); for sorted grouping it is (row cluster rank, col cluster
  rank).  Tile-level passes = number of nonempty pair keys over the tile
  (the number of GEMMs the array executes).  Per-output active pairs are the
  keys that are nonempty for that output.
* Certificate: per output, sum over its pairs of the pair-restricted lost-bit
  bound
     2^-mu F_A ||B||_1 + 2^-nu F_B ||A||_1 + 2^-(mu+nu) F_A F_B + 2u|AB|
  plus a subnormal allowance, with all sums restricted to the k in that pair.
  tol = gamma_K * sum_k |a_ik b_kj|, gamma_K = K 2^-53 / (1 - K 2^-53).
  The reference certificate (`ozcore_fp64_ref.certificate`) is used verbatim
  for baseline and K-block passes.
* Actual error = |value(RN-even(result)) - exact rational sum|.
* CRT capacity: every integer dot product C must satisfy 2|C| < P_s.
* Cost = passes * s / 16 (normalised to the s=16 single-scale baseline).

Moduli above s=16 (the RTL currently supports s=14/15/16 only) use the next
pairwise-coprime 8-bit moduli [191,181,179,173,...] (ORDER below; 256 plus the
odd primes <= 251 spans the full 8-bit coprime pool, P_max = 2^341.88 at the
49-modulus prefix; s_max = 54 with the same P).  The tight scaler only needs
(Pe, M_frac) of P, so the extended plans are well defined.

Usage:
    python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4            # headline run
    python3 sw/fp64/fp64_wide_dyn_round2.py --tile 2            # comparability
    python3 sw/fp64/fp64_wide_dyn_round2.py --quick             # fast subset
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import random
import sys
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'scripts'))

import ozcore_fp64_ref as r          # noqa: E402
import ozcore_fp64_proto as proto    # noqa: E402

# ---------------------------------------------------------------------------
# moduli / plans
# ---------------------------------------------------------------------------
# Pairs of 8-bit pairwise-coprime moduli: first 16 keep the existing OzCore
# prefix; s=17..49 append the remaining odd primes <= 251.
MODULI_EXT = [
    256, 255, 253, 251, 247, 241, 239, 233, 229, 227, 223, 217, 211, 199,
    197, 193,
    191, 181, 179, 173, 167, 163, 157, 151, 149, 139, 137, 131, 127, 113,
    109, 107, 103, 101, 97, 89, 83, 79, 73, 71, 67, 61, 59, 53, 47, 43,
    41, 37, 29,
]
S_MAX = 49          # 256 + all odd primes <= 251 that are not inside the 16-prefix composites
U = Fraction(1, 1 << 53)


def plan_ext(s: int) -> dict:
    """Plan for any s in [1, S_MAX]; extends proto.plan above 16."""
    if s <= 16:
        return proto.plan(s)
    if s > len(MODULI_EXT):
        raise ValueError(f's must be <= {len(MODULI_EXT)}, got {s}')
    moduli = MODULI_EXT[:s]
    P = 1
    for m in moduli:
        P *= m
    Pe = P.bit_length() - 1
    M_frac = (P >> (Pe - 8)) & 0xFF
    Mi = [P // m for m in moduli]
    inv = [pow(mi, -1, m) for mi, m in zip(Mi, moduli)]
    w = [(mi * vi) % P for mi, vi in zip(Mi, inv)]
    return dict(s=s, moduli=moduli, P=P, Pe=Pe, M_frac=M_frac, w=w)


_PLANS: dict[int, dict] = {}


def get_plan(s: int) -> dict:
    if s not in _PLANS:
        _PLANS[s] = plan_ext(s)
    return _PLANS[s]


def pow2(e: int) -> Fraction:
    return Fraction(1 << e) if e >= 0 else Fraction(1, 1 << (-e))


def frac_to_bits(f: Fraction) -> int:
    """Exact RN-even conversion of a dyadic rational to binary64 bits."""
    if f == 0:
        return 0
    sgn = 1 if f < 0 else 0
    f = abs(f)
    n, d = f.numerator, f.denominator
    assert d & (d - 1) == 0
    bits, _ov, _un, _sub = r.int_to_fp64_rne(n if not sgn else -n, -(d.bit_length() - 1))
    return bits


def gamma(K: int) -> Fraction:
    return Fraction(K, 1 << 53) / (1 - Fraction(K, 1 << 53))


def headroom(K: int, s: int) -> int:
    """Worst-case (all-equal row) tight-scaler headroom: mu - 52."""
    pl = get_plan(s)
    mu = r.tight_shift_bits([r.bits_of_float(1.0)] * K, pl)['mu']
    return mu - 52


def required_s(delta: int, K: int = 128) -> int:
    """Smallest s in [14, S_MAX] whose worst-case headroom is >= delta."""
    for s in range(14, S_MAX + 1):
        if headroom(K, s) >= delta:
            return s
    return S_MAX


# ---------------------------------------------------------------------------
# scenarios (same generator as the preliminary study, parameterised M, N)
# ---------------------------------------------------------------------------
CASES = ['normal', 'wide60', 'wide1000', 'cancel', 'hpc_lognormal', 'illcond']
# Mantissa-robustness variants: same exponent/sign structure as the preliminary
# scenarios but with general 53-bit mantissas (2+U).  The preliminary wide60 /
# wide1000 / hpc_lognormal / illcond values are exact powers of two, so
# right-shifts inside a group lose no bits; these variants exercise the
# lost-bit path (F_A/F_B) for real.
EXTRA_CASES = ['wide60_rm', 'wide1000_rm', 'hpc_rm', 'illcond_rm']
GEN_CASES = CASES + EXTRA_CASES
SEED = 20261230


def gen_case(kind: str, rng: random.Random, M: int, N: int, K: int):
    A = [[0] * K for _ in range(M)]
    B = [[0] * N for _ in range(K)]
    fbits = r.bits_of_float
    if kind == 'normal':
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20)
                                * (-1 if rng.random() < .5 else 1))
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20)
                                * (-1 if rng.random() < .5 else 1))
    elif kind == 'wide60':
        for i in range(M):
            A[i][0] = fbits(1.0)
            for k in range(1, K):
                A[i][k] = fbits(2.0 ** -60)
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits(2.0 ** (-(k % 3) * 10) * (-1 if k % 2 else 1))
    elif kind == 'wide1000':
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits(2.0 ** rng.randint(-1000, 0))
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits(2.0 ** rng.randint(-1000, 0) * (-1 if rng.random() < .5 else 1))
    elif kind == 'cancel':
        for i in range(M):
            A[i][0] = fbits(1.0)
            A[i][1] = fbits(1.3 * 2.0 ** -20)
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits(1.0) if k == 0 else (
                    fbits(-(2.0 ** 20)) if k == 1 else fbits(0.0))
    elif kind == 'hpc_lognormal':
        for i in range(M):
            for k in range(K):
                A[i][k] = r.bits_of_float(math.copysign(2.0 ** int(rng.gauss(0, 30)),
                                                        rng.random() - .5))
        for k in range(K):
            for j in range(N):
                B[k][j] = r.bits_of_float(math.copysign(2.0 ** int(rng.gauss(0, 30)),
                                                        rng.random() - .5))
    elif kind == 'illcond':
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits(2.0 ** 500) if k % 2 == 0 else fbits(1.0)
                A[i][k] = A[i][k] | (1 << 63) if (k // 2) % 2 else A[i][k]
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits(1.0) if k % 2 == 0 else fbits(2.0 ** 500)
                B[k][j] = B[k][j] | (1 << 63) if k % 4 >= 2 else B[k][j]
    elif kind == 'wide60_rm':
        for i in range(M):
            A[i][0] = fbits(1.0)
            for k in range(1, K):
                A[i][k] = fbits((2.0 + rng.random()) * 2.0 ** -60)
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits((2.0 + rng.random()) * 2.0 ** (-(k % 3) * 10)
                                * (-1 if k % 2 else 1))
    elif kind == 'wide1000_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits((2.0 + rng.random()) * 2.0 ** rng.randint(-1000, 0))
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits((2.0 + rng.random()) * 2.0 ** rng.randint(-1000, 0)
                                * (-1 if rng.random() < .5 else 1))
    elif kind == 'hpc_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = r.bits_of_float((2.0 + rng.random()) * math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
        for k in range(K):
            for j in range(N):
                B[k][j] = r.bits_of_float((2.0 + rng.random()) * math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
    elif kind == 'illcond_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits((2.0 + rng.random()) * (2.0 ** 500 if k % 2 == 0 else 1.0))
                A[i][k] = A[i][k] | (1 << 63) if (k // 2) % 2 else A[i][k]
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits((2.0 + rng.random()) * (1.0 if k % 2 == 0 else 2.0 ** 500))
                B[k][j] = B[k][j] | (1 << 63) if k % 4 >= 2 else B[k][j]
    else:
        raise ValueError(f'unknown case {kind!r}')
    return A, B


def load_cases(M: int, N: int, K: int, seed: int = SEED, cases=None):
    """Generate all cases from ONE shared RNG in canonical order.

    With M=N=2, K=128, seed=20261230 this reproduces the preliminary study's
    matrices exactly; M=N=4 is the round-2 headline tile.
    """
    rng = random.Random(seed)
    want = set(cases) if cases else set(CASES)
    out = []
    for kind in GEN_CASES:
        A, B = gen_case(kind, rng, M, N, K)
        if kind in want:
            out.append((kind, A, B))
    return out


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def decode(bits: int):
    """(sign, unbiased exponent e, mant53) for a finite nonzero FP64 pattern."""
    sgn, er, m = r.parts_for_scale(int(bits))
    return sgn, er - 1023, m


def abs_val(bits: int) -> Fraction:
    return abs(r.bits_fraction(int(bits)))


def _aggregate_spans(spans):
    if not spans:
        return 0, 0.0
    return max(spans), sum(spans) / len(spans)


# ---------------------------------------------------------------------------
# group scaling engine
# ---------------------------------------------------------------------------
def tight_group_scale(elems, pl):
    """Tight scale one group.  elems: list of (k, bits).

    Returns (mu, {k: (q, res, |value|)}, span) where res is the lost-bit
    residual in integer units: |value * 2^mu - q|.
    """
    vals = [bits for _, bits in elems]
    mu = r.tight_shift_bits(vals, pl)['mu']
    out = {}
    es = []
    for k, bits in elems:
        sgn, er, m = r.parts_for_scale(int(bits))
        e = er - 1023
        es.append(e)
        lam = mu + e - 52
        q = proto.round_ceil_mag(m, lam, sgn)
        if lam < 0:
            sh = -lam
            res = Fraction((abs(q) << sh) - m, 1 << sh)
        else:
            res = Fraction(0)
        out[k] = (q, res, abs_val(bits))
    span = (max(es) - min(es)) if es else 0
    return mu, out, span


class GroupScaler:
    """Per-row (A) or per-column (B) group assignment + tight scaling."""

    def __init__(self, vals, delta: int, variant: str, s: int, emax: int | None = None):
        pl = get_plan(s)
        self.pl = pl
        self.delta = delta
        self.variant = variant
        elems = []
        for k, bits in enumerate(vals):
            sgn, er, m = r.parts_for_scale(int(bits))
            if m == 0:
                continue
            elems.append((k, er - 1023, bits))
        self.gid: dict[int, int] = {}
        groups: dict[int, list] = {}
        if variant == 'global':
            assert emax is not None
            for k, e, bits in elems:
                g = (emax - e) // delta
                self.gid[k] = g
                groups.setdefault(g, []).append((k, bits))
        elif variant == 'sorted':
            elems.sort(key=lambda x: (-x[1], x[0]))
            g = -1
            cur_hi = None
            for k, e, bits in elems:
                if cur_hi is None or e < cur_hi - (delta - 1):
                    g += 1
                    cur_hi = e
                self.gid[k] = g
                groups.setdefault(g, []).append((k, bits))
        else:
            raise ValueError(variant)
        self.groups: dict[int, dict] = {}
        self.spans = []
        for g, els in groups.items():
            mu, qr, span = tight_group_scale(els, self.pl)
            self.groups[g] = dict(mu=mu, qr=qr, span=span,
                                  F=sum(v[1] for v in qr.values()))
            self.spans.append(span)
        self.n_groups = len(groups)
        self.span_max, self.span_mean = _aggregate_spans(self.spans)


def tile_emax(A, B):
    emax = None
    for row in A:
        for bits in row:
            sgn, er, m = r.parts_for_scale(int(bits))
            if m:
                e = er - 1023
                emax = e if emax is None else max(emax, e)
    for row in B:
        for bits in row:
            sgn, er, m = r.parts_for_scale(int(bits))
            if m:
                e = er - 1023
                emax = e if emax is None else max(emax, e)
    return 0 if emax is None else emax


# ---------------------------------------------------------------------------
# exact reference / tolerance
# ---------------------------------------------------------------------------
def exact_and_absprod(A, B, M, N, K):
    exact = [[Fraction(0)] * N for _ in range(M)]
    absprod = [[Fraction(0)] * N for _ in range(M)]
    Af = [[r.bits_fraction(int(u)) for u in row] for row in A]
    Bf = [[r.bits_fraction(int(B[k][j])) for j in range(N)] for k in range(K)]
    for i in range(M):
        for j in range(N):
            s = Fraction(0)
            ap = Fraction(0)
            for k in range(K):
                p = Af[i][k] * Bf[k][j]
                s += p
                ap += abs(p)
            exact[i][j] = s
            absprod[i][j] = ap
    return exact, absprod


# ---------------------------------------------------------------------------
# methods
# ---------------------------------------------------------------------------
def run_baseline(A, B, s, M, N, K, exact=None, absprod=None):
    pl = get_plan(s)
    Aints, mu, lamA, resA = r.scale_bits_matrix(A, pl, axis=1)
    Bints, nu, lamB, resB = r.scale_bits_matrix(B, pl, axis=0)
    cert = r.certificate(A, B, mu, nu, resA, resB, pl)
    gk = gamma(K)
    if exact is None:
        exact, absprod = exact_and_absprod(A, B, M, N, K)
    outs = []
    for i in range(M):
        for j in range(N):
            C = 0
            for k in range(K):
                C += Aints[i][k] * Bints[k][j]
            T = Fraction(C) * pow2(-(mu[i] + nu[j]))
            bits = frac_to_bits(T)
            err = abs(r.bits_fraction(bits) - exact[i][j])
            tol = gk * absprod[i][j]
            outs.append(dict(i=i, j=j, err=err, tol=tol, bound=cert['bound'][i][j],
                             err_tol=float(err / tol) if tol else 0.0,
                             bnd_tol=float(cert['bound'][i][j] / tol) if tol else 0.0,
                             cap_ok=(2 * abs(C) < pl['P']), pairs=1))
    # group stats: one group per row/col; span = exponent span of the row/col
    a_spans = []
    for i in range(M):
        es = [decode(u)[1] for u in A[i] if r.parts_for_scale(int(u))[2]]
        if es:
            a_spans.append(max(es) - min(es))
    b_spans = []
    for j in range(N):
        es = [decode(B[k][j])[1] for k in range(K) if r.parts_for_scale(int(B[k][j]))[2]]
        if es:
            b_spans.append(max(es) - min(es))
    ast = _aggregate_spans(a_spans)
    bst = _aggregate_spans(b_spans)
    return dict(method='baseline', variant='', delta='', block='', s=s,
                passes=1, cost=s / 16.0, outputs=outs,
                groups_A_max=1, groups_A_mean=1.0, groups_B_max=1, groups_B_mean=1.0,
                span_A_max=ast[0], span_A_mean=ast[1],
                span_B_max=bst[0], span_B_mean=bst[1])


def run_kblock(A, B, block, s, M, N, K, exact=None, absprod=None):
    pl = get_plan(s)
    P = pl['P']
    if exact is None:
        exact, absprod = exact_and_absprod(A, B, M, N, K)
    acc = [[Fraction(0)] * N for _ in range(M)]
    bnd = [[Fraction(0)] * N for _ in range(M)]
    cap = [[True] * N for _ in range(M)]
    passes = 0
    a_spans, b_spans = [], []
    for k0 in range(0, K, block):
        k1 = min(K, k0 + block)
        Asub = [row[k0:k1] for row in A]
        Bsub = [B[k] for k in range(k0, k1)]
        Aints, mu, la, ra = r.scale_bits_matrix(Asub, pl, axis=1)
        Bints, nu, lb, rb = r.scale_bits_matrix(Bsub, pl, axis=0)
        cert = r.certificate(Asub, Bsub, mu, nu, ra, rb, pl)
        passes += 1
        for i in range(M):
            es = [decode(u)[1] for u in Asub[i] if r.parts_for_scale(int(u))[2]]
            if es:
                a_spans.append(max(es) - min(es))
        for j in range(N):
            es = [decode(Bsub[k][j])[1] for k in range(k1 - k0)
                  if r.parts_for_scale(int(Bsub[k][j]))[2]]
            if es:
                b_spans.append(max(es) - min(es))
        for i in range(M):
            for j in range(N):
                C = 0
                for q in range(k1 - k0):
                    C += Aints[i][q] * Bints[q][j]
                if 2 * abs(C) >= P:
                    cap[i][j] = False
                acc[i][j] += Fraction(C) * pow2(-(mu[i] + nu[j]))
                bnd[i][j] += cert['bound'][i][j]
    gk = gamma(K)
    outs = []
    for i in range(M):
        for j in range(N):
            bits = frac_to_bits(acc[i][j])
            err = abs(r.bits_fraction(bits) - exact[i][j])
            tol = gk * absprod[i][j]
            outs.append(dict(i=i, j=j, err=err, tol=tol, bound=bnd[i][j],
                             err_tol=float(err / tol) if tol else 0.0,
                             bnd_tol=float(bnd[i][j] / tol) if tol else 0.0,
                             cap_ok=cap[i][j], pairs=passes))
    ast = _aggregate_spans(a_spans)
    bst = _aggregate_spans(b_spans)
    ng = (K + block - 1) // block
    return dict(method='kblock', variant='', delta='', block=block, s=s,
                passes=passes, cost=passes * s / 16.0, outputs=outs,
                groups_A_max=ng, groups_A_mean=float(ng),
                groups_B_max=ng, groups_B_mean=float(ng),
                span_A_max=ast[0], span_A_mean=ast[1],
                span_B_max=bst[0], span_B_mean=bst[1])


def run_grouping(A, B, delta, variant, s, M, N, K, exact=None, absprod=None):
    """Exponent-interval group-pair method (global bins or sorted clusters)."""
    pl = get_plan(s)
    P = pl['P']
    if exact is None:
        exact, absprod = exact_and_absprod(A, B, M, N, K)
    emax = tile_emax(A, B) if variant == 'global' else None
    Arows = [GroupScaler(A[i], delta, variant, s, emax) for i in range(M)]
    Bcols = []
    for j in range(N):
        Bcols.append(GroupScaler([B[k][j] for k in range(K)], delta, variant, s, emax))
    gk = gamma(K)
    outs = []
    tile_pairs = set()
    a_spans = []
    for rc in Arows:
        a_spans.extend(rc.spans)
    b_spans = []
    for cc in Bcols:
        b_spans.extend(cc.spans)
    for i in range(M):
        RA = Arows[i]
        for j in range(N):
            RB = Bcols[j]
            pairs: dict[tuple, list] = {}
            for k in range(K):
                ga = RA.gid.get(k)
                gb = RB.gid.get(k)
                if ga is None or gb is None:
                    continue
                pairs.setdefault((ga, gb), []).append(k)
            T = Fraction(0)
            bnd = Fraction(0)
            cap_ok = True
            for key, ks in pairs.items():
                tile_pairs.add(key)
                ga, gb = key
                GA = RA.groups[ga]
                GB = RB.groups[gb]
                mu = GA['mu']
                nu = GB['mu']
                C = 0
                FA = Fraction(0)
                FB = Fraction(0)
                normA = Fraction(0)
                normB = Fraction(0)
                ab = Fraction(0)
                for k in ks:
                    qa, ra_, aa = GA['qr'][k]
                    qb, rb_, bb = GB['qr'][k]
                    C += qa * qb
                    FA += ra_
                    FB += rb_
                    normA += aa
                    normB += bb
                    ab += aa * bb
                if 2 * abs(C) >= P:
                    cap_ok = False
                T += Fraction(C) * pow2(-(mu + nu))
                bnd += (pow2(-mu) * FA * normB + pow2(-nu) * FB * normA
                        + pow2(-(mu + nu)) * FA * FB + 2 * U * ab)
                if ab < Fraction(1, 1 << 1022):
                    bnd += Fraction(1, 1 << 1074)
            bits = frac_to_bits(T)
            err = abs(r.bits_fraction(bits) - exact[i][j])
            tol = gk * absprod[i][j]
            outs.append(dict(i=i, j=j, err=err, tol=tol, bound=bnd,
                             err_tol=float(err / tol) if tol else 0.0,
                             bnd_tol=float(bnd / tol) if tol else 0.0,
                             cap_ok=cap_ok, pairs=len(pairs)))
    passes = len(tile_pairs)
    ast = _aggregate_spans(a_spans)
    bst = _aggregate_spans(b_spans)
    ga_counts = [x.n_groups for x in Arows]
    gb_counts = [x.n_groups for x in Bcols]
    return dict(method='group_' + variant, variant=variant, delta=delta, block='', s=s,
                passes=passes, cost=passes * s / 16.0, outputs=outs,
                groups_A_max=max(ga_counts) if ga_counts else 0,
                groups_A_mean=sum(ga_counts) / len(ga_counts) if ga_counts else 0.0,
                groups_B_max=max(gb_counts) if gb_counts else 0,
                groups_B_mean=sum(gb_counts) / len(gb_counts) if gb_counts else 0.0,
                span_A_max=ast[0], span_A_mean=ast[1],
                span_B_max=bst[0], span_B_mean=bst[1])


def summarize(res: dict) -> dict:
    outs = res['outputs']
    n = len(outs)
    return dict(
        case=res.get('case', ''),
        method=res['method'], variant=res['variant'], delta=res['delta'],
        block=res['block'], s=res['s'],
        passes=res['passes'], cost=round(res['cost'], 4), n_out=n,
        over_tol=sum(1 for o in outs if o['err_tol'] > 1.0),
        bound_over=sum(1 for o in outs if o['bnd_tol'] > 1.0),
        max_err_tol=max((o['err_tol'] for o in outs), default=0.0),
        max_bound_tol=max((o['bnd_tol'] for o in outs), default=0.0),
        max_pairs=max((o['pairs'] for o in outs), default=0),
        mean_pairs=(sum(o['pairs'] for o in outs) / n) if n else 0.0,
        groups_A_max=res['groups_A_max'], groups_A_mean=round(res['groups_A_mean'], 3),
        groups_B_max=res['groups_B_max'], groups_B_mean=round(res['groups_B_mean'], 3),
        span_A_max=res['span_A_max'], span_A_mean=round(res['span_A_mean'], 2),
        span_B_max=res['span_B_max'], span_B_mean=round(res['span_B_mean'], 2),
        cap_bad=sum(1 for o in outs if not o['cap_ok']),
    )


# ---------------------------------------------------------------------------
# sweep definition
# ---------------------------------------------------------------------------
BASE_S = [14, 15, 16, 17, 18, 19, 20, 21, 22, 24, 28, 32, 36, 40, 44, 49]
KBLOCK_B = [4, 8, 16, 32, 64]
KBLOCK_B_FALLBACK = [2, 1]
GROUP_DELTAS = [4, 5, 8, 12, 16]
GROUP_VARIANTS = ['global', 'sorted']


def sweep_config(tile: int, quick: bool = False, K: int = 128):
    """Return list of (method, kwargs) to evaluate for a given tile."""
    base_s = BASE_S if not quick else [14, 16, 17, 18, 20, 24, 32, 49]
    kblock = KBLOCK_B if not quick else [4, 16, 64]
    deltas = GROUP_DELTAS if not quick else [4, 8, 16]
    cfgs = [('baseline', dict(s=s)) for s in base_s]
    cfgs += [('kblock', dict(block=b, s=16)) for b in kblock + KBLOCK_B_FALLBACK]
    for variant in GROUP_VARIANTS:
        for delta in deltas:
            sd = required_s(delta, K)
            cfgs.append(('group', dict(delta=delta, variant=variant, s=sd)))
            if sd != 16:
                # lossy s=16 variant; identical to the lossless row when s(delta)=16
                cfgs.append(('group', dict(delta=delta, variant=variant, s=16)))
    return cfgs


def evaluate(case, A, B, method, kw, M, N, K, exact, absprod):
    if method == 'baseline':
        res = run_baseline(A, B, kw['s'], M, N, K, exact, absprod)
    elif method == 'kblock':
        res = run_kblock(A, B, kw['block'], kw['s'], M, N, K, exact, absprod)
    elif method == 'group':
        res = run_grouping(A, B, kw['delta'], kw['variant'], kw['s'], M, N, K,
                           exact, absprod)
    else:
        raise ValueError(method)
    res['case'] = case
    return res


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------
SWEEP_COLS = ['case', 'method', 'variant', 'delta', 'block', 's', 'passes', 'cost',
              'n_out', 'over_tol', 'bound_over', 'max_err_tol', 'max_bound_tol',
              'max_pairs', 'mean_pairs', 'groups_A_max', 'groups_A_mean',
              'groups_B_max', 'groups_B_mean', 'span_A_max', 'span_A_mean',
              'span_B_max', 'span_B_mean', 'cap_bad']
OUT_COLS = ['case', 'method', 'variant', 'delta', 'block', 's', 'i', 'j', 'pairs',
            'err_tol', 'bound_tol', 'cap_ok']


def _fmt(x):
    if isinstance(x, float):
        return f'{x:.3g}'
    return str(x)


def run_sweep(M=4, N=4, K=128, outdir='docs/fp64_results', quick=False,
              cases=None, seed=SEED, verbose=True, tag=''):
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    cfgs = sweep_config(M, quick, K)
    data = load_cases(M, N, K, seed, cases)
    rows = []
    out_rows = []
    log_lines = []
    log_lines.append(f'round-2 wide-dynamic sweep: M={M} N={N} K={K} seed={seed}')
    log_lines.append(f'cost = tile_passes * s / 16; tol = gamma_K * sum|a b|; '
                     f'gamma_K = K*2^-53/(1-K*2^-53)')
    log_lines.append('')
    for case, A, B in data:
        exact, absprod = exact_and_absprod(A, B, M, N, K)
        if verbose:
            print(f'== case {case}')
        log_lines.append(f'== case {case}')
        for method, kw in cfgs:
            res = evaluate(case, A, B, method, kw, M, N, K, exact, absprod)
            sm = summarize(res)
            rows.append(sm)
            for o in res['outputs']:
                out_rows.append(dict(
                    case=case, method=res['method'], variant=res['variant'],
                    delta=res['delta'], block=res['block'], s=res['s'],
                    i=o['i'], j=o['j'], pairs=o['pairs'],
                    err_tol=float(o['err_tol']), bound_tol=float(o['bnd_tol']),
                    cap_ok=o['cap_ok']))
            line = _line(sm)
            log_lines.append(line)
            if verbose:
                print(line)
        log_lines.append('')
    # CSVs
    with open(outdir / f'round2_sweep{tag}.csv', 'w', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=SWEEP_COLS, lineterminator='\n')
        w.writeheader()
        for r in rows:
            w.writerow(r)
    with open(outdir / f'round2_outputs{tag}.csv', 'w', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=OUT_COLS, lineterminator='\n')
        w.writeheader()
        for r in out_rows:
            w.writerow(r)
    (outdir / f'round2_sweep{tag}.log').write_text('\n'.join(log_lines) + '\n')
    return rows, out_rows


def _line(sm):
    name = sm['method']
    if name == 'baseline':
        tag = f's={sm["s"]:2d}'
    elif name == 'kblock':
        tag = f'B={sm["block"]:2d} s={sm["s"]}'
    else:
        tag = f'{sm["variant"]:6s} D={sm["delta"]:2d} s={sm["s"]:2d}'
    return (f'  {name:13s} {tag}: passes={sm["passes"]:5d} cost={sm["cost"]:9.2f} '
            f'err/tol={sm["max_err_tol"]:9.3g} bnd/tol={sm["max_bound_tol"]:9.3g} '
            f'over={sm["over_tol"]:2d}/{sm["n_out"]} bnd_over={sm["bound_over"]:2d} '
            f'pairs(max/avg)={sm["max_pairs"]}/{sm["mean_pairs"]:.1f} '
            f'grpA={sm["groups_A_max"]}/{sm["groups_A_mean"]:.1f} '
            f'spanA={sm["span_A_max"]}/{sm["span_A_mean"]:.1f} '
            f'cap_bad={sm["cap_bad"]}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tile', type=int, default=4, help='M=N=tile')
    ap.add_argument('--k', type=int, default=128)
    ap.add_argument('--seed', type=int, default=SEED)
    ap.add_argument('--outdir', default=str(ROOT / 'docs/fp64_results'))
    ap.add_argument('--quick', action='store_true')
    ap.add_argument('--cases', default=None, help='comma separated subset')
    ap.add_argument('--extended', action='store_true',
                    help='include mantissa-robustness variants (writes *_extended)')
    args = ap.parse_args()
    cases = args.cases.split(',') if args.cases else None
    tag = ''
    if args.extended:
        cases = CASES + EXTRA_CASES
        tag = '_extended'
    rows, _ = run_sweep(args.tile, args.tile, args.k, args.outdir, args.quick,
                        cases, args.seed, verbose=True, tag=tag)
    print(f'\nwrote {len(rows)} sweep rows -> {args.outdir}')


if __name__ == '__main__':
    main()
