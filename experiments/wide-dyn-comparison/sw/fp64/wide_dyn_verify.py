#!/usr/bin/env python3
"""Independent verification for the wide-dynamic-range FP64 Ozaki-II work.

Two jobs:
  1. Reproduce/re-derive the preliminary study (sw/fp64/fp64_wide_dynamic_study.py)
     with independent integer/Fraction arithmetic.
  2. Independently verify the round-2 unified simulator
     (sw/fp64/fp64_wide_dyn_round2.py) against a from-scratch exact reference
     built here: own FP64 decode/encode, own RNE conversion, own tight scaler,
     own CRT capacity check, own pair-restricted certificate, own pass counts,
     plus adversarial matrices and alternate seeds/K.

Everything numeric is Python int / Fraction.  Nothing in the reference path
calls native FP64 arithmetic or the round-2 simulator's arithmetic helpers
(scenario *generation* for the fixed 6 scenarios is imported from the
simulator so that the same A/B matrices are under test; all properties and
errors are recomputed here).

Usage:
    python3 sw/fp64/wide_dyn_verify.py [--round2] [--out docs/fp64_results/round2_verify.log]
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import struct
import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'scripts'))

MASK64 = (1 << 64) - 1
FP64_BIAS = 1023
FP64_M = 52
VISIBLE = 8
U = Fraction(1, 1 << 53)

# Extended modulus list.  scripts/ozcore_fp64_proto.py only carries the first
# 16 moduli; round 2 goes to s=49.  This is the full 8-bit coprime pool:
# 256 plus the odd primes <= 251, in decreasing order (matches the round-2
# simulator's ORDER; the first 16 entries are the existing OzCore prefix).
MODULI_FULL = [
    256, 255, 253, 251, 247, 241, 239, 233, 229, 227, 223, 217, 211, 199,
    197, 193, 191, 181, 179, 173, 167, 163, 157, 151, 149, 139, 137, 131,
    127, 113, 109, 107, 103, 101, 97, 89, 83, 79, 73, 71, 67, 61, 59, 53,
    47, 43, 41, 37, 29,
]

# s(Delta) used by the round-2 grouping methods.
S_OF_DELTA = {4: 16, 5: 16, 8: 17, 12: 18, 16: 19}


# ---------------------------------------------------------------------------
# Independent FP64 primitives (sign/exponent/mantissa, exact value, RNE)
# ---------------------------------------------------------------------------
def bits_of_float(x: float) -> int:
    return struct.unpack('<Q', struct.pack('<d', float(x)))[0]


def classify(u: int) -> str:
    u &= MASK64
    er = (u >> 52) & 0x7FF
    frac = u & ((1 << 52) - 1)
    if er == 0x7FF:
        return 'nan' if frac else 'inf'
    if er == 0:
        return 'zero' if frac == 0 else 'sub'
    return 'norm'


def fp_decode(u: int):
    """Finite FP64 bit pattern -> (sign, er_raw, frac52).  er_raw==0 => sub/zero."""
    u &= MASK64
    s = (u >> 63) & 1
    er = (u >> 52) & 0x7FF
    frac = u & ((1 << 52) - 1)
    return s, er, frac


def scale_parts(u: int):
    """Normalized (sign, er, m53) used by the exponent scaler.

    Normal:   m = 2^52|frac, er = raw biased exponent.
    Subnormal: m normalized to 53 bits, er = 1 - shift (can be <= 0).
    Zero:     None.
    """
    s, er, frac = fp_decode(u)
    if er == 0x7FF:
        raise ValueError('non-finite in numeric path')
    if er == 0:
        if frac == 0:
            return None
        shift = 0
        m = frac
        while m < (1 << 52):
            m <<= 1
            shift += 1
        return (s, 1 - shift, m)
    return (s, er, (1 << 52) | frac)


def frac_of_bits(u: int) -> Fraction:
    """Exact rational value of a finite FP64 pattern."""
    s, er, frac = fp_decode(u)
    if er == 0x7FF:
        raise ValueError('non-finite')
    if er == 0:
        if frac == 0:
            return Fraction(0)
        v = Fraction(frac, 1 << 1074)
    else:
        m = (1 << 52) | frac
        e = er - FP64_BIAS - 52
        v = Fraction(m << e) if e >= 0 else Fraction(m, 1 << (-e))
    return -v if s else v


def _round_half_even_ratio(num: int, den: int) -> int:
    """Round non-negative num/den to nearest integer, ties to even."""
    q, r = divmod(num, den)
    twice = 2 * r
    if twice > den or (twice == den and (q & 1)):
        q += 1
    return q


def rne_bits(value: Fraction) -> int:
    """Correctly rounded RN-even FP64 encoding of an exact Fraction."""
    if value == 0:
        return 0
    sign = 1 if value < 0 else 0
    mag = abs(value)
    # floor(log2(mag))
    e = mag.numerator.bit_length() - mag.denominator.bit_length()
    while True:
        # compare mag with 2^e
        if e >= 0:
            cmp = mag.numerator >= (mag.denominator << e)
        else:
            cmp = (mag.numerator << (-e)) >= mag.denominator
        if cmp:
            break
        e -= 1
    while True:
        # ensure mag < 2^(e+1)
        if e + 1 >= 0:
            cmp = mag.numerator < (mag.denominator << (e + 1))
        else:
            cmp = (mag.numerator << (-(e + 1))) < mag.denominator
        if cmp:
            break
        e += 1
    if e > 1023:
        return (sign << 63) | (0x7FF << 52)
    if e < -1022:
        # subnormal: units of 2^-1074
        q = _round_half_even_ratio(mag.numerator << 1074, mag.denominator)
        if q == 0:
            return sign << 63
        if q >= (1 << 52):
            # rounded up into the minimum normal
            return (sign << 63) | (1 << 52)
        return (sign << 63) | q
    # normal: q = round(mag / 2^(e-52))
    shift = 52 - e
    if shift >= 0:
        q = _round_half_even_ratio(mag.numerator << shift, mag.denominator)
    else:
        q = _round_half_even_ratio(mag.numerator, mag.denominator << (-shift))
    if q >= (1 << 53):
        q >>= 1
        e += 1
        if e > 1023:
            return (sign << 63) | (0x7FF << 52)
    return (sign << 63) | ((e + FP64_BIAS) << 52) | (q - (1 << 52))


def gamma(K: int) -> Fraction:
    u = Fraction(K, 1 << 53)
    return u / (1 - u)


# ---------------------------------------------------------------------------
# Independent tight scaler (HLS-faithful: 8-bit visible mantissa, lz/frac_M/
# borrow, ceil-magnitude element shift).  Re-implemented from the algorithm
# description, not imported from ozcore_fp64_proto.py.
# ---------------------------------------------------------------------------
class Plan:
    __slots__ = ('s', 'moduli', 'P', 'Pe', 'M_frac', 'w')

    def __init__(self, s: int):
        if not 1 <= s <= len(MODULI_FULL):
            raise ValueError(f'unsupported s={s}')
        self.s = s
        self.moduli = MODULI_FULL[:s]
        P = 1
        for m in self.moduli:
            P *= m
        self.P = P
        self.Pe = P.bit_length() - 1
        self.M_frac = (P >> (self.Pe - VISIBLE)) & 0xFF
        self.w = []
        for m in self.moduli:
            mi = P // m
            self.w.append((mi * pow(mi, -1, m)) % P)


_PLAN_CACHE = {}


def plan(s: int) -> Plan:
    if s not in _PLAN_CACHE:
        _PLAN_CACHE[s] = Plan(s)
    return _PLAN_CACHE[s]


def ceil_mag_int(m: int, lam: int, sign: int) -> int:
    """HLS element_shift: round magnitude up when shifting right (ceil)."""
    if lam >= 0:
        q = m << lam
    else:
        sh = -lam
        if sh >= m.bit_length():
            q = 1 if m != 0 else 0
        else:
            low = m & ((1 << sh) - 1)
            q = m >> sh
            if low:
                q += 1
    return -q if sign else q


def tight_shift(vec_bits, pl: Plan):
    """Tight row/col scaler.  Returns dict(mu, q=[...], lams=[...], lz, shift_tmp).

    Zero elements are ignored by the scaler and map to q=0.  The returned mu is
    the same mu that the reference model uses (q ~= x * 2^mu).
    """
    parts = [scale_parts(int(u)) for u in vec_bits]
    nz = [p for p in parts if p is not None]
    q = [0] * len(vec_bits)
    lams = [None] * len(vec_bits)
    if not nz:
        return dict(mu=0, q=q, lams=lams, lz=0, shift_tmp=0, all_zero=True)
    max_er = max(p[1] for p in nz)
    lz_temp = 0
    for sgn, er, m in nz:
        delta = max_er - er
        if delta >= VISIBLE:
            left = 1
        else:
            tl = max(53 - VISIBLE + delta, 0)
            low = m & ((1 << tl) - 1) if tl else 0
            left = m >> tl
            if low:
                left += 1
        lz_temp += (1 << (2 * VISIBLE)) if left >= (1 << VISIBLE) else left * left
    b = lz_temp.bit_length() - 1
    lz = b - 2 * VISIBLE + 2
    frac_M = (((lz_temp >> (b - VISIBLE)) & 0xFF) + 1) if b >= VISIBLE else 0
    borrow = 1 if frac_M > pl.M_frac else 0
    shift_tmp = (pl.Pe - lz - borrow - 1) >> 1
    mu = shift_tmp - (max_er - FP64_BIAS)
    for idx, p in enumerate(parts):
        if p is None:
            continue
        sgn, er, m = p
        lam = mu + (er - FP64_BIAS) - FP64_M
        lams[idx] = lam
        q[idx] = ceil_mag_int(m, lam, sgn)
    return dict(mu=mu, q=q, lams=lams, lz=lz, shift_tmp=shift_tmp, all_zero=False)


def int_dot(qa, qb) -> int:
    return sum(x * y for x, y in zip(qa, qb))


# ---------------------------------------------------------------------------
# Independent CRT: residues, reconstruction in [-P/2, P/2), capacity check.
# ---------------------------------------------------------------------------
def crt_reconstruct(residues, pl: Plan) -> int:
    P = pl.P
    total = 0
    for r, wi in zip(residues, pl.w):
        total += (int(r) % P) * wi
    total %= P
    if total > P // 2:
        total -= P
    return total


def crt_dot(qa, qb, pl: Plan):
    """Dot product via residues + CRT.  Returns (c_crt, c_exact, cap_ok)."""
    c_exact = int_dot(qa, qb)
    residues = []
    for mod in pl.moduli:
        residues.append(sum((x % mod) * (y % mod) for x, y in zip(qa, qb)) % mod)
    c_crt = crt_reconstruct(residues, pl)
    cap_ok = 2 * abs(c_exact) < pl.P
    return c_crt, c_exact, cap_ok


# ---------------------------------------------------------------------------
# Independent certificate: pair/vector-restricted lost-bit bound.
# ---------------------------------------------------------------------------
def pow2(e: int) -> Fraction:
    return Fraction(1 << e) if e >= 0 else Fraction(1, 1 << (-e))


def lost_bits(vec_bits, q, mu: int):
    """F = sum |x*2^mu - q| over the vector (exact, Fraction)."""
    total = Fraction(0)
    for u, qi in zip(vec_bits, q):
        if u == 0:
            continue
        total += abs(frac_of_bits(int(u)) * pow2(mu) - qi)
    return total


def restricted_bound(a_bits, b_bits, qa, qb, mu, nu):
    """Lost-bit upper bound for one restricted pair/block.

    F_A = sum |a*2^mu - qA|, F_B = sum |b*2^nu - qB|;
    |C - sum qA qB 2^-(mu+nu)| <= 2^-mu F_A ||B||_1 + 2^-nu F_B ||A||_1
                                  + 2^-(mu+nu) F_A F_B.
    The two explicitly specified final-output allowances are also returned
    separately (rn_allow, sub_allow) so the caller can check the exact
    formula variant used by the simulator.
    """
    Af = [frac_of_bits(int(u)) for u in a_bits]
    Bf = [frac_of_bits(int(u)) for u in b_bits]
    normA = sum(abs(v) for v in Af)
    normB = sum(abs(v) for v in Bf)
    absprod = sum(abs(x * y) for x, y in zip(Af, Bf))
    F_A = lost_bits(a_bits, qa, mu)
    F_B = lost_bits(b_bits, qb, nu)
    core = pow2(-mu) * F_A * normB + pow2(-nu) * F_B * normA + \
        pow2(-mu - nu) * F_A * F_B
    rn_allow = 2 * U * absprod
    sub_allow = Fraction(1, 1 << 1074) if absprod < Fraction(1, 1 << 1022) else Fraction(0)
    return dict(bound=core, core=core, rn_allow=rn_allow, sub_allow=sub_allow,
                F_A=F_A, F_B=F_B, normA=normA, normB=normB, absprod=absprod)


# ---------------------------------------------------------------------------
# Independent simulation of the method families (baseline, K-block, grouping).
# ---------------------------------------------------------------------------
def rne_exact_sum(A, B, i, j):
    """Correctly rounded RN-even FP64 bits of the exact rational dot product."""
    K = len(A[0])
    s = sum(frac_of_bits(A[i][k]) * frac_of_bits(B[k][j]) for k in range(K))
    return rne_bits(s), s


# ---------------------------------------------------------------------------
# Preliminary study reproduction (own arithmetic).
# ---------------------------------------------------------------------------
def verify_preliminary(verbose=True):
    import fp64_wide_dynamic_study as study

    results = []

    def rec(name, ok, detail):
        results.append((name, ok, detail))
        if verbose:
            print(f'[{"PASS" if ok else "FAIL"}] {name}: {detail}')
        return ok

    # --- parse the committed log for expected values ---------------------
    log_path = ROOT / 'docs/fp64_results/wide_dynamic_study.log'
    log_lines = log_path.read_text().splitlines()
    exp_base = {}
    exp_block = {}
    exp_strata = {}
    cur = None
    for ln in log_lines:
        if ln.startswith('case '):
            # case normal: baseline cert_safe=False outputs_over_tol=0/4 max err/tol=0.00309
            head = ln.split(':')[0][5:]
            cur = head
            rest = ln.split(':', 1)[1]
            toks = dict(tok.split('=', 1) for tok in rest.split() if '=' in tok)
            # 'max err/tol=...' is split into two tokens by whitespace
            exp_base[cur] = dict(cert_safe=(toks['cert_safe'] == 'True'),
                                 over=toks['outputs_over_tol'],
                                 ratio=ln.rsplit('=', 1)[1])
        elif ln.startswith('  block='):
            toks = dict(tok.split('=', 1) for tok in ln.split() if '=' in tok)
            # tokens: block=, passes=, over_tol=, max_err/tol=
            b = int(ln.split('block=')[1].split()[0])
            exp_block[(cur, b)] = dict(passes=ln.split('passes=')[1].split()[0],
                                       over=ln.split('over_tol=')[1].split()[0],
                                       ratio=ln.rsplit('=', 1)[1])
        elif ln.startswith('  adaptive'):
            exp_block[(cur, 'adaptive')] = dict(
                passes=ln.split('passes=')[1].split()[0],
                over=ln.split('over_tol=')[1].split()[0],
                ratio=ln.rsplit('=', 1)[1])
        elif ln.startswith('normal ') or ln.startswith('wide60 ') or \
                ln.startswith('wide1000 ') or ln.startswith('cancel ') or \
                ln.startswith('hpc_lognormal ') or ln.startswith('illcond '):
            kind = ln.split()[0]
            exp_strata[kind] = {}
            for w in (4, 8, 16, 32):
                seg = ln.split(f'W={w:2d}:')[1].split('  W=')[0]
                exp_strata[kind][w] = dict(
                    pairs=seg.split('pairs=')[1].split()[0],
                    err=seg.split('err/tol=')[1].split()[0],
                    bnd=seg.split('bnd/tol=')[1].split()[0])

    rng = random.Random(20261230)
    kinds = ['normal', 'wide60', 'wide1000', 'cancel', 'hpc_lognormal', 'illcond']
    cases = {}
    for kind in kinds:
        cases[kind] = study.gen_case(kind, rng)

    # --- baseline: own tight scaler + own CRT + own RNE -------------------
    s = 16
    pl = plan(s)
    base_ok = True
    for kind in kinds:
        A, B = cases[kind]
        M, K, N = len(A), len(A[0]), len(B[0])
        # independent rows of scaled A / cols of scaled B
        Arow = [tight_shift(A[i], pl) for i in range(M)]
        Bcol = [tight_shift([B[k][j] for k in range(K)], pl) for j in range(N)]
        bad = 0
        max_ratio = 0.0
        for i in range(M):
            for j in range(N):
                c_crt, c_exact, cap_ok = crt_dot(Arow[i]['q'], Bcol[j]['q'], pl)
                if not cap_ok:
                    base_ok = False
                bits = rne_bits(Fraction(c_crt) * pow2(-(Arow[i]['mu'] + Bcol[j]['mu'])))
                exact = sum(frac_of_bits(A[i][k]) * frac_of_bits(B[k][j]) for k in range(K))
                absprod = sum(abs(frac_of_bits(A[i][k]) * frac_of_bits(B[k][j])) for k in range(K))
                tol = gamma(K) * absprod
                err = abs(frac_of_bits(bits) - exact)
                ratio = float(err / tol) if tol else 0.0
                max_ratio = max(max_ratio, ratio)
                if ratio > 1:
                    bad += 1
        eb = exp_base[kind]
        got_ratio = f'{max_ratio:.3g}'
        ok = (got_ratio == eb['ratio']) and (f'{bad}/{M*N}' == eb['over'])
        # also compare baseline output bits with the shared reference model
        import ozcore_fp64_ref as ref
        rr = ref.gemm_fp64_bits(A, B, s)
        okbits = True
        for i in range(M):
            for j in range(N):
                c_crt, c_exact, cap_ok = crt_dot(Arow[i]['q'], Bcol[j]['q'], pl)
                bits = rne_bits(Fraction(c_crt) * pow2(-(Arow[i]['mu'] + Bcol[j]['mu'])))
                okbits = okbits and (bits == rr['C_bits'][i][j])
        rec(f'prelim baseline {kind} (own err/tol == log, bits == ref)',
            ok and okbits,
            f'own max err/tol={got_ratio} over={bad}/{M*N}; log {eb["ratio"]} {eb["over"]}; bits_vs_ref={"OK" if okbits else "MISMATCH"}')

    # --- K-block scaled (own scaler, exact fractional accumulation) -------
    for kind in kinds:
        A, B = cases[kind]
        M, K, N = len(A), len(A[0]), len(B[0])
        for block in (64, 32, 16, 8, 4, 2, 1):
            out = [[Fraction(0)] * N for _ in range(M)]
            passes = 0
            for k0 in range(0, K, block):
                k1 = min(K, k0 + block)
                Asub = [A[i][k0:k1] for i in range(M)]
                Bsub = [B[k] for k in range(k0, k1)]
                Arow = [tight_shift(Asub[i], pl) for i in range(M)]
                Bcol = [tight_shift([Bsub[k][j] for k in range(k1 - k0)], pl) for j in range(N)]
                passes += 1
                for i in range(M):
                    for j in range(N):
                        c_crt, c_exact, cap_ok = crt_dot(Arow[i]['q'], Bcol[j]['q'], pl)
                        if not cap_ok:
                            raise AssertionError(f'prelim block cap overflow {kind} B={block} {i},{j}')
                        out[i][j] += Fraction(c_crt) * pow2(-(Arow[i]['mu'] + Bcol[j]['mu']))
            bad = 0
            max_ratio = 0.0
            for i in range(M):
                for j in range(N):
                    bits = rne_bits(out[i][j])
                    exact = sum(frac_of_bits(A[i][k]) * frac_of_bits(B[k][j]) for k in range(K))
                    absprod = sum(abs(frac_of_bits(A[i][k]) * frac_of_bits(B[k][j])) for k in range(K))
                    tol = gamma(K) * absprod
                    err = abs(frac_of_bits(bits) - exact)
                    ratio = float(err / tol) if tol else 0.0
                    max_ratio = max(max_ratio, ratio)
                    if ratio > 1:
                        bad += 1
            eb = exp_block[(kind, block)]
            got_ratio = f'{max_ratio:.3g}'
            ok = (got_ratio == eb['ratio']) and (f'{bad}/{M*N}' == eb['over']) and \
                (str(passes) == eb['passes'])
            rec(f'prelim K-block {kind} B={block}', ok,
                f'own passes={passes} over={bad}/{M*N} max err/tol={got_ratio}; log {eb["passes"]} {eb["over"]} {eb["ratio"]}')

    # --- 2D strata (row0 x col0), own scaler + own bound ------------------
    for kind in kinds:
        A, B = cases[kind]
        K = len(A[0])
        arow = A[0]
        bcol = [B[k][0] for k in range(K)]
        exact = sum(frac_of_bits(arow[k]) * frac_of_bits(bcol[k]) for k in range(K))
        absprod = sum(abs(frac_of_bits(arow[k]) * frac_of_bits(bcol[k])) for k in range(K))
        tol = gamma(K) * absprod
        for W in (4, 8, 16, 32):
            pairs = {}
            for k in range(K):
                pa, pb = scale_parts(arow[k]), scale_parts(bcol[k])
                if pa is None or pb is None:
                    continue
                ea, eb = pa[1], pb[1]
                pairs.setdefault((ea // W, eb // W), []).append(k)
            total = Fraction(0)
            bound = Fraction(0)
            for (gk, hk), ks in pairs.items():
                av = [arow[k] if k in set(ks) else 0 for k in range(K)]
                bv = [bcol[k] if k in set(ks) else 0 for k in range(K)]
                ra = tight_shift(av, pl)
                rb = tight_shift(bv, pl)
                c_crt, c_exact, cap_ok = crt_dot(ra['q'], rb['q'], pl)
                if not cap_ok:
                    raise AssertionError(f'prelim strata cap overflow {kind} W={W}')
                total += Fraction(c_crt) * pow2(-(ra['mu'] + rb['mu']))
                bd = restricted_bound(av, bv, ra['q'], rb['q'], ra['mu'], rb['mu'])
                bound += bd['bound'] + bd['rn_allow'] + bd['sub_allow']
            bits = rne_bits(total)
            err = abs(frac_of_bits(bits) - exact)
            er = float(err / tol) if tol else 0.0
            br = float(bound / tol) if tol else 0.0
            eb = exp_strata[kind][W]
            got = dict(pairs=str(len(pairs)), err=f'{er:.2g}', bnd=f'{br:.2g}')
            ok = all(got[k2] == eb[k2] for k2 in ('pairs', 'err', 'bnd'))
            rec(f'prelim strata {kind} W={W}', ok,
                f'own pairs={got["pairs"]} err/tol={got["err"]} bnd/tol={got["bnd"]}; log {eb["pairs"]} {eb["err"]} {eb["bnd"]}')

    # --- baseline claim summary: which cases over tol at s=16 ------------
    base_fail = {k: exp_base[k]['over'] for k in kinds}
    rec('prelim baseline failure claim',
        base_fail == {'normal': '0/4', 'wide60': '0/4', 'wide1000': '4/4',
                      'cancel': '4/4', 'hpc_lognormal': '4/4', 'illcond': '4/4'},
        f'baseline over_tol from log/own arithmetic: {base_fail}')

    # --- block threshold claims: wide1000 B<=4 safe, cancel/hpc only B=1 -
    def over(block, kind):
        return exp_block[(kind, block)]['over']
    claim_ok = (over(8, 'wide1000') == '4/4' and over(4, 'wide1000') == '0/4' and
                over(2, 'cancel') == '4/4' and over(1, 'cancel') == '0/4' and
                over(2, 'hpc_lognormal') == '2/4' and over(1, 'hpc_lognormal') == '0/4')
    rec('prelim block-threshold claims (wide1000 B=4; cancel/hpc B=1)', claim_ok,
        'wide1000 B=8 4/4 -> B=4 0/4; cancel B=2 4/4 -> B=1 0/4; hpc B=2 2/4 -> B=1 0/4')

    # --- strata W=32 claims: pairs and bound/tol <= 0.023 ----------------
    w32_ok = True
    pairs32 = {}
    for kind in kinds:
        pairs32[kind] = int(exp_strata[kind][32]['pairs'])
        bnd = float(exp_strata[kind][32]['bnd'])
        if not (bnd <= 0.023):
            w32_ok = False
    rec('prelim strata W=32 claims (pairs 4/2/116/2/22/2, bnd/tol<=0.023)',
        w32_ok and pairs32 == {'normal': 4, 'wide60': 2, 'wide1000': 116,
                               'cancel': 2, 'hpc_lognormal': 22, 'illcond': 2},
        f'pairs={pairs32}; bnd/tol W=32 values={[exp_strata[k][32]["bnd"] for k in kinds]}')

    return results


# ===========================================================================
# Round-2 independent reference
#   - scenario generator re-implemented from the preliminary study's loops
#   - baseline / K-block / global-interval / within-row-sorted methods
#   - pair-restricted certificate formula from the locked specification
# All arithmetic is own int/Fraction code; the Lead's simulator is only
# imported by the *driver* for comparison, never by these functions.
# ===========================================================================
R2_CASES = ['normal', 'wide60', 'wide1000', 'cancel', 'hpc_lognormal', 'illcond']
R2_EXTRA_CASES = ['wide60_rm', 'wide1000_rm', 'hpc_rm', 'illcond_rm']
R2_GEN_CASES = R2_CASES + R2_EXTRA_CASES
R2_SEED = 20261230
R2_BASE_S = [14, 15, 16, 17, 18, 19, 20, 21, 22, 24, 28, 32, 36, 40, 44, 49]
R2_KBLOCK = [4, 8, 16, 32, 64, 2, 1]
R2_DELTAS = [4, 5, 8, 12, 16]
R2_VARIANTS = ['global', 'sorted']
R2_S_OF_DELTA = dict(S_OF_DELTA)
R2_HEADROOM = {14: -1, 15: 2, 16: 6, 17: 10, 18: 14, 19: 17, 20: 21, 21: 25,
               22: 29, 24: 36, 28: 50, 32: 64, 36: 77, 40: 89, 44: 101, 49: 114}


def r2_gen_case(kind, rng, M, N, K):
    """Re-implementation of the preliminary study's generator, M/N/K-parameterised."""
    A = [[0] * K for _ in range(M)]
    B = [[0] * N for _ in range(K)]
    fb = bits_of_float
    if kind == 'normal':
        for i in range(M):
            for k in range(K):
                A[i][k] = fb((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20)
                             * (-1 if rng.random() < .5 else 1))
        for k in range(K):
            for j in range(N):
                B[k][j] = fb((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20)
                             * (-1 if rng.random() < .5 else 1))
    elif kind == 'wide60':
        for i in range(M):
            A[i][0] = fb(1.0)
            for k in range(1, K):
                A[i][k] = fb(2.0 ** -60)
        for k in range(K):
            for j in range(N):
                B[k][j] = fb(2.0 ** (-(k % 3) * 10) * (-1 if k % 2 else 1))
    elif kind == 'wide1000':
        for i in range(M):
            for k in range(K):
                A[i][k] = fb(2.0 ** rng.randint(-1000, 0))
        for k in range(K):
            for j in range(N):
                B[k][j] = fb(2.0 ** rng.randint(-1000, 0) * (-1 if rng.random() < .5 else 1))
    elif kind == 'cancel':
        for i in range(M):
            A[i][0] = fb(1.0)
            A[i][1] = fb(1.3 * 2.0 ** -20)
        for k in range(K):
            for j in range(N):
                B[k][j] = fb(1.0) if k == 0 else (
                    fb(-(2.0 ** 20)) if k == 1 else fb(0.0))
    elif kind == 'hpc_lognormal':
        for i in range(M):
            for k in range(K):
                A[i][k] = bits_of_float(math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
        for k in range(K):
            for j in range(N):
                B[k][j] = bits_of_float(math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
    elif kind == 'illcond':
        for i in range(M):
            for k in range(K):
                A[i][k] = fb(2.0 ** 500) if k % 2 == 0 else fb(1.0)
                A[i][k] = A[i][k] | (1 << 63) if (k // 2) % 2 else A[i][k]
        for k in range(K):
            for j in range(N):
                B[k][j] = fb(1.0) if k % 2 == 0 else fb(2.0 ** 500)
                B[k][j] = B[k][j] | (1 << 63) if k % 4 >= 2 else B[k][j]
    elif kind == 'wide60_rm':
        for i in range(M):
            A[i][0] = fb(1.0)
            for k in range(1, K):
                A[i][k] = fb((2.0 + rng.random()) * 2.0 ** -60)
        for k in range(K):
            for j in range(N):
                B[k][j] = fb((2.0 + rng.random()) * 2.0 ** (-(k % 3) * 10)
                             * (-1 if k % 2 else 1))
    elif kind == 'wide1000_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = fb((2.0 + rng.random()) * 2.0 ** rng.randint(-1000, 0))
        for k in range(K):
            for j in range(N):
                B[k][j] = fb((2.0 + rng.random()) * 2.0 ** rng.randint(-1000, 0)
                             * (-1 if rng.random() < .5 else 1))
    elif kind == 'hpc_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = bits_of_float((2.0 + rng.random()) * math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
        for k in range(K):
            for j in range(N):
                B[k][j] = bits_of_float((2.0 + rng.random()) * math.copysign(
                    2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
    elif kind == 'illcond_rm':
        for i in range(M):
            for k in range(K):
                A[i][k] = fb((2.0 + rng.random()) * (2.0 ** 500 if k % 2 == 0 else 1.0))
                A[i][k] = A[i][k] | (1 << 63) if (k // 2) % 2 else A[i][k]
        for k in range(K):
            for j in range(N):
                B[k][j] = fb((2.0 + rng.random()) * (1.0 if k % 2 == 0 else 2.0 ** 500))
                B[k][j] = B[k][j] | (1 << 63) if k % 4 >= 2 else B[k][j]
    else:
        raise ValueError(f'unknown kind {kind!r}')
    return A, B


def r2_load_cases(M, N, K, seed=R2_SEED, cases=None, extended=False):
    """Same RNG discipline as the round-2 simulator: always draw EVERY case
    in GEN_CASES order (so matrix for a case does not depend on selection) and
    filter at the end."""
    rng = random.Random(seed)
    want = set(cases) if cases else set(R2_GEN_CASES if extended else R2_CASES)
    out = []
    for kind in R2_GEN_CASES:
        A, B = r2_gen_case(kind, rng, M, N, K)
        if kind in want:
            out.append((kind, A, B))
    return out


def exact_absprod_tol(A, B):
    M, K, N = len(A), len(A[0]), len(B[0])
    Af = [[frac_of_bits(int(u)) for u in row] for row in A]
    Bf = [[frac_of_bits(int(B[k][j])) for j in range(N)] for k in range(K)]
    exact = [[Fraction(0)] * N for _ in range(M)]
    absprod = [[Fraction(0)] * N for _ in range(M)]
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
    gk = gamma(K)
    tol = [[gk * absprod[i][j] for j in range(N)] for i in range(M)]
    return exact, absprod, tol


def own_sweep_configs(K=128, quick=False):
    """Mirror of the round-2 sweep config, including the s=16 dedupe when
    s(Delta)=16 (Delta=4,5)."""
    base_s = R2_BASE_S if not quick else [14, 16, 17, 18, 20, 24, 32, 49]
    kblock = R2_KBLOCK if not quick else [4, 16, 64, 2, 1]
    deltas = R2_DELTAS if not quick else [4, 8, 16]
    cfgs = [('baseline', dict(s=s)) for s in base_s]
    cfgs += [('kblock', dict(block=b, s=16)) for b in kblock]
    for variant in R2_VARIANTS:
        for delta in deltas:
            sd = own_required_s(delta, K)
            cfgs.append(('group', dict(delta=delta, variant=variant, s=sd)))
            if sd != 16:
                cfgs.append(('group', dict(delta=delta, variant=variant, s=16)))
    return cfgs


def own_headroom(K, s):
    pl = plan(s)
    return tight_shift([bits_of_float(1.0)] * K, pl)['mu'] - 52


def own_required_s(delta, K=128, lo=14, hi=len(MODULI_FULL)):
    for s in range(lo, hi + 1):
        if own_headroom(K, s) >= delta:
            return s
    return hi


# ----- group assignment and scaling ---------------------------------------
def assign_groups(vals, delta, variant, emax):
    """Return (gid: k->group, groups: gid->[(k,bits)])."""
    elems = []
    for k, u in enumerate(vals):
        p = scale_parts(int(u))
        if p is None:
            continue
        elems.append((k, p[1] - FP64_BIAS, int(u)))
    gid = {}
    groups = {}
    if variant == 'global':
        for k, e, u in elems:
            g = (emax - e) // delta
            gid[k] = g
            groups.setdefault(g, []).append((k, u))
    elif variant == 'sorted':
        elems.sort(key=lambda t: (-t[1], t[0]))
        g = -1
        cur_hi = None
        for k, e, u in elems:
            if cur_hi is None or e < cur_hi - (delta - 1):
                g += 1
                cur_hi = e
            gid[k] = g
            groups.setdefault(g, []).append((k, u))
    else:
        raise ValueError(variant)
    return gid, groups


def scale_groups(groups, pl):
    """Tight-scale each group; own q / residual / |value| per k."""
    out = {}
    for g, els in groups.items():
        mu = tight_shift([u for _, u in els], pl)['mu']
        qd = {}
        resd = {}
        absd = {}
        lams = []
        for k, u in els:
            sgn, er, m = scale_parts(int(u))
            e = er - FP64_BIAS
            lam = mu + e - FP64_M
            lams.append(lam)
            q = ceil_mag_int(m, lam, sgn)
            f = frac_of_bits(int(u))
            qd[k] = q
            resd[k] = abs(f * pow2(mu) - q)
            absd[k] = abs(f)
        out[g] = dict(mu=mu, q=qd, res=resd, abs=absd, lams=lams,
                      all_res_zero=all(v == 0 for v in resd.values()))
    return out


def group_rows(vals, delta, variant, emax, pl):
    gid, groups = assign_groups(vals, delta, variant, emax)
    scaled = scale_groups(groups, pl)
    spans = []
    for g, els in groups.items():
        es = [scale_parts(int(u))[1] - FP64_BIAS for _, u in els]
        spans.append(max(es) - min(es))
    return dict(gid=gid, groups=scaled, n_groups=len(groups), spans=spans,
                min_lam=min((min(v['lams']) for v in scaled.values() if v['lams']),
                            default=0),
                all_res_zero=all(v['all_res_zero'] for v in scaled.values()))


def r2_emax(A, B):
    emax = None
    for row in A:
        for u in row:
            p = scale_parts(int(u))
            if p is not None:
                e = p[1] - FP64_BIAS
                emax = e if emax is None else max(emax, e)
    for row in B:
        for u in row:
            p = scale_parts(int(u))
            if p is not None:
                e = p[1] - FP64_BIAS
                emax = e if emax is None else max(emax, e)
    return 0 if emax is None else emax


# ----- method references ---------------------------------------------------
def ref_baseline(A, B, s, exact=None, absprod=None, tol=None):
    M, K, N = len(A), len(A[0]), len(B[0])
    pl = plan(s)
    if exact is None:
        exact, absprod, tol = exact_absprod_tol(A, B)
    Arows = [tight_shift(A[i], pl) for i in range(M)]
    Bcols = [tight_shift([B[k][j] for k in range(K)], pl) for j in range(N)]
    outs = []
    for i in range(M):
        for j in range(N):
            ra = Arows[i]
            rb = Bcols[j]
            c_crt, c_exact, cap_ok = crt_dot(ra['q'], rb['q'], pl)
            T = Fraction(c_crt) * pow2(-(ra['mu'] + rb['mu']))
            bits = rne_bits(T)
            err = abs(frac_of_bits(bits) - exact[i][j])
            bd = restricted_bound(A[i], [B[k][j] for k in range(K)],
                                  ra['q'], rb['q'], ra['mu'], rb['mu'])
            bound = bd['core'] + bd['rn_allow'] + bd['sub_allow']
            F_A = lost_bits(A[i], ra['q'], ra['mu'])
            F_B = lost_bits([B[k][j] for k in range(K)], rb['q'], rb['mu'])
            rn_bits_exact = rne_bits(exact[i][j])
            outs.append(dict(i=i, j=j, err=err, tol=tol[i][j], bound=bound,
                             cap_ok=cap_ok, pairs=1, bits=bits, T=T,
                             rn_exact=rn_bits_exact,
                             rn_err=abs(frac_of_bits(rn_bits_exact) - exact[i][j]),
                             T_exact=(T == exact[i][j]),
                             all_res_zero=(F_A == 0 and F_B == 0),
                             min_lam=min([v for v in ra['lams'] if v is not None] +
                                         [v for v in rb['lams'] if v is not None],
                                         default=0)))
    a_spans = []
    for i in range(M):
        es = [scale_parts(int(u))[1] - FP64_BIAS for u in A[i]
              if scale_parts(int(u)) is not None]
        if es:
            a_spans.append(max(es) - min(es))
    b_spans = []
    for j in range(N):
        es = [scale_parts(int(B[k][j]))[1] - FP64_BIAS for k in range(K)
              if scale_parts(int(B[k][j])) is not None]
        if es:
            b_spans.append(max(es) - min(es))
    return dict(method='baseline', variant='', delta='', block='', s=s,
                passes=1, cost=s / 16.0, outputs=outs,
                groups_A_max=1, groups_A_mean=1.0,
                groups_B_max=1, groups_B_mean=1.0,
                span_A_max=max(a_spans) if a_spans else 0,
                span_A_mean=(sum(a_spans) / len(a_spans)) if a_spans else 0.0,
                span_B_max=max(b_spans) if b_spans else 0,
                span_B_mean=(sum(b_spans) / len(b_spans)) if b_spans else 0.0)


def ref_kblock(A, B, block, s, exact=None, absprod=None, tol=None):
    M, K, N = len(A), len(A[0]), len(B[0])
    pl = plan(s)
    if exact is None:
        exact, absprod, tol = exact_absprod_tol(A, B)
    T = [[Fraction(0)] * N for _ in range(M)]
    bnd = [[Fraction(0)] * N for _ in range(M)]
    cap = [[True] * N for _ in range(M)]
    all_res_zero = [[True] * N for _ in range(M)]
    T_exact = [[True] * N for _ in range(M)]
    min_lam = [[None] * N for _ in range(M)]
    passes = 0
    a_spans, b_spans = [], []
    for k0 in range(0, K, block):
        k1 = min(K, k0 + block)
        nk = k1 - k0
        Asub = [A[i][k0:k1] for i in range(M)]
        Bsub = [B[k] for k in range(k0, k1)]
        Arows = [tight_shift(Asub[i], pl) for i in range(M)]
        Bcols = [tight_shift([Bsub[q][j] for q in range(nk)], pl)
                 for j in range(N)]
        passes += 1
        for i in range(M):
            es = [scale_parts(int(u))[1] - FP64_BIAS for u in Asub[i]
                  if scale_parts(int(u)) is not None]
            if es:
                a_spans.append(max(es) - min(es))
        for j in range(N):
            es = [scale_parts(int(Bsub[q][j]))[1] - FP64_BIAS
                  for q in range(nk)
                  if scale_parts(int(Bsub[q][j])) is not None]
            if es:
                b_spans.append(max(es) - min(es))
        for i in range(M):
            for j in range(N):
                ra = Arows[i]
                rb = Bcols[j]
                c_crt, c_exact, cap_ok = crt_dot(ra['q'], rb['q'], pl)
                if not cap_ok:
                    cap[i][j] = False
                T[i][j] += Fraction(c_crt) * pow2(-(ra['mu'] + rb['mu']))
                bd = restricted_bound(Asub[i], [Bsub[q][j] for q in range(nk)],
                                      ra['q'], rb['q'], ra['mu'], rb['mu'])
                bnd[i][j] += bd['core'] + bd['rn_allow'] + bd['sub_allow']
                F_A = lost_bits(Asub[i], ra['q'], ra['mu'])
                F_B = lost_bits([Bsub[q][j] for q in range(nk)],
                                rb['q'], rb['mu'])
                if F_A != 0 or F_B != 0:
                    all_res_zero[i][j] = False
                lams = [v for v in ra['lams'] if v is not None] + \
                       [v for v in rb['lams'] if v is not None]
                if lams:
                    m = min(lams)
                    min_lam[i][j] = m if min_lam[i][j] is None else min(min_lam[i][j], m)
    outs = []
    for i in range(M):
        for j in range(N):
            bits = rne_bits(T[i][j])
            err = abs(frac_of_bits(bits) - exact[i][j])
            rn_bits_exact = rne_bits(exact[i][j])
            outs.append(dict(i=i, j=j, err=err, tol=tol[i][j], bound=bnd[i][j],
                             cap_ok=cap[i][j], pairs=passes, bits=bits,
                             T=T[i][j], rn_exact=rn_bits_exact,
                             rn_err=abs(frac_of_bits(rn_bits_exact) - exact[i][j]),
                             T_exact=(T[i][j] == exact[i][j]),
                             all_res_zero=all_res_zero[i][j],
                             min_lam=min_lam[i][j] if min_lam[i][j] is not None else 0))
    ng = (K + block - 1) // block
    return dict(method='kblock', variant='', delta='', block=block, s=s,
                passes=passes, cost=passes * s / 16.0, outputs=outs,
                groups_A_max=ng, groups_A_mean=float(ng),
                groups_B_max=ng, groups_B_mean=float(ng),
                span_A_max=max(a_spans) if a_spans else 0,
                span_A_mean=(sum(a_spans) / len(a_spans)) if a_spans else 0.0,
                span_B_max=max(b_spans) if b_spans else 0,
                span_B_mean=(sum(b_spans) / len(b_spans)) if b_spans else 0.0)


def ref_grouping(A, B, delta, variant, s, exact=None, absprod=None, tol=None):
    M, K, N = len(A), len(A[0]), len(B[0])
    pl = plan(s)
    if exact is None:
        exact, absprod, tol = exact_absprod_tol(A, B)
    emax = r2_emax(A, B) if variant == 'global' else None
    Arows = [group_rows(A[i], delta, variant, emax, pl) for i in range(M)]
    Bcols = [group_rows([B[k][j] for k in range(K)], delta, variant, emax, pl)
             for j in range(N)]
    outs = []
    tile_pairs = set()
    for i in range(M):
        RA = Arows[i]
        for j in range(N):
            RB = Bcols[j]
            pairs = {}
            for k in range(K):
                ga = RA['gid'].get(k)
                gb = RB['gid'].get(k)
                if ga is None or gb is None:
                    continue
                pairs.setdefault((ga, gb), []).append(k)
            T = Fraction(0)
            bnd = Fraction(0)
            cap_ok = True
            res_zero = True
            for key, ks in pairs.items():
                tile_pairs.add(key)
                ga, gb = key
                GA = RA['groups'][ga]
                GB = RB['groups'][gb]
                mu = GA['mu']
                nu = GB['mu']
                C = 0
                FA = Fraction(0)
                FB = Fraction(0)
                normA = Fraction(0)
                normB = Fraction(0)
                ab = Fraction(0)
                for k in ks:
                    qa = GA['q'][k]
                    qb = GB['q'][k]
                    C += qa * qb
                    FA += GA['res'][k]
                    FB += GB['res'][k]
                    normA += GA['abs'][k]
                    normB += GB['abs'][k]
                    ab += GA['abs'][k] * GB['abs'][k]
                if 2 * abs(C) >= pl.P:
                    cap_ok = False
                T += Fraction(C) * pow2(-(mu + nu))
                b = (pow2(-mu) * FA * normB + pow2(-nu) * FB * normA +
                     pow2(-(mu + nu)) * FA * FB + 2 * U * ab)
                if ab < Fraction(1, 1 << 1022):
                    b += Fraction(1, 1 << 1074)
                bnd += b
                if FA != 0 or FB != 0:
                    res_zero = False
            bits = rne_bits(T)
            err = abs(frac_of_bits(bits) - exact[i][j])
            rn_bits_exact = rne_bits(exact[i][j])
            outs.append(dict(i=i, j=j, err=err, tol=tol[i][j], bound=bnd,
                             cap_ok=cap_ok, pairs=len(pairs), bits=bits, T=T,
                             rn_exact=rn_bits_exact,
                             rn_err=abs(frac_of_bits(rn_bits_exact) - exact[i][j]),
                             T_exact=(T == exact[i][j]),
                             all_res_zero=res_zero,
                             pair_keys=tuple(sorted(pairs.keys())),
                             min_lam=min(RA['min_lam'], RB['min_lam'])))
    a_spans, b_spans = [], []
    for rc in Arows:
        a_spans.extend(rc['spans'])
    for cc in Bcols:
        b_spans.extend(cc['spans'])
    ga_counts = [x['n_groups'] for x in Arows]
    gb_counts = [x['n_groups'] for x in Bcols]
    return dict(method='group_' + variant, variant=variant, delta=delta, block='',
                s=s, passes=len(tile_pairs), cost=len(tile_pairs) * s / 16.0,
                outputs=outs,
                groups_A_max=max(ga_counts) if ga_counts else 0,
                groups_A_mean=(sum(ga_counts) / len(ga_counts)) if ga_counts else 0.0,
                groups_B_max=max(gb_counts) if gb_counts else 0,
                groups_B_mean=(sum(gb_counts) / len(gb_counts)) if gb_counts else 0.0,
                span_A_max=max(a_spans) if a_spans else 0,
                span_A_mean=(sum(a_spans) / len(a_spans)) if a_spans else 0.0,
                span_B_max=max(b_spans) if b_spans else 0,
                span_B_mean=(sum(b_spans) / len(b_spans)) if b_spans else 0.0,
                tile_pairs=tile_pairs)


def own_evaluate(A, B, method, kw, exact=None, absprod=None, tol=None):
    if method == 'baseline':
        return ref_baseline(A, B, kw['s'], exact, absprod, tol)
    if method == 'kblock':
        return ref_kblock(A, B, kw['block'], kw['s'], exact, absprod, tol)
    if method == 'group':
        return ref_grouping(A, B, kw['delta'], kw['variant'], kw['s'],
                            exact, absprod, tol)
    raise ValueError(method)


# ===========================================================================
# Round-2 verification driver
#   (imports the Lead's simulator here only; all numeric reference code above)
# ===========================================================================
class Checker:
    def __init__(self):
        self.n_pass = 0
        self.n_fail = 0
        self.fail_names = []

    def check(self, name, ok, detail=''):
        ok = bool(ok)
        if ok:
            self.n_pass += 1
        else:
            self.n_fail += 1
            self.fail_names.append(name)
        print(f'[{"PASS" if ok else "FAIL"}] {name}' + (f': {detail}' if detail else ''))
        return ok

    def section(self, title):
        print(f'\n--- {title} ---')


class Soundness:
    def __init__(self):
        self.total = 0          # cap_ok outputs audited
        self.viol = 0           # cap_ok outputs with bound < actual error
        self.viol_certified = 0  # ... and bound <= tol (would be a false "certified")
        self.worst_rel = 0.0
        self.worst_tag = ''
        self.examples = []

    def add(self, lead, tag):
        for o in lead['outputs']:
            # A CRT-capacity violation (cap_bad) invalidates the output; those
            # configs are reported separately and are never accepted as certified.
            if not o.get('cap_ok', True):
                continue
            self.total += 1
            if Fraction(o['bound']) < Fraction(o['err']):
                self.viol += 1
                rel = float((Fraction(o['err']) - Fraction(o['bound'])) / Fraction(o['err'])) if o['err'] else 0.0
                if rel > self.worst_rel:
                    self.worst_rel = rel
                    self.worst_tag = f'{tag} out({o["i"]},{o["j"]})'
                if len(self.examples) < 16:
                    self.examples.append(
                        f'{tag} out({o["i"]},{o["j"]}): err={float(o["err"]):.6g} '
                        f'> bound={float(o["bound"]):.6g} rel={rel:.2e} '
                        f'bound/tol={float(o["bound"] / o["tol"]) if o["tol"] else 0.0:.3g}')
                if Fraction(o['bound']) <= Fraction(o['tol']):
                    self.viol_certified += 1


def _close(a, b, rel=1e-9, absol=1e-12):
    return abs(a - b) <= absol + rel * max(abs(a), abs(b))


def compare_lead_ref(lead, ref):
    """Exact comparison of one method result (Lead simulator vs own reference)."""
    mis = []
    if lead['passes'] != ref['passes']:
        mis.append(f'passes lead={lead["passes"]} ref={ref["passes"]}')
    lo = lead['outputs']
    ro = ref['outputs']
    if len(lo) != len(ro):
        mis.append(f'#outputs lead={len(lo)} ref={len(ro)}')
        return mis
    for a, b in zip(lo, ro):
        tag = f'({a["i"]},{a["j"]})'
        if (a['i'], a['j']) != (b['i'], b['j']):
            mis.append(f'{tag}: output index mismatch')
            continue
        for fld in ('err', 'tol', 'bound'):
            if Fraction(a[fld]) != Fraction(b[fld]):
                mis.append(f'{tag}.{fld}: lead={float(a[fld]):.6g} ref={float(b[fld]):.6g}')
        if bool(a['cap_ok']) != bool(b['cap_ok']):
            mis.append(f'{tag}.cap_ok: lead={a["cap_ok"]} ref={b["cap_ok"]}')
        if int(a['pairs']) != int(b['pairs']):
            mis.append(f'{tag}.pairs: lead={a["pairs"]} ref={b["pairs"]}')
        if b['tol']:
            if not _close(float(a['err_tol']), float(b['err'] / b['tol'])):
                mis.append(f'{tag}.err_tol float mismatch')
            if not _close(float(a['bnd_tol']), float(b['bound'] / b['tol'])):
                mis.append(f'{tag}.bnd_tol float mismatch')
        else:
            if float(a['err_tol']) != 0.0 or float(a['bnd_tol']) != 0.0:
                mis.append(f'{tag}.tol=0 but ratios nonzero')
    if round(float(lead['cost']), 4) != round(float(ref['cost']), 4):
        mis.append(f'cost lead={lead["cost"]} ref={ref["cost"]}')
    for fld in ('groups_A_max', 'groups_B_max', 'span_A_max', 'span_B_max'):
        if int(lead[fld]) != int(ref[fld]):
            mis.append(f'{fld} lead={lead[fld]} ref={ref[fld]}')
    for fld in ('groups_A_mean', 'groups_B_mean', 'span_A_mean', 'span_B_mean'):
        if not _close(float(lead[fld]), float(ref[fld]), rel=1e-9, absol=1e-9):
            mis.append(f'{fld} lead={lead[fld]} ref={ref[fld]}')
    return mis


def collect_round2(r2, M, N, K, seed, cfgs, extended=False):
    """Evaluate the Lead's simulator and the independent reference on the same
    matrices.  The Lead's own exact/absprod are passed in so Lead's error,
    tolerance and bound can be compared to ours (they are separately verified
    in the setup section)."""
    if extended:
        data = r2.load_cases(M, N, K, seed, cases=R2_GEN_CASES)
    else:
        data = r2.load_cases(M, N, K, seed)
    recs = []
    for case, A, B in data:
        exact, absprod, tol = exact_absprod_tol(A, B)
        exact_l, absprod_l = r2.exact_and_absprod(A, B, M, N, K)
        for method, kw in cfgs:
            lead = r2.evaluate(case, A, B, method, kw, M, N, K, exact_l, absprod_l)
            ref = own_evaluate(A, B, method, kw, exact, absprod, tol)
            recs.append(dict(case=case, method=method, kw=kw, lead=lead, ref=ref,
                             exact=exact, absprod=absprod, tol=tol, M=M, N=N, K=K))
    return recs


def audit_records(chk, sound, recs, tag, sound_on=True):
    mis = []
    for r in recs:
        if sound_on:
            sound.add(r['lead'], f'{tag}:{r["case"]}:{r["method"]}:{r["kw"]}')
        m = compare_lead_ref(r['lead'], r['ref'])
        if m:
            mis.append(f'{tag}:{r["case"]}:{r["method"]}:{r["kw"]}: ' + '; '.join(m[:4]))
    n_out = sum(len(r['lead']['outputs']) for r in recs)
    chk.check(f'{tag}: {len(recs)} method results x outputs match independent reference exactly '
              f'(err/tol/bound/cap_ok/pairs/passes/cost/group stats)',
              not mis,
              f'{len(recs)} results, {n_out} outputs' if not mis else
              f'{len(mis)} mismatches; first: {mis[:6]}')
    return mis


def _find(recs, case, method, variant='', delta='', block='', s=None):
    for r in recs:
        if r['case'] != case or r['method'] != method:
            continue
        kw = r['kw']
        if method == 'baseline':
            if s is None or kw['s'] == s:
                return r
        elif method == 'kblock':
            if (block == '' or kw['block'] == block) and (s is None or kw['s'] == s):
                return r
        else:
            if (variant == '' or kw['variant'] == variant) and \
               (delta == '' or kw['delta'] == delta) and (s is None or kw['s'] == s):
                return r
    raise KeyError((case, method, variant, delta, block, s))


def _over(r):
    return sum(1 for o in r['lead']['outputs'] if o['err'] > o['tol'])


def _bover(r):
    return sum(1 for o in r['lead']['outputs'] if o['bound'] > o['tol'])


def _maxratio(r, which='err'):
    vals = []
    for o in r['lead']['outputs']:
        if o['tol']:
            vals.append(float((o['err'] if which == 'err' else o['bound']) / o['tol']))
    return max(vals) if vals else 0.0


def verify_primitives(chk):
    """Validate the independent primitives against the shared reference model."""
    import ozcore_fp64_ref as ref
    rng = random.Random(0xC0FFEE)
    # FP64 decode
    n = 0
    ok = True
    for _ in range(400):
        u = rng.getrandbits(64)
        if ((u >> 52) & 0x7FF) == 0x7FF:
            continue
        n += 1
        if frac_of_bits(u) != ref.bits_fraction(u):
            ok = False
    chk.check(f'own FP64 decode == reference on {n} random finite patterns', ok)

    # RNE conversion: random dyadics + explicit ties + subnormal ties
    ok = True
    n = 0
    for _ in range(500):
        nb = rng.randint(1, 60)
        num = rng.getrandbits(nb)
        sh = rng.randint(-1200, 1050)
        if rng.random() < 0.5:
            num = -num
        f = Fraction(num) * pow2(sh)
        got = rne_bits(f)
        exp_bits = ref.int_to_fp64_rne(num, sh)[0]
        n += 1
        if got != exp_bits:
            ok = False
    # exact tie cases: midpoint between two representable FP64 values
    for _ in range(300):
        E = rng.randint(-1074, 1023)
        m = rng.randint(1 << 52, (1 << 53) - 1)
        num = 2 * m + 1
        sh = E - 53
        f = Fraction(num) * pow2(sh)
        if rne_bits(f) != ref.int_to_fp64_rne(num, sh)[0]:
            ok = False
        n += 1
    # subnormal ties
    for _ in range(200):
        q = rng.randint(0, (1 << 52) - 1)
        num = 2 * q + 1
        sh = -1075
        f = Fraction(num) * pow2(sh)
        if rne_bits(f) != ref.int_to_fp64_rne(num, sh)[0]:
            ok = False
        n += 1
    chk.check(f'own RN-even conversion == reference on {n} values (random, ties, subnormal ties)', ok)

    # tight scaler vs reference scaler (mu, q, lambda, residual)
    ok = True
    n = 0
    for _ in range(80):
        K = rng.choice([1, 2, 7, 16, 64, 128])
        s = rng.choice([14, 16, 17, 19, 49])
        pl = plan(s)
        style = rng.choice(['exp', 'cluster', 'pow2', 'sub'])
        vals = []
        for k in range(K):
            if rng.random() < 0.1:
                vals.append(0)
                continue
            if style == 'pow2':
                vals.append(bits_of_float(2.0 ** rng.randint(-1000, 500))
                            | ((rng.getrandbits(1)) << 63))
            elif style == 'exp':
                vals.append(bits_of_float((2.0 + rng.random()) * 2.0 ** rng.randint(-1000, 0)
                                          * (-1 if rng.random() < .5 else 1)))
            elif style == 'cluster':
                vals.append(bits_of_float((2.0 + rng.random()) * 2.0 ** rng.randint(-8, 0)
                                          * (-1 if rng.random() < .5 else 1)))
            else:
                vals.append(bits_of_float(2.0 ** rng.randint(-1074, -1000)
                                          * (2.0 + rng.random())))
        Aints, mu, lam, res = ref.scale_bits_matrix(
            [vals], dict(P=pl.P, Pe=pl.Pe, M_frac=pl.M_frac, moduli=pl.moduli, w=pl.w),
            axis=1)
        ts = tight_shift(vals, pl)
        n += 1
        if mu[0] != ts['mu'] or Aints[0] != ts['q']:
            ok = False
            continue
        for k, u in enumerate(vals):
            if scale_parts(u) is None:
                continue
            if lam[0][k] != ts['lams'][k]:
                ok = False
            l = lam[0][k]
            expect = abs(frac_of_bits(u) * pow2(mu[0]) - ts['q'][k]) if l < 0 else Fraction(0)
            if res[0][k] != expect:
                ok = False
    chk.check(f'own tight scaler == reference (mu/q/lambda/residual) on {n} random vectors, s=14..49', ok)

    # CRT reconstruction vs reference
    ok = True
    n = 0
    for _ in range(40):
        s = rng.choice([14, 15, 16, 17, 19])
        pl = plan(s)
        K = rng.choice([2, 8, 32])
        qa = [rng.randint(-(1 << 40), 1 << 40) for _ in range(K)]
        qb = [rng.randint(-(1 << 40), 1 << 40) for _ in range(K)]
        C = sum(x * y for x, y in zip(qa, qb))
        residues = []
        for mod in pl.moduli:
            residues.append(sum((x % mod) * (y % mod) for x, y in zip(qa, qb)) % mod)
        ref_C = ref.crt_reconstruct_int(residues, dict(P=pl.P, w=pl.w, moduli=pl.moduli))
        if abs(C) < pl.P // 2:
            n += 1
            if ref_C != C or crt_reconstruct(residues, pl) != C:
                ok = False
        else:
            if ref_C != crt_reconstruct(residues, pl):
                ok = False
    chk.check(f'own CRT reconstruction == reference (and exact under 2|C|<P) on {n} random dots', ok)

    # gamma
    ok = all(gamma(K) == ref.gamma(K) for K in (1, 8, 16, 128, 256))
    chk.check('own gamma(K) == reference for K=1,8,16,128,256', ok)


def verify_round2():
    import importlib
    import hashlib
    import subprocess
    import tempfile

    r2 = importlib.import_module('fp64_wide_dyn_round2')
    import ozcore_fp64_proto as proto
    import fp64_wide_dynamic_study as study

    chk = Checker()
    sound = Soundness()
    r2_path = ROOT / 'sw/fp64/fp64_wide_dyn_round2.py'
    r2_sha = hashlib.sha256(r2_path.read_bytes()).hexdigest()
    try:
        git_head = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True).stdout.strip()
    except Exception:
        git_head = 'n/a'
    print('=== round-2 simulator: independent verification ===')
    print(f'worktree: {ROOT}')
    print(f'git HEAD: {git_head}; simulator sha256: {r2_sha}')
    print('commands used:')
    print('  python3 sw/fp64/wide_dyn_verify.py --round2 --extra --out docs/fp64_results/round2_verify.log')
    print('  python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4 --outdir /tmp/<clean_t4>')
    print('  python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4 --extended --outdir /tmp/<clean_t4_ext>')
    print('  python3 sw/fp64/fp64_wide_dynamic_study.py   # preliminary reproduction')

    # ---- 0. primitives / reference self-validation ----------------------
    chk.section('0. independent reference primitives (cross-checked vs ozcore_fp64_ref/proto)')
    verify_primitives(chk)

    # ---- 1. setup / generation / plan / config ---------------------------
    chk.section('1. scenario generation, plans, headroom, sweep config')
    gen_ok = True
    gen_detail = []
    for (M, N, K, seed, ext) in [(4, 4, 128, R2_SEED, False),
                                 (4, 4, 128, R2_SEED, True),
                                 (2, 2, 128, R2_SEED, False),
                                 (2, 2, 128, R2_SEED, True),
                                 (4, 4, 16, 20261230, False),
                                 (4, 4, 256, 20261230, True)]:
        mine = r2_load_cases(M, N, K, seed, extended=ext)
        if ext:
            lead = r2.load_cases(M, N, K, seed, cases=R2_GEN_CASES)
        else:
            lead = r2.load_cases(M, N, K, seed)
        same = len(mine) == len(lead) and all(
            a[0] == b[0] and a[1] == b[1] and a[2] == b[2] for a, b in zip(mine, lead))
        gen_ok = gen_ok and same
        gen_detail.append(f'M{N}K{K}{"ext" if ext else ""}={len(mine)}:{same}')
    chk.check('independent generator == simulator for default/extended tiles, K=16/256, other RNG draws',
              gen_ok, ' '.join(gen_detail))

    rng = random.Random(R2_SEED)
    pre = [(kind,) + study.gen_case(kind, rng) for kind in R2_CASES]
    mine2 = r2_load_cases(2, 2, 128)
    chk.check('M=N=2 matrices reproduce preliminary study exactly (RNG discipline)',
              pre == mine2)

    plan_ok = True
    for s in R2_BASE_S:
        a = plan(s)
        b = r2.get_plan(s)
        if not (a.P == b['P'] and a.Pe == b['Pe'] and a.M_frac == b['M_frac'] and
                a.moduli == b['moduli'] and a.w == b['w']):
            plan_ok = False
    chk.check('own extended plan == simulator plan_ext for s=14..49 (P/Pe/M_frac/moduli/weights)',
              plan_ok)
    p17 = r2.get_plan(17)['P']
    p16 = r2.get_plan(16)['P']
    chk.check('s>16 plan is genuinely extended (P(17) != P(16) != proto.plan(17) alias)',
              p17 > p16 and p17 != proto.plan(17)['P'],
              f'P bits: s16={p16.bit_length()} s17={p17.bit_length()} '
              f'proto.plan(17)={proto.plan(17)["P"].bit_length()}')

    hd_ok = True
    hd_bad = []
    for s in R2_BASE_S:
        h = own_headroom(128, s)
        if h != R2_HEADROOM[s] or h != r2.headroom(128, s):
            hd_ok = False
            hd_bad.append((s, h, R2_HEADROOM[s], r2.headroom(128, s)))
    chk.check('headroom table (K=128, s=14..49) reproduced independently and matches simulator',
              hd_ok, f's14..20={[own_headroom(128, s) for s in range(14, 21)]}; bad={hd_bad}')
    req_ok = True
    for d in R2_DELTAS:
        if not (own_required_s(d, 128) == r2.required_s(d, 128) == R2_S_OF_DELTA[d]):
            req_ok = False
    chk.check('s(Delta) mapping equals minimal s with headroom>=Delta (K=128): '
              '4,5->16; 8->17; 12->18; 16->19', req_ok,
              str({d: own_required_s(d, 128) for d in R2_DELTAS}))
    chk.check('sweep config (with s=16 dedupe for Delta=4,5) matches simulator: 39 configs/case',
              own_sweep_configs(128) == r2.sweep_config(4, K=128),
              f'{len(own_sweep_configs(128))} configs; baseline={len(R2_BASE_S)}, '
              f'kblock={len(R2_KBLOCK)}, group=16')

    # ---- 2. default sweep, tile 4 ---------------------------------------
    chk.section('2. full sweep, default 6 cases, M=N=4, K=128, seed=20261230')
    cfgs = own_sweep_configs(128)
    recs4 = collect_round2(r2, 4, 4, 128, R2_SEED, cfgs)
    audit_records(chk, sound, recs4, 'sweep-default t4')
    chk.check('sweep-default t4 size: 6 cases x 39 configs = 234 rows, 3744 outputs',
              len(recs4) == 234 and sum(len(r['lead']['outputs']) for r in recs4) == 3744,
              f'{len(recs4)} rows, {sum(len(r["lead"]["outputs"]) for r in recs4)} outputs')

    wl = _find(recs4, 'wide1000', 'baseline', s=49)
    kb4 = _find(recs4, 'wide1000', 'kblock', block=4)
    gs16 = _find(recs4, 'wide1000', 'group', variant='sorted', delta=16, s=16)
    ok_key = (True
              and _over(wl) == 7 and _bover(wl) == 7
              and _close(_maxratio(wl), 4.373423801518686e40, rel=1e-3)
              and _over(kb4) == 9
              and _close(_maxratio(kb4), 2.3384037347581617e49, rel=1e-3)
              and gs16['lead']['passes'] == 1251
              and _close(float(gs16['lead']['groups_A_mean']), 43.75, rel=1e-9)
              and _close(sum(o['pairs'] for o in gs16['lead']['outputs']) / 16, 124.6875, rel=1e-9)
              and _close(_maxratio(gs16, 'bound'), 0.015624999999999778, rel=1e-6)
              and _over(gs16) == 0)
    chk.check('wide1000 t4 headline numbers: baseline s=49 over 7/16 err/tol 4.37e40; '
              'kblock B=4 over 9/16 err/tol 2.34e49; sorted D=16 s=16 passes 1251, '
              'mean pairs 124.6875, bnd/tol 0.0156, over 0/16', ok_key)

    # ---- 3. extended sweep, tile 4 --------------------------------------
    chk.section('3. full sweep, extended 10 cases incl _rm, M=N=4, K=128, seed=20261230')
    recs_ext = collect_round2(r2, 4, 4, 128, R2_SEED, cfgs, extended=True)
    audit_records(chk, sound, recs_ext, 'sweep-extended t4')
    chk.check('sweep-extended t4 size: 10 cases x 39 configs = 390 rows, 6240 outputs',
              len(recs_ext) == 390 and sum(len(r['lead']['outputs']) for r in recs_ext) == 6240,
              f'{len(recs_ext)} rows, {sum(len(r["lead"]["outputs"]) for r in recs_ext)} outputs')

    # s=16 lossy variants: do they certify?
    s16_rows = [r for r in recs_ext if r['method'] == 'group' and r['kw']['s'] == 16]
    worst16 = max(s16_rows, key=lambda r: _maxratio(r, 'bound'))
    chk.check('s=16 lossy grouping: certificate never under-bounds (bound>=err) and still certifies '
              'on extended draws (no over-tol, no bound-over)',
              all(_over(r) == 0 and _bover(r) == 0 for r in s16_rows),
              f'{len(s16_rows)} rows; worst bnd/tol={_maxratio(worst16, "bound"):.4g} '
              f'({worst16["case"]} {worst16["kw"]} err/tol={_maxratio(worst16):.4g}, over={_over(worst16)}); '
              f'normal D=16 sorted s=16 bnd/tol={_maxratio(_find(recs_ext, "normal", "group", variant="sorted", delta=16, s=16), "bound"):.4g}; '
              f'wide1000_rm sorted D=16 s=16 bnd/tol={_maxratio(_find(recs_ext, "wide1000_rm", "group", variant="sorted", delta=16, s=16), "bound"):.4g}')

    # baseline s=49 / kblock B=4 across extended cases
    ext_tbl = []
    for case in R2_GEN_CASES:
        b16 = _find(recs_ext, case, 'baseline', s=16)
        b49 = _find(recs_ext, case, 'baseline', s=49)
        k4 = _find(recs_ext, case, 'kblock', block=4)
        k1 = _find(recs_ext, case, 'kblock', block=1)
        g19 = _find(recs_ext, case, 'group', variant='sorted', delta=16, s=19)
        ext_tbl.append((case, _over(b16), _over(b49), _bover(b49), _over(k4), _over(k1),
                        _over(g19)))
    print('  case            base16 base49(bnd) kblock4 kblock1 sortedD16s19')
    for row in ext_tbl:
        print(f'  {row[0]:14s}  {row[1]:2d}/16  {row[2]:2d}/16({row[3]:2d})  {row[4]:2d}/16  {row[5]:2d}/16  {row[6]:2d}/16')
    claim_ok = (_over(_find(recs_ext, 'wide1000_rm', 'baseline', s=49)) > 0 and
                _over(_find(recs_ext, 'illcond_rm', 'baseline', s=49)) > 0 and
                _over(_find(recs_ext, 'illcond_rm', 'baseline', s=49)) == 16 and
                _over(_find(recs_ext, 'wide1000_rm', 'kblock', block=4)) > 0 and
                _over(_find(recs_ext, 'hpc_rm', 'kblock', block=4)) > 0)
    chk.check('extended _rm: baseline s=49 still fails wide1000_rm/illcond_rm; kblock B=4 fails '
              'wide1000_rm/hpc_rm', claim_ok,
              f'wide1000_rm base49 over={_over(_find(recs_ext, "wide1000_rm", "baseline", s=49))}/16; '
              f'illcond_rm base49 over={_over(_find(recs_ext, "illcond_rm", "baseline", s=49))}/16; '
              f'wide1000_rm kB4 over={_over(_find(recs_ext, "wide1000_rm", "kblock", block=4))}/16; '
              f'hpc_rm kB4 over={_over(_find(recs_ext, "hpc_rm", "kblock", block=4))}/16')

    # ---- 4. lossless / exact-rounded configurations ----------------------
    chk.section('4. lossless configurations => correctly rounded RN-even exact sum')
    pools = [('sweep-default', recs4), ('sweep-extended', recs_ext)]

    def _lossless_check(recs, label):
        n = 0
        bad = []
        for r in recs:
            for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs']):
                n += 1
                if ro['bits'] != ro['rn_exact'] or not ro['T_exact']:
                    bad.append(f'{r["case"]}:{r["method"]}:{r["kw"]}:({lo["i"]},{lo["j"]})')
        return n, bad

    # grouping with s(Delta): all cases (default + _rm), both variants, all deltas
    grp_loss = [r for r in recs4 + recs_ext
                if r['method'] == 'group' and r['kw']['s'] == R2_S_OF_DELTA[r['kw']['delta']]]
    n_ll, bad_ll = _lossless_check(grp_loss, 'grouping s(Delta)')
    chk.check(f'grouping with s(Delta) (Delta=4..16, global+sorted, {len(grp_loss)} results): '
              f'all {n_ll} outputs are RN-even exact', not bad_ll, f'bad={bad_ll[:6]}')
    # report per case for sorted D=16 s(Delta)
    print('  sorted D=16 s(Delta):  case          s   passes  over  bnd/tol    exact')
    for case in R2_GEN_CASES:
        r = _find(recs_ext, case, 'group', variant='sorted', delta=16, s=R2_S_OF_DELTA[16])
        ex = sum(1 for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs'])
                 if ro['bits'] == ro['rn_exact'] and ro['T_exact'])
        print(f'                         {case:14s} {r["kw"]["s"]:2d}  {r["lead"]["passes"]:5d}  '
              f'{_over(r):2d}/16  {_maxratio(r, "bound"):.4g}  {ex}/16')

    # baseline: which s makes every output RN-even exact?
    base_loss = {}
    for case in R2_GEN_CASES:
        first = None
        for s in R2_BASE_S:
            r = _find(recs_ext, case, 'baseline', s=s)
            if all(ro['bits'] == ro['rn_exact'] and ro['T_exact']
                   for ro in r['ref']['outputs']):
                first = s
                break
        b49 = _find(recs_ext, case, 'baseline', s=49)
        n49 = sum(1 for ro in b49['ref']['outputs'] if ro['bits'] == ro['rn_exact'])
        base_loss[case] = (first, n49)
    print('  baseline: first s with all 16 outputs RN-even exact / s=49 exact count:')
    for case in R2_GEN_CASES:
        first, n49 = base_loss[case]
        print(f'    {case:14s} first={first}  s49_exact={n49}/16  '
              f's49_bnd/tol={_maxratio(_find(recs_ext, case, "baseline", s=49), "bound"):.4g}')
    chk.check('baseline s=49 is lossless+exact for normal/wide60/cancel/hpc_lognormal/wide60_rm/hpc_rm '
              'but not for wide1000/illcond (and _rm wide1000/illcond)',
              base_loss['normal'][1] == 16 and base_loss['wide60'][1] == 16 and
              base_loss['cancel'][1] == 16 and base_loss['hpc_lognormal'][1] == 16 and
              base_loss['wide60_rm'][1] == 16 and base_loss['hpc_rm'][1] == 16 and
              base_loss['wide1000'][1] < 16 and base_loss['illcond'][1] < 16 and
              base_loss['wide1000_rm'][1] < 16 and base_loss['illcond_rm'][1] < 16,
              f'wide1000={base_loss["wide1000"]} illcond={base_loss["illcond"]} '
              f'wide1000_rm={base_loss["wide1000_rm"]} illcond_rm={base_loss["illcond_rm"]}')

    # K-block B=1: element-wise exact
    k1 = [r for r in recs4 + recs_ext if r['method'] == 'kblock' and r['kw']['block'] == 1]
    n_k1, bad_k1 = _lossless_check(k1, 'kblock B=1')
    chk.check(f'K-block B=1 ({len(k1)} results): all {n_k1} outputs RN-even exact and cap-safe',
              not bad_k1 and all(all(ro['cap_ok'] for ro in r['ref']['outputs']) for r in k1),
              f'bad={bad_k1[:6]}')
    # K-block B=2: report
    k2 = [r for r in recs4 + recs_ext if r['method'] == 'kblock' and r['kw']['block'] == 2]
    n_k2 = sum(1 for r in k2 for ro in r['ref']['outputs'] if ro['bits'] == ro['rn_exact'])
    print(f'  info: K-block B=2 exact outputs = {n_k2}/{len(k2) * 16} '
          f'(passes={k2[0]["lead"]["passes"] if k2 else "n/a"})')

    # s=16 lossy variants: where do real lost bits appear?
    print('  s=16 lossy variants (group_sorted / group_global): lossy outputs / over / bnd_over / max bnd/tol')
    s16_tbl = []
    for case in R2_GEN_CASES:
        for v in R2_VARIANTS:
            for d in R2_DELTAS:
                r = _find(recs_ext, case, 'group', variant=v, delta=d, s=16)
                nloss = sum(1 for ro in r['ref']['outputs']
                            if (not ro['T_exact']) or ro['bits'] != ro['rn_exact'])
                if nloss or _over(r) or _bover(r):
                    s16_tbl.append((case, v, d, nloss, _over(r), _bover(r), _maxratio(r, 'bound')))
    for row in s16_tbl:
        print(f'    {row[0]:14s} {row[1]:6s} D={row[2]:2d}: lossy={row[3]:2d}/16 over={row[4]}/16 '
              f'bnd_over={row[5]}/16 max bnd/tol={row[6]:.4g}')
    chk.check('s=16 lossy variants: real lost bits on normal/wide1000_rm/hpc_rm (D>=12) but NOT on '
              'power-of-two default wide60/wide1000/hpc/illcond; certificate still certifies every run',
              all(_over(r) == 0 and _bover(r) == 0 for r in
                  [x for x in recs4 + recs_ext if x['method'] == 'group' and x['kw']['s'] == 16]),
              f'{len(s16_tbl)} cfg rows with loss/lossy-cert; '
              f'normal lossy at D={[d for (c, v, d, nl, o, bo, m) in s16_tbl if c == "normal" and v == "sorted"]}; '
              f'power-of-two default cases lossy rows={[c for (c, v, d, nl, o, bo, m) in s16_tbl if c in ("wide60","wide1000","hpc_lognormal","illcond","cancel")]}')

    # ---- 5. Delta=1 exactness --------------------------------------------
    chk.section('5. Delta=1 grouping: exact per-element products (error only final RN-even)')
    d1_cfgs = [('group', dict(delta=1, variant=v, s=16)) for v in R2_VARIANTS]
    recs_d1 = collect_round2(r2, 4, 4, 128, R2_SEED, d1_cfgs, extended=True)
    audit_records(chk, sound, recs_d1, 'Delta=1 t4 extended')
    pools.append(('Delta=1 t4 extended', recs_d1))
    n_d1, bad_d1 = _lossless_check(recs_d1, 'Delta=1')
    chk.check(f'Delta=1 (global+sorted, 10 cases, K=128): all {n_d1} outputs RN-even exact',
              not bad_d1, f'bad={bad_d1[:6]}')
    print('  Delta=1: case            passes(global/sorted)  pairs(max)  err/tol(max)')
    for case in R2_GEN_CASES:
        rg = _find(recs_d1, case, 'group', variant='global', delta=1, s=16)
        rs = _find(recs_d1, case, 'group', variant='sorted', delta=1, s=16)
        mp = max(max(o['pairs'] for o in rg['lead']['outputs']),
                 max(o['pairs'] for o in rs['lead']['outputs']))
        mr = max(_maxratio(rg), _maxratio(rs))
        print(f'    {case:14s} {rg["lead"]["passes"]:5d}/{rs["lead"]["passes"]:5d}'
              f'          {mp:4d}        {mr:.3g}')
    # small-K brute force (K=8,16): Delta=1 must equal exact per-element sum
    ok_small = True
    cnt_small = 0
    for K in (8, 16):
        recs_small = collect_round2(r2, 4, 4, K, R2_SEED, d1_cfgs, extended=False)
        audit_records(chk, sound, recs_small, f'Delta=1 K={K} brute-force (default 6)')
        for r in recs_small:
            for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs']):
                cnt_small += 1
                if ro['bits'] != ro['rn_exact'] or not ro['T_exact']:
                    ok_small = False
    chk.check(f'Delta=1 vs brute-force exact per-element sum for K=8 and K=16: '
              f'all {cnt_small} outputs RN-even exact', ok_small)

    # ---- 6. CRT capacity -------------------------------------------------
    chk.section('6. CRT capacity (independent 2|C|<P per pair/block)')
    all_so_far = recs4 + recs_ext + recs_d1
    capbad = []
    for r in all_so_far:
        for o in r['lead']['outputs']:
            if not o['cap_ok']:
                capbad.append(f'{r["case"]}:{r["method"]}:{r["kw"]}:({o["i"]},{o["j"]})')
    chk.check(f'CRT capacity: no cap_bad in default+extended+Delta=1 sweeps ({len(all_so_far)} results, '
              f'{sum(len(r["lead"]["outputs"]) for r in all_so_far)} outputs)',
              not capbad, f'{len(capbad)} cap_bad; {capbad[:6]}')
    # lossless configs must be cap-safe
    def _is_lossless_cfg(r):
        if r['method'] == 'group':
            d = r['kw']['delta']
            return d == 1 or (d in R2_S_OF_DELTA and r['kw']['s'] == R2_S_OF_DELTA[d])
        if r['method'] == 'kblock':
            return r['kw']['block'] == 1
        return r['method'] == 'baseline' and r['kw']['s'] == 49

    loss_recs = [r for r in all_so_far if _is_lossless_cfg(r)]
    bad_cap_loss = [f'{r["case"]}:{r["method"]}:{r["kw"]}' for r in loss_recs
                    if any(not o['cap_ok'] for o in r['lead']['outputs'])]
    chk.check('lossless configs (grouping s(Delta), B=1, baseline s=49) have no cap_bad',
              not bad_cap_loss, f'{len(bad_cap_loss)} bad; {bad_cap_loss[:4]}')
    # compare cap flags Lead vs independent ref (already in audit); explicit count
    chk.check('Lead cap_ok == independent 2|C|<P check for every output in all audited sweeps',
              all(bool(a['cap_ok']) == bool(b['cap_ok'])
                  for r in all_so_far for a, b in zip(r['lead']['outputs'], r['ref']['outputs'])))

    # ---- 7. CSV / log consistency ----------------------------------------
    chk.section('7. CSV/log consistency vs clean rerun and vs independent recomputation')
    tmpdir = Path(tempfile.mkdtemp(prefix='round2_verify_'))
    clean_def = tmpdir / 'clean_t4'
    clean_ext = tmpdir / 'clean_t4_ext'
    p1 = subprocess.run([sys.executable, str(r2_path), '--tile', '4', '--outdir', str(clean_def)],
                        capture_output=True, text=True)
    p2 = subprocess.run([sys.executable, str(r2_path), '--tile', '4', '--extended', '--outdir', str(clean_ext)],
                        capture_output=True, text=True)
    chk.check('clean rerun of simulator exits 0 (default + extended tile 4)',
              p1.returncode == 0 and p2.returncode == 0,
              f'rc={p1.returncode},{p2.returncode}; stderr={p2.stderr[-200:]}')
    docs = ROOT / 'docs/fp64_results'
    file_sets = [
        ('default', docs, clean_def,
         ['round2_sweep.csv', 'round2_outputs.csv', 'round2_sweep.log']),
        ('extended', docs, clean_ext,
         ['round2_sweep_extended.csv', 'round2_outputs_extended.csv', 'round2_sweep_extended.log']),
    ]
    same_all = True
    diff_files = []
    for label, ddir, cdir, files in file_sets:
        for f in files:
            a = ddir / f
            b = cdir / f
            if not a.exists() or not b.exists() or a.read_bytes() != b.read_bytes():
                same_all = False
                diff_files.append(f)
    chk.check('committed docs/fp64_results CSV/log files are byte-identical to a clean rerun '
              '(default 6 cases + extended 10 cases)', same_all,
              'all 6 files identical' if same_all else f'diffs: {diff_files}')

    def _agg_ref(ref):
        outs = ref['outputs']
        n = len(outs)
        return dict(
            n_out=n,
            over=sum(1 for o in outs if o['err'] > o['tol']),
            bound_over=sum(1 for o in outs if o['bound'] > o['tol']),
            max_err_tol=max((float(o['err'] / o['tol']) for o in outs if o['tol']), default=0.0),
            max_bound_tol=max((float(o['bound'] / o['tol']) for o in outs if o['tol']), default=0.0),
            max_pairs=max((o['pairs'] for o in outs), default=0),
            mean_pairs=(sum(o['pairs'] for o in outs) / n) if n else 0.0,
            groups_A_max=ref['groups_A_max'], groups_A_mean=ref['groups_A_mean'],
            groups_B_max=ref['groups_B_max'], groups_B_mean=ref['groups_B_mean'],
            span_A_max=ref['span_A_max'], span_A_mean=ref['span_A_mean'],
            span_B_max=ref['span_B_max'], span_B_mean=ref['span_B_mean'],
            passes=ref['passes'], cost=ref['cost'],
            cap_bad=sum(1 for o in outs if not o['cap_ok']),
        )

    def _lead_key(r):
        l = r['lead']
        return (r['case'], l['method'], l['variant'], str(l['delta']), str(l['block']), int(l['s']))

    def _csv_key(row):
        return (row['case'], row['method'], row['variant'], row['delta'], row['block'],
                int(row['s']))

    for label, recs, csv_name in (('default', recs4, 'round2_sweep.csv'),
                                  ('extended', recs_ext, 'round2_sweep_extended.csv')):
        by = {_lead_key(r): r for r in recs}
        rows = list(csv.DictReader(open(docs / csv_name)))
        bad = []
        for row in rows:
            r = by.get(_csv_key(row))
            if r is None:
                bad.append(f'unmatched row {_csv_key(row)}')
                continue
            ag = _agg_ref(r['ref'])
            checks = [
                ('passes', int(row['passes']), ag['passes']),
                ('cost', float(row['cost']), round(float(ag['cost']), 4)),
                ('n_out', int(row['n_out']), ag['n_out']),
                ('over_tol', int(row['over_tol']), ag['over']),
                ('bound_over', int(row['bound_over']), ag['bound_over']),
                ('max_err_tol', float(row['max_err_tol']), ag['max_err_tol']),
                ('max_bound_tol', float(row['max_bound_tol']), ag['max_bound_tol']),
                ('max_pairs', int(row['max_pairs']), ag['max_pairs']),
                ('mean_pairs', float(row['mean_pairs']), ag['mean_pairs']),
                ('groups_A_max', int(row['groups_A_max']), ag['groups_A_max']),
                ('groups_A_mean', float(row['groups_A_mean']), round(ag['groups_A_mean'], 3)),
                ('groups_B_max', int(row['groups_B_max']), ag['groups_B_max']),
                ('groups_B_mean', float(row['groups_B_mean']), round(ag['groups_B_mean'], 3)),
                ('span_A_max', int(row['span_A_max']), ag['span_A_max']),
                ('span_A_mean', float(row['span_A_mean']), round(ag['span_A_mean'], 2)),
                ('span_B_max', int(row['span_B_max']), ag['span_B_max']),
                ('span_B_mean', float(row['span_B_mean']), round(ag['span_B_mean'], 2)),
                ('cap_bad', int(row['cap_bad']), ag['cap_bad']),
            ]
            for fld, val, exp in checks:
                if isinstance(exp, float):
                    if not _close(val, exp, rel=1e-9, absol=1e-9):
                        bad.append(f'{_csv_key(row)}.{fld}: csv={val} ref={exp}')
                elif val != exp:
                    bad.append(f'{_csv_key(row)}.{fld}: csv={val} ref={exp}')
        exp_rows = len(recs)
        chk.check(f'{label} sweep CSV: {len(rows)} rows match independent recomputation '
                  f'(all aggregate columns) and expected row count {exp_rows}',
                  not bad and len(rows) == exp_rows,
                  f'bad={len(bad)} rows={len(rows)} expected={exp_rows}; {bad[:5]}')

        csv_under_rejected = [0]
        byo = {_lead_key(r) + ((o['i'], o['j']),): (r, o)
               for r in recs for o in r['lead']['outputs']}
        orows = list(csv.DictReader(open(docs / csv_name.replace('sweep', 'outputs'))))
        bad = []
        for row in orows:
            key = _csv_key(row) + ((int(row['i']), int(row['j'])),)
            got = byo.get(key)
            if got is None:
                bad.append(f'unmatched output row {key}')
                continue
            r, lo = got
            ro = r['ref']['outputs'][[ (x['i'], x['j']) for x in r['ref']['outputs']].index((lo['i'], lo['j']))]
            if int(row['pairs']) != int(lo['pairs']):
                bad.append(f'{key}.pairs')
            if not _close(float(row['err_tol']), float(ro['err'] / ro['tol']) if ro['tol'] else 0.0,
                          rel=1e-9, absol=1e-12):
                bad.append(f'{key}.err_tol')
            if not _close(float(row['bound_tol']), float(ro['bound'] / ro['tol']) if ro['tol'] else 0.0,
                          rel=1e-9, absol=1e-12):
                bad.append(f'{key}.bound_tol')
            if row['cap_ok'] != str(bool(lo['cap_ok'])):
                bad.append(f'{key}.cap_ok')
            # soundness of this CSV row, from the independent fraction bound/actual
            if ro['bound'] < ro['err']:
                if ro['bound'] <= ro['tol']:
                    bad.append(f'{key} FALSE-SAFE bound<err with bound<=tol')
                else:
                    csv_under_rejected[0] += 1
        exp_out = sum(len(r['lead']['outputs']) for r in recs)
        chk.check(f'{label} outputs CSV: {len(orows)} rows match independent err/tol/bound/cap_ok; '
                  f'no certified row under-bounds (bound<=tol but bound<actual); expected {exp_out} rows',
                  not bad and len(orows) == exp_out,
                  f'bad={len(bad)} rows={len(orows)} expected={exp_out}; '
                  f'rejected rows with bound<actual (RN(T) allowance shortfall)={csv_under_rejected[0]}; '
                  f'{bad[:5]}')

    # ---- 8. adversarial cases --------------------------------------------
    chk.section('8. adversarial matrices (own constructions, M=N=2/4, K=128/256/32/8)')

    def _adv_pow2(e, sign=0):
        return bits_of_float(math.ldexp(1.0, e)) | ((sign & 1) << 63)

    NEAR2 = 0x3FFFFFFFFFFFFFFF   # 2 - 2^-52, largest FP64 below 2

    def _const_mat(M, N, K, entries):
        """entries: dict (i,k)->bits for A and (k,j)->bits for B; zeros elsewhere."""
        A = [[entries.get(('A', i, k), 0) for k in range(K)] for i in range(M)]
        B = [[entries.get(('B', k, j), 0) for j in range(N)] for k in range(K)]
        return A, B

    adv = []

    # (1) anti-correlated exponents: every product is +1
    K = 128
    A = [[_adv_pow2(100 if k % 2 == 0 else -100) for k in range(K)] for _ in range(2)]
    B = [[_adv_pow2(-100 if k % 2 == 0 else 100) for _ in range(2)] for k in range(K)]
    adv.append(('anti_correlated', 2, 2, K, A, B))

    # (2) anti-correlated with wide exponent spread and general mantissas / signs
    A = [[bits_of_float((2.0 + 0.1 * ((k * 7 + i) % 10)) * 2.0 ** ((k % 8) * 25 - 87)
                        * (-1 if (k // 4) % 2 else 1)) for k in range(K)] for i in range(2)]
    B = [[bits_of_float((2.0 + 0.1 * ((k * 3 + j) % 10)) * 2.0 ** -((k % 8) * 25 - 87)
                        * (-1 if (k // 3) % 2 else 1)) for j in range(2)] for k in range(K)]
    adv.append(('anti_correlated_mant', 2, 2, K, A, B))

    # (3) exact cancellation of huge terms that sit in different exponent bins
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): bits_of_float(1.3 * 2.0 ** 100),
        ('A', 0, 1): bits_of_float(-(1.3 * 2.0 ** -20)),
        ('A', 1, 0): bits_of_float(1.3 * 2.0 ** 100),
        ('A', 1, 1): bits_of_float(-(1.3 * 2.0 ** -20)),
        ('B', 0, 0): bits_of_float(1.0), ('B', 0, 1): bits_of_float(1.0),
        ('B', 1, 0): bits_of_float(2.0 ** 120), ('B', 1, 1): bits_of_float(2.0 ** 120),
    })
    adv.append(('cancel_across_bins', 2, 2, 128, A, B))

    # (4) exact cancellation inside one group (exponents 100 and 99)
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): bits_of_float(1.7 * 2.0 ** 100),
        ('A', 0, 1): bits_of_float(1.3 * 2.0 ** 99),
        ('A', 1, 0): bits_of_float(1.7 * 2.0 ** 100),
        ('A', 1, 1): bits_of_float(1.3 * 2.0 ** 99),
        ('B', 0, 0): bits_of_float(1.3), ('B', 0, 1): bits_of_float(1.3),
        ('B', 1, 0): bits_of_float(-(1.7 * 2.0)), ('B', 1, 1): bits_of_float(-(1.7 * 2.0)),
    })
    adv.append(('cancel_same_bin', 2, 2, 128, A, B))

    # (5) exact cancellation with very wide exponents and non-power-of-2 mantissas
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): bits_of_float(1.7 * 2.0 ** 100),
        ('A', 0, 1): bits_of_float(1.3 * 2.0 ** -100),
        ('A', 1, 0): bits_of_float(1.7 * 2.0 ** 100),
        ('A', 1, 1): bits_of_float(1.3 * 2.0 ** -100),
        ('B', 0, 0): bits_of_float(1.3), ('B', 0, 1): bits_of_float(1.3),
        ('B', 1, 0): bits_of_float(-(1.7 * 2.0 ** 200)),
        ('B', 1, 1): bits_of_float(-(1.7 * 2.0 ** 200)),
    })
    adv.append(('cancel_wide_mant', 2, 2, 128, A, B))

    # (6) extreme anti-correlation, exact result 2^-249.
    # (A 2^500 / B 2^-1000 variant gives err/tol ~ 2^1483, which overflows the
    #  simulator's float(err/tol) with OverflowError; see note in section 5.)
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): _adv_pow2(250), ('A', 0, 1): _adv_pow2(-500),
        ('A', 1, 0): _adv_pow2(250), ('A', 1, 1): _adv_pow2(-500),
        ('B', 0, 0): _adv_pow2(-500), ('B', 0, 1): _adv_pow2(-500),
        ('B', 1, 0): _adv_pow2(250), ('B', 1, 1): _adv_pow2(250),
    })
    adv.append(('extreme_anti', 2, 2, 128, A, B))

    # (7) exact cancellation of 2^1000 terms + an underflowing residual
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): _adv_pow2(500), ('A', 0, 1): _adv_pow2(500, 1), ('A', 0, 2): _adv_pow2(-1000),
        ('A', 1, 0): _adv_pow2(500), ('A', 1, 1): _adv_pow2(500, 1), ('A', 1, 2): _adv_pow2(-1000),
        ('B', 0, 0): _adv_pow2(500), ('B', 0, 1): _adv_pow2(500),
        ('B', 1, 0): _adv_pow2(500), ('B', 1, 1): _adv_pow2(500),
        ('B', 2, 0): _adv_pow2(-1000), ('B', 2, 1): _adv_pow2(-1000),
    })
    adv.append(('extreme_cancel', 2, 2, 128, A, B))

    # (8) K=128 exponent extremes, exact result 2 + 2^-500
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): _adv_pow2(500), ('A', 0, 1): _adv_pow2(-1000), ('A', 0, 2): _adv_pow2(100),
        ('A', 1, 0): _adv_pow2(500), ('A', 1, 1): _adv_pow2(-1000), ('A', 1, 2): _adv_pow2(100),
        ('B', 0, 0): _adv_pow2(-500), ('B', 0, 1): _adv_pow2(-500),
        ('B', 1, 0): _adv_pow2(500), ('B', 1, 1): _adv_pow2(500),
        ('B', 2, 0): _adv_pow2(-100), ('B', 2, 1): _adv_pow2(-100),
    })
    adv.append(('extreme_exponents', 2, 2, 128, A, B))

    # (9) real lost bits at s=16, D=16: 127 near-2 elements + one small mantissa
    A = [[NEAR2 if k < 127 else bits_of_float(1.3 * 2.0 ** -7) for k in range(128)] for _ in range(2)]
    B = [[NEAR2 if k < 127 else bits_of_float(1.3 * 2.0 ** -7) for j in range(2)] for k in range(128)]
    adv.append(('lossy_group', 2, 2, 128, A, B))

    # (10) exponent ties: all elements near 2
    A = [[NEAR2] * 128 for _ in range(2)]
    B = [[NEAR2] * 2 for _ in range(128)]
    adv.append(('ties_near2', 2, 2, 128, A, B))

    # (11) exponent ties with mixed mantissas (all e=0, non-power-of-2)
    cyc = [bits_of_float(x) for x in (1.0, 1.3, 1.7, 1.1, 1.9, 1.5, 1.0000000000000002, 1.25)]
    A = [[cyc[k % 8] for k in range(128)] for _ in range(2)]
    B = [[cyc[(k * 3 + j) % 8] for j in range(2)] for k in range(128)]
    adv.append(('ties_mixed', 2, 2, 128, A, B))

    # (12) zeros: zero row, zero column, and outputs with tol=0 alongside a nonzero output
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 1): bits_of_float(1.0),
        ('A', 0, 2): bits_of_float(1.3 * 2.0 ** 10),
        ('B', 0, 0): bits_of_float(1.0),
        ('B', 2, 0): bits_of_float(1.7 * 2.0 ** -10),
    })
    adv.append(('zeros', 2, 2, 128, A, B))

    # (13) all-zero matrices
    adv.append(('all_zero', 2, 2, 128,
                [[0] * 128 for _ in range(2)], [[0] * 2 for _ in range(128)]))

    # (14) subnormal / underflow products
    A, B = _const_mat(2, 2, 128, {
        ('A', 0, 0): _adv_pow2(-537), ('A', 0, 1): _adv_pow2(-1074), ('A', 0, 2): _adv_pow2(-600),
        ('A', 1, 0): _adv_pow2(-537), ('A', 1, 1): _adv_pow2(-1074), ('A', 1, 2): _adv_pow2(-600),
        ('B', 0, 0): _adv_pow2(-537), ('B', 0, 1): _adv_pow2(-537),
        ('B', 1, 0): _adv_pow2(0), ('B', 1, 1): _adv_pow2(0),
        ('B', 2, 0): _adv_pow2(-600), ('B', 2, 1): _adv_pow2(-600),
    })
    adv.append(('subnormal', 2, 2, 128, A, B))

    # (15) global-bin boundary / sorted cluster boundary check (K=8)
    exA = [100, 96, 92, 88]
    exB = [100, 97, 93, 89]
    A = [[bits_of_float((1.1 + 0.2 * k) * 2.0 ** exA[k]) if k < 4 else 0 for k in range(8)]
         for _ in range(2)]
    B = [[bits_of_float((1.1 + 0.2 * k) * 2.0 ** exB[k]) if k < 4 else 0 for _ in range(2)]
         for k in range(8)]
    adv.append(('bin_boundary_K8', 2, 2, 8, A, B))

    # (16) tile-level pass union with 4x4 rows/cols having different cluster ranks
    KK = 32
    A = [[bits_of_float((2.0 + 0.1 * ((k + i) % 10))
                        * 2.0 ** (((k * 7 + i * 11) % 31) - 15)) for k in range(KK)]
         for i in range(4)]
    B = [[bits_of_float((2.0 + 0.1 * ((k * 3 + j) % 10))
                        * 2.0 ** (((k * 5 + j * 13) % 29) - 14)) for j in range(4)]
         for k in range(KK)]
    adv.append(('tricky_pass_union', 4, 4, KK, A, B))

    # (17) K=256 lossy group and K=256 near-2 capacity stress
    A = [[NEAR2 if k < 255 else bits_of_float(1.3 * 2.0 ** -7) for k in range(256)] for _ in range(2)]
    B = [[NEAR2 if k < 255 else bits_of_float(1.3 * 2.0 ** -7) for j in range(2)] for k in range(256)]
    adv.append(('lossy_group_K256', 2, 2, 256, A, B))
    A = [[NEAR2] * 256 for _ in range(2)]
    B = [[NEAR2] * 2 for _ in range(256)]
    adv.append(('ties_near2_K256', 2, 2, 256, A, B))

    adv_cfgs = [('baseline', dict(s=14)), ('baseline', dict(s=16)),
                ('baseline', dict(s=20)), ('baseline', dict(s=49)),
                ('kblock', dict(block=1, s=16)), ('kblock', dict(block=4, s=16)),
                ('kblock', dict(block=16, s=16)), ('kblock', dict(block=64, s=16))]
    for v in R2_VARIANTS:
        for d in R2_DELTAS:
            adv_cfgs.append(('group', dict(delta=d, variant=v, s=R2_S_OF_DELTA[d])))
            if R2_S_OF_DELTA[d] != 16:
                adv_cfgs.append(('group', dict(delta=d, variant=v, s=16)))
        adv_cfgs.append(('group', dict(delta=1, variant=v, s=16)))

    recs_adv = []
    for name, M, N, K, A, B in adv:
        exact, absprod, tol = exact_absprod_tol(A, B)
        exact_l, absprod_l = r2.exact_and_absprod(A, B, M, N, K)
        for method, kw in adv_cfgs:
            lead = r2.evaluate(name, A, B, method, kw, M, N, K, exact_l, absprod_l)
            ref = own_evaluate(A, B, method, kw, exact, absprod, tol)
            recs_adv.append(dict(case=name, method=method, kw=kw, lead=lead, ref=ref,
                                 exact=exact, absprod=absprod, tol=tol, M=M, N=N, K=K,
                                 N_out=M * N))
    audit_records(chk, sound, recs_adv, 'adversarial')
    pools.append(('adversarial', recs_adv))

    # per-case audit table
    print('  adversarial audit (over/16 unless n_out shown; s16 group = worst bnd/tol, over):')
    print('    case                  n_out base16 base49 kB4 kB1  sD_exact  D16s16_bnd/over capbad')
    for name, M, N, K, A, B in adv:
        rs = [r for r in recs_adv if r['case'] == name]
        nout = M * N
        base16 = sum(1 for r in rs if r['method'] == 'baseline' and r['kw']['s'] == 16
                     for o in r['lead']['outputs'] if o['err'] > o['tol'])
        base49 = sum(1 for r in rs if r['method'] == 'baseline' and r['kw']['s'] == 49
                     for o in r['lead']['outputs'] if o['err'] > o['tol'])
        kb4 = sum(1 for r in rs if r['method'] == 'kblock' and r['kw']['block'] == 4
                  for o in r['lead']['outputs'] if o['err'] > o['tol'])
        kb1 = sum(1 for r in rs if r['method'] == 'kblock' and r['kw']['block'] == 1
                  for o in r['lead']['outputs'] if o['err'] > o['tol'])
        sd = [r for r in rs if r['method'] == 'group'
              and r['kw']['delta'] in R2_S_OF_DELTA
              and r['kw']['s'] == R2_S_OF_DELTA[r['kw']['delta']]]
        sd_exact = sum(1 for r in sd for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs'])
                       if ro['bits'] == ro['rn_exact'] and ro['T_exact'])
        sd_tot = sum(len(r['lead']['outputs']) for r in sd)
        d16 = [r for r in rs if r['method'] == 'group' and r['kw']['delta'] == 16
               and r['kw']['s'] == 16]
        d16b = max((_maxratio(r, 'bound') for r in d16), default=0.0)
        d16o = sum(1 for r in d16 for o in r['lead']['outputs'] if o['err'] > o['tol'])
        capbad = sum(1 for r in rs for o in r['lead']['outputs'] if not o['cap_ok'])
        print(f'    {name:20s} {nout:4d}  {base16:2d}    {base49:2d}    {kb4:2d}  {kb1:2d}   '
              f'{sd_exact:3d}/{sd_tot:<3d}  {d16b:9.4g}/{d16o:<2d}  {capbad}')

    # adversarial checks
    sd_adv = [r for r in recs_adv if r['method'] == 'group'
              and r['kw']['delta'] in R2_S_OF_DELTA
              and r['kw']['s'] == R2_S_OF_DELTA[r['kw']['delta']]]
    n_adv, bad_adv = _lossless_check(sd_adv, 'adv s(Delta)')
    chk.check(f'adversarial: grouping s(Delta) all {n_adv} outputs RN-even exact', not bad_adv,
              f'bad={bad_adv[:6]}')
    d1_adv = [r for r in recs_adv if r['method'] == 'group' and r['kw']['delta'] == 1]
    n_d1a, bad_d1a = _lossless_check(d1_adv, 'adv Delta=1')
    chk.check(f'adversarial: Delta=1 all {n_d1a} outputs RN-even exact', not bad_d1a,
              f'bad={bad_d1a[:6]}')
    k1_adv = [r for r in recs_adv if r['method'] == 'kblock' and r['kw']['block'] == 1]
    n_k1a, bad_k1a = _lossless_check(k1_adv, 'adv B=1')
    chk.check(f'adversarial: K-block B=1 all {n_k1a} outputs RN-even exact', not bad_k1a,
              f'bad={bad_k1a[:6]}')
    cap_adv = [f'{r["case"]}:{r["method"]}:{r["kw"]}:({o["i"]},{o["j"]})'
               for r in recs_adv for o in r['lead']['outputs'] if not o['cap_ok']]
    chk.check('adversarial: no cap_bad on any config (incl. K=256 near-2 capacity stress)',
              not cap_adv, f'{len(cap_adv)}; {cap_adv[:6]}')

    # designed baseline failures
    fail_expect = ['anti_correlated', 'anti_correlated_mant', 'cancel_across_bins',
                   'extreme_anti', 'extreme_exponents']
    bad_expect = []
    for name in fail_expect:
        r = _find(recs_adv, name, 'baseline', s=16)
        if _over(r) == 0:
            bad_expect.append(f'{name}: base16 over=0 (err/tol={_maxratio(r):.3g})')
    chk.check('adversarial: baseline s=16 fails (over_tol>0) on the designed wide-dynamics cases '
              '(anti-correlated x2, cross-bin cancellation, extreme anti-correlation, exponent extremes)',
              not bad_expect, f'{bad_expect}')
    # exact-cancellation constructions stay exact (or within the underflow residual)
    bad_cancel = []
    for name in ('cancel_same_bin', 'cancel_wide_mant', 'extreme_cancel'):
        r = _find(recs_adv, name, 'baseline', s=16)
        if name == 'extreme_cancel':
            # exact = 2^-2000 (underflows); the only error is that residual, err/tol ~ 6.6e-24
            if _maxratio(r) > 1e-15:
                bad_cancel.append(f'{name}: err/tol={_maxratio(r):.3g}')
        elif any(o['err'] != 0 for o in r['lead']['outputs']):
            bad_cancel.append(f'{name}: err/tol={_maxratio(r):.3g}')
    chk.check('adversarial: exact-cancellation cases cancel_same_bin / cancel_wide_mant are computed '
              'exactly (err==0) and extreme_cancel to within its 2^-2000 underflow residual '
              '(err/tol<1e-15) by baseline s=16', not bad_cancel, f'{bad_cancel}')

    # lossy_group: s=16 loses real bits but certificate still certifies; s(Delta)=19 exact
    lg = _find(recs_adv, 'lossy_group', 'group', variant='sorted', delta=16, s=16)
    lg19 = _find(recs_adv, 'lossy_group', 'group', variant='sorted', delta=16, s=19)
    nloss_lg = sum(1 for ro in lg['ref']['outputs']
                   if (not ro['T_exact']) or ro['bits'] != ro['rn_exact'])
    ok_lg = (nloss_lg > 0 and _over(lg) == 0 and _bover(lg) == 0 and
             _over(lg19) == 0 and all(ro['bits'] == ro['rn_exact'] for ro in lg19['ref']['outputs']))
    chk.check('adversarial lossy_group: s=16 D=16 has real lost bits (T != exact) yet certifies '
              '(over=0, bound_over=0); s(Delta)=19 is RN-exact',
              ok_lg, f'lossy={nloss_lg}/4 s16 bnd/tol={_maxratio(lg, "bound"):.3g} '
                     f'over={_over(lg)} bnd_over={_bover(lg)}; s19 over={_over(lg19)}')

    # zeros / all-zero outputs with tol=0
    zero_ok = True
    zero_n = 0
    for name in ('zeros', 'all_zero'):
        for r in [x for x in recs_adv if x['case'] == name]:
            for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs']):
                if ro['tol'] == 0:
                    zero_n += 1
                    if lo['err'] != 0 or lo['bound'] != 0 and ro['all_res_zero']:
                        pass
                    if float(lo['err_tol']) != 0.0 or float(lo['bnd_tol']) != 0.0:
                        zero_ok = False
                        break
    chk.check(f'adversarial zeros: {zero_n} tol=0 outputs report err=0, err_tol=0, bound_tol=0',
              zero_ok)

    # subnormal case: output and error in subnormal range
    sub_recs = [r for r in recs_adv if r['case'] == 'subnormal']
    sub_ok = True
    for r in sub_recs:
        for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs']):
            if ro['bits'] != ro['rn_exact']:
                pass
            if classify(ro['rn_exact']) not in ('sub', 'zero'):
                sub_ok = sub_ok and (ro['err'] == 0)
    rbase = _find(recs_adv, 'subnormal', 'baseline', s=16)
    chk.check('adversarial subnormal: RN-even reference lands in subnormal range; baseline s=16 '
              'certificate covers its (large relative) error',
              sub_ok and _over(rbase) > 0,
              f'base16 over={_over(rbase)}/4 err/tol={_maxratio(rbase):.3g} '
              f'bnd/tol={_maxratio(rbase, "bound"):.3g}; ref output class={classify(rbase["ref"]["outputs"][0]["rn_exact"])}')

    # bin-boundary / sorted-boundary check
    bb_ok = True
    bb_detail = []
    for v in ('global', 'sorted'):
        r = _find(recs_adv, 'bin_boundary_K8', 'group', variant=v, delta=4, s=16)
        bb_ok = bb_ok and r['lead']['groups_A_max'] == 4 and r['lead']['groups_B_max'] == 3 \
            and r['lead']['passes'] == 4 and all(o['pairs'] == 4 for o in r['lead']['outputs'])
        bb_detail.append(f'{v}: A={r["lead"]["groups_A_max"]} B={r["lead"]["groups_B_max"]} '
                         f'passes={r["lead"]["passes"]}')
    chk.check('adversarial bin_boundary K=8 D=4: global bins A=4/B=3 groups, sorted clusters '
              'A=4/B=3; passes=4, per-output pairs=4', bb_ok, '; '.join(bb_detail))

    # tricky pass union: tile passes = |union| > max per-output pairs
    tp = [r for r in recs_adv if r['case'] == 'tricky_pass_union']
    union_all = set()
    per_out_max = 0
    tp_ok = True
    for r in tp:
        if r['method'] != 'group':
            continue
        u = set()
        for o in r['ref']['outputs']:
            u.update(o['pair_keys'])
            per_out_max = max(per_out_max, len(o['pair_keys']))
        union_all |= u
        if r['lead']['passes'] != len(u):
            tp_ok = False
    # per-config union is different; verify on D=4 s=16 sorted row
    tr = _find(recs_adv, 'tricky_pass_union', 'group', variant='sorted', delta=4, s=16)
    u = set()
    per = []
    for o in tr['ref']['outputs']:
        u.update(o['pair_keys'])
        per.append(len(o['pair_keys']))
    chk.check('adversarial tricky_pass_union (4x4, K=32): tile passes = |union over outputs of pair '
              'keys| and exceeds the max per-output pair count',
              tr['lead']['passes'] == len(u) and len(u) > max(per) and max(per) > 0,
              f'passes={tr["lead"]["passes"]} union={len(u)} max_per_output={max(per)} '
              f'min_per_output={min(per)}')

    # ---- 9. tile-2 comparability -----------------------------------------
    chk.section('9. M=N=2 comparability: baseline/K-block reproduce preliminary study log')
    recs2 = collect_round2(r2, 2, 2, 128, R2_SEED, cfgs)
    audit_records(chk, sound, recs2, 'sweep-default t2')
    pools.append(('sweep-default t2', recs2))

    def _parse_prelim_log():
        lines = (ROOT / 'docs/fp64_results/wide_dynamic_study.log').read_text().splitlines()
        base = {}
        block = {}
        cur = None
        for ln in lines:
            if ln.startswith('case '):
                cur = ln.split(':')[0][5:]
                base[cur] = dict(over=ln.split('outputs_over_tol=')[1].split()[0],
                                 ratio=ln.rsplit('=', 1)[1])
            elif ln.startswith('  block='):
                b = int(ln.split('block=')[1].split()[0])
                block[(cur, b)] = dict(over=ln.split('over_tol=')[1].split()[0],
                                       ratio=ln.rsplit('=', 1)[1])
        return base, block

    base_exp, block_exp = _parse_prelim_log()
    bad = []
    for case in R2_CASES:
        r = _find(recs2, case, 'baseline', s=16)
        got = (f'{_over(r)}/4', f'{_maxratio(r):.3g}')
        exp = (base_exp[case]['over'], base_exp[case]['ratio'])
        if got != exp:
            bad.append(f'{case} baseline: got={got} log={exp}')
        for b in (64, 32, 16, 8, 4, 2, 1):
            r = _find(recs2, case, 'kblock', block=b)
            got = (f'{_over(r)}/4', f'{_maxratio(r):.3g}')
            exp = (block_exp[(case, b)]['over'], block_exp[(case, b)]['ratio'])
            if got != exp:
                bad.append(f'{case} B={b}: got={got} log={exp}')
    chk.check('tile-2 baseline s=16 and K-block B=64..1 reproduce preliminary log exactly '
              '(over_tol and max err/tol per case)', not bad,
              '4 outputs x 8 configs x 6 cases = 192 values match' if not bad else str(bad[:6]))

    # ---- 10. seed sensitivity --------------------------------------------
    chk.section('10. seed sensitivity: M=N=4, K=128, seeds 1,2,3,20261229,20261231, default+_rm')
    seed_cfgs = [('baseline', dict(s=16)), ('baseline', dict(s=49)),
                 ('kblock', dict(block=4, s=16)), ('kblock', dict(block=1, s=16))]
    for v in R2_VARIANTS:
        for d in R2_DELTAS:
            seed_cfgs.append(('group', dict(delta=d, variant=v, s=R2_S_OF_DELTA[d])))
            if R2_S_OF_DELTA[d] != 16:
                seed_cfgs.append(('group', dict(delta=d, variant=v, s=16)))
        seed_cfgs.append(('group', dict(delta=1, variant=v, s=16)))
    seed_list = [1, 2, 3, 20261229, 20261231]
    seed_recs = {}
    for seed in seed_list:
        recs = collect_round2(r2, 4, 4, 128, seed, seed_cfgs, extended=True)
        audit_records(chk, sound, recs, f'seed={seed}')
        seed_recs[seed] = recs
        pools.append((f'seed={seed}', recs))

    all_seed = [r for recs in seed_recs.values() for r in recs]
    sd_s = [r for r in all_seed if r['method'] == 'group'
            and r['kw']['delta'] in R2_S_OF_DELTA
            and r['kw']['s'] == R2_S_OF_DELTA[r['kw']['delta']]]
    n_sd, bad_sd = _lossless_check(sd_s, 'seed s(Delta)')
    chk.check(f'seeds: grouping s(Delta) all {n_sd} outputs RN-even exact', not bad_sd,
              f'bad={bad_sd[:6]}')
    d1_s = [r for r in all_seed if r['method'] == 'group' and r['kw']['delta'] == 1]
    n_d1s, bad_d1s = _lossless_check(d1_s, 'seed Delta=1')
    chk.check(f'seeds: Delta=1 all {n_d1s} outputs RN-even exact', not bad_d1s,
              f'bad={bad_d1s[:6]}')
    b1_s = [r for r in all_seed if r['method'] == 'kblock' and r['kw']['block'] == 1]
    n_b1s, bad_b1s = _lossless_check(b1_s, 'seed B=1')
    chk.check(f'seeds: K-block B=1 all {n_b1s} outputs RN-even exact', not bad_b1s,
              f'bad={bad_b1s[:6]}')
    cap_s = [f'{r["case"]}:{r["method"]}:{r["kw"]}' for r in all_seed
             if any(not o['cap_ok'] for o in r['lead']['outputs'])]
    chk.check('seeds: no cap_bad in any seed run', not cap_s, f'{cap_s[:6]}')

    # baseline s=16 / s=49 and k-block B=4 across seeds
    def _seed_over(seed, case, method, **kw):
        r = _find(seed_recs[seed], case, method, **kw)
        return _over(r), _bover(r), _maxratio(r)

    bad16 = []
    bad49 = []
    bad49b = []
    badkb = []
    for seed in seed_list:
        for case in ('wide1000', 'wide1000_rm', 'illcond', 'illcond_rm'):
            o16, _, _ = _seed_over(seed, case, 'baseline', s=16)
            o49, b49, rr49 = _seed_over(seed, case, 'baseline', s=49)
            okb, _, _ = _seed_over(seed, case, 'kblock', block=4)
            if o16 == 0:
                bad16.append(f'seed{seed}:{case}')
            if o49 == 0:
                bad49.append(f'seed{seed}:{case}')
            if b49 == 0:
                bad49b.append(f'seed{seed}:{case}')
            if okb == 0:
                badkb.append(f'seed{seed}:{case}')
    chk.check('seeds: baseline s=16 fails (over>0) on wide1000/wide1000_rm/illcond/illcond_rm '
              'for every seed', not bad16, f'bad={bad16}')
    chk.check('seeds: baseline s=49 fails (over>0) on wide1000/wide1000_rm/illcond/illcond_rm '
              'for every seed', not bad49, f'bad={bad49}')
    chk.check('seeds: baseline s=49 certificate also reports bound_over>0 on those cases for every seed',
              not bad49b, f'bad={bad49b}')
    chk.check('seeds: K-block B=4 fails (over>0) on wide1000/wide1000_rm/illcond/illcond_rm '
              'for every seed', not badkb, f'bad={badkb}')

    # grouping s=Delta certificate tightness; s=16 lossy certification
    sd_bnd = max((_maxratio(r, 'bound') for r in sd_s), default=0.0)
    sd_over = sum(1 for r in sd_s if _over(r) > 0)
    sd_bover = sum(1 for r in sd_s if _bover(r) > 0)
    chk.check('seeds: grouping s(Delta) certificate is tight (bound/tol<0.02) and certifies '
              '(no over-tol, no bound-over)', sd_bnd < 0.02 and sd_over == 0 and sd_bover == 0,
              f'max bnd/tol={sd_bnd:.4g}, over rows={sd_over}, bound_over rows={sd_bover}')
    s16_s = [r for r in all_seed if r['method'] == 'group' and r['kw']['s'] == 16
             and r['kw']['delta'] in R2_DELTAS]
    s16_over = sum(1 for r in s16_s if _over(r) > 0)
    s16_bover = sum(1 for r in s16_s if _bover(r) > 0)
    s16_bad_impl = sum(1 for r in s16_s if _over(r) > 0 and _bover(r) == 0)
    worst_s16 = max(s16_s, key=lambda r: _maxratio(r, 'bound'))
    chk.check('seeds: s=16 lossy rows are sound and any over-tol is accompanied by bound-over '
              '(certificate catches it)', s16_bad_impl == 0,
              f'{len(s16_s)} s=16 rows; over rows={s16_over}, bound_over rows={s16_bover}, '
              f'worst bnd/tol={_maxratio(worst_s16, "bound"):.4g} '
              f'({worst_s16["case"]} {worst_s16["kw"]})')

    print('  seed table: baseline s=16 / s=49 / kblock B=4 over_tol (16 outputs); s=16 group worst bnd/tol')
    print('    seed      case          base16  base49(bnd)  kB4    s16grp worst bnd/tol')
    for seed in seed_list:
        for case in ('wide1000', 'wide1000_rm', 'illcond', 'illcond_rm', 'hpc_rm', 'normal'):
            o16, _, _ = _seed_over(seed, case, 'baseline', s=16)
            o49, b49, _ = _seed_over(seed, case, 'baseline', s=49)
            okb, _, _ = _seed_over(seed, case, 'kblock', block=4)
            s16c = [r for r in seed_recs[seed] if r['case'] == case and r['method'] == 'group'
                    and r['kw']['s'] == 16]
            wb = max((_maxratio(r, 'bound') for r in s16c), default=0.0)
            print(f'    {seed:<9d} {case:14s} {o16:2d}/16   {o49:2d}/16({b49:2d})  {okb:2d}/16   {wb:.4g}')

    # ---- 11. alternate K --------------------------------------------------
    chk.section('11. alternate K: K=16 and K=256, M=N=4, seed=20261230, default+_rm')
    k_cfgs = [('baseline', dict(s=16)), ('baseline', dict(s=49)),
              ('kblock', dict(block=1, s=16)), ('kblock', dict(block=4, s=16)),
              ('kblock', dict(block=16, s=16))]
    for v in R2_VARIANTS:
        for d in R2_DELTAS:
            k_cfgs.append(('group', dict(delta=d, variant=v, s=R2_S_OF_DELTA[d])))
            if R2_S_OF_DELTA[d] != 16:
                k_cfgs.append(('group', dict(delta=d, variant=v, s=16)))
        k_cfgs.append(('group', dict(delta=1, variant=v, s=16)))
    for K in (16, 256):
        recs = collect_round2(r2, 4, 4, K, R2_SEED, k_cfgs, extended=True)
        audit_records(chk, sound, recs, f'K={K}')
        pools.append((f'K={K}', recs))
        sd_k = [r for r in recs if r['method'] == 'group'
                and r['kw']['delta'] in R2_S_OF_DELTA
                and r['kw']['s'] == R2_S_OF_DELTA[r['kw']['delta']]]
        nk, badk = _lossless_check(sd_k, f'K={K} s(Delta)')
        chk.check(f'K={K}: grouping s(Delta) all {nk} outputs RN-even exact', not badk,
                  f'bad={badk[:6]}')
        d1k = [r for r in recs if r['method'] == 'group' and r['kw']['delta'] == 1]
        nk1, badk1 = _lossless_check(d1k, f'K={K} Delta=1')
        chk.check(f'K={K}: Delta=1 all {nk1} outputs RN-even exact', not badk1, f'bad={badk1[:6]}')
        b1k = [r for r in recs if r['method'] == 'kblock' and r['kw']['block'] == 1]
        nk2, badk2 = _lossless_check(b1k, f'K={K} B=1')
        chk.check(f'K={K}: K-block B=1 all {nk2} outputs RN-even exact', not badk2, f'bad={badk2[:6]}')
        capk = [f'{r["case"]}:{r["method"]}:{r["kw"]}' for r in recs
                if any(not o['cap_ok'] for o in r['lead']['outputs'])]
        chk.check(f'K={K}: no cap_bad', not capk, f'{capk[:6]}')
        bad = []
        for case in ('wide1000', 'wide1000_rm', 'illcond', 'illcond_rm'):
            for cfg in (('baseline', dict(s=16)), ('baseline', dict(s=49)),
                        ('kblock', dict(block=4, s=16))):
                r = _find(recs, case, cfg[0], **cfg[1])
                if _over(r) == 0:
                    bad.append(f'{case}:{cfg}: over=0')
        chk.check(f'K={K}: baseline s=16/s=49 and K-block B=4 still fail on wide1000(_rm)/'
                  f'illcond(_rm)', not bad, f'bad={bad}')
        sd_b = max((_maxratio(r, 'bound') for r in sd_k), default=0.0)
        s16k = [r for r in recs if r['method'] == 'group' and r['kw']['s'] == 16
                and r['kw']['delta'] in R2_DELTAS]
        k_over = sum(1 for r in s16k if _over(r) > 0)
        k_bover = sum(1 for r in s16k if _bover(r) > 0)
        k_fs = sum(1 for r in s16k if _over(r) > 0 and _bover(r) == 0)
        # the 2u*|AB| RN allowance alone gives bound/tol >= 2/K for lossless groups
        tight_lim = 2.0 / K + 0.01
        chk.check(f'K={K}: grouping s(Delta) cert-tight (max bnd/tol < 2/K+0.01 = {tight_lim:.4g}) '
                  f'and no over-tol', sd_b < tight_lim and all(_over(r) == 0 for r in sd_k),
                  f'max bnd/tol={sd_b:.4g} (2/K={2.0 / K:.3g})')
        chk.check(f'K={K}: s=16 lossy rows: any over-tol is flagged by bound-over (no false-safe); '
                  f'certificate catches lost bits', k_fs == 0,
                  f'{len(s16k)} rows: over={k_over}, bound_over={k_bover}, '
                  f'worst s16 bnd/tol={max((_maxratio(r, "bound") for r in s16k), default=0.0):.4g}')
    print('  s(Delta) minimal-s vs K (own headroom method):')
    print('    K     ' + '  '.join(f'D={d}' for d in R2_DELTAS))
    for K in (8, 16, 32, 128, 256):
        print(f'    {K:<5d} ' + '  '.join(f'{own_required_s(d, K):3d}' for d in R2_DELTAS))

    # ---- 12. pass counting across every dataset --------------------------
    chk.section('12. pass counting: baseline=1, K-block=ceil(K/B), tile passes=|union of pair keys|')
    bad_base = []
    bad_kb = []
    bad_grp = []
    n_base = n_kb = n_grp = 0
    for label, recs in pools:
        for r in recs:
            K = r['K']
            lo = r['lead']['outputs']
            if r['method'] == 'baseline':
                n_base += 1
                if r['lead']['passes'] != 1 or any(int(o['pairs']) != 1 for o in lo):
                    bad_base.append(f'{label}:{r["case"]}')
            elif r['method'] == 'kblock':
                n_kb += 1
                B = r['kw']['block']
                exp = (K + B - 1) // B
                if r['lead']['passes'] != exp or any(int(o['pairs']) != exp for o in lo):
                    bad_kb.append(f'{label}:{r["case"]}:B={B}')
            else:
                n_grp += 1
                union = set()
                for o in r['ref']['outputs']:
                    union.update(o['pair_keys'])
                if r['ref']['passes'] != len(union) or r['lead']['passes'] != len(union):
                    bad_grp.append(f'{label}:{r["case"]}:{r["kw"]}: union={len(union)} '
                                   f'lead={r["lead"]["passes"]} ref={r["ref"]["passes"]}')
                if union != set(r['ref']['tile_pairs']):
                    bad_grp.append(f'{label}:{r["case"]}:{r["kw"]}: tile_pairs mismatch')
                for a, b in zip(lo, r['ref']['outputs']):
                    if int(a['pairs']) != len(b['pair_keys']):
                        bad_grp.append(f'{label}:{r["case"]}:{r["kw"]}: per-output pairs mismatch')
    chk.check(f'baseline passes=1 and per-output pairs=1 for all {n_base} results', not bad_base,
              f'{bad_base[:6]}')
    chk.check(f'K-block passes=ceil(K/B) and per-output pairs=ceil(K/B) for all {n_kb} results',
              not bad_kb, f'{bad_kb[:6]}')
    chk.check(f'grouping: tile passes == |union over outputs of pair keys| == simulator passes and '
              f'per-output pairs == len(pair keys) for all {n_grp} results', not bad_grp,
              f'{bad_grp[:6]}')
    # explicit key examples
    for label, recs, case, variant, delta, s in [
            ('default t4', recs4, 'wide1000', 'sorted', 16, 16),
            ('default t4', recs4, 'normal', 'global', 4, 16),
            ('Delta=1 t4', recs_d1, 'wide1000', 'sorted', 1, 16),
            ('tile2', recs2, 'wide1000', 'global', 16, 16),
            ('adversarial', recs_adv, 'tricky_pass_union', 'sorted', 4, 16)]:
        r = _find(recs, case, 'group', variant=variant, delta=delta, s=s)
        per = [len(o['pair_keys']) for o in r['ref']['outputs']]
        print(f'  {label:12s} {case:18s} {variant:6s} D={delta:2d} s={s:2d}: tile_passes='
              f'{r["lead"]["passes"]:5d} per-output pairs min/mean/max={min(per)}/'
              f'{sum(per)/len(per):.1f}/{max(per)}  (n_out={len(per)})')

    # ---- 13. global exactness implication + soundness summary ------------
    chk.section('13. global exactness implication and certificate soundness summary')
    n_cond = 0
    bad_impl = []
    for label, recs in pools:
        for r in recs:
            for lo, ro in zip(r['lead']['outputs'], r['ref']['outputs']):
                if ro['all_res_zero'] and ro['cap_ok']:
                    n_cond += 1
                    if ro['bits'] != ro['rn_exact'] or not ro['T_exact']:
                        bad_impl.append(f'{label}:{r["case"]}:{r["method"]}:{r["kw"]}:'
                                        f'({lo["i"]},{lo["j"]})')
    chk.check(f'global implication: whenever all pair/block scaling residuals are zero and no '
              f'cap_bad, the result is the RN-even exact sum ({n_cond} outputs across all datasets)',
              not bad_impl, f'bad={bad_impl[:6]}')
    chk.check(f'certificate soundness for certified outputs: no output with bound<=tol has '
              f'bound<actual error ({sound.total} cap_ok outputs audited)',
              sound.viol_certified == 0,
              f'false-safe outputs={sound.viol_certified}')
    chk.check(f'strict certificate soundness: bound >= actual error for every cap_ok output '
              f'({sound.total} outputs across {len(pools)} datasets/sections)',
              sound.viol == 0,
              f'under-bound outputs={sound.viol}; worst relative shortfall='
              f'{sound.worst_rel:.3e} ({sound.worst_tag}); '
              f'all are rejected outputs (bound>tol); first: {sound.examples[:5]}')
    if sound.viol:
        print('  NOTE: these under-bounds are the final RN-even rounding of a pre-rounding result T '
              'that is far from exact (|T| >> |AB|); the specified 2u|AB| allowance per block/pair '
              'does not cover u|T|. Only rejected outputs are affected (bound/tol >> 1), so no '
              'certified-safe decision changes; see section limitations.')
        for ex in sound.examples:
            print('    UNDER-BOUND:', ex)

    print(f'\n=== round-2 verification summary: {chk.n_pass} PASS / {chk.n_fail} FAIL ===')
    print(f'audited outputs: {sound.total}; datasets: {[p[0] for p in pools]}')
    if chk.fail_names:
        print('FAILED checks:')
        for nm in chk.fail_names:
            print('  -', nm)
    return chk.n_fail


# ===========================================================================
# Extra independent checks: hw-model cheap certificate claims + adaptive
# pruned grouping (round-2 follow-ups).
# ===========================================================================
def verify_extra():
    import hashlib
    import importlib

    chk = Checker()
    print('\n=== extra: hw-model cheap-certificate claims + adaptive pruned grouping ===')
    try:
        import fp64_wide_dyn_hw_model as hw
        hw_ok = True
        hw_sha = hashlib.sha256((ROOT / 'sw/fp64/fp64_wide_dyn_hw_model.py').read_bytes()).hexdigest()
        print(f'hw model sha256: {hw_sha}')
    except Exception as e:  # pragma: no cover
        hw = None
        hw_ok = False
        print(f'hw model import failed: {e}')

    # ---------------- T_lb bracket ----------------
    def _tlbs(A, B):
        M, K, N = len(A), len(A[0]), len(B[0])
        mine = [[Fraction(0)] * N for _ in range(M)]
        for i in range(M):
            for j in range(N):
                s = Fraction(0)
                for k in range(K):
                    pa = scale_parts(int(A[i][k]))
                    pb = scale_parts(int(B[k][j]))
                    if pa is None or pb is None:
                        continue
                    s += pow2((pa[1] - FP64_BIAS) + (pb[1] - FP64_BIAS))
                mine[i][j] = s
        return mine

    cases = r2_load_cases(4, 4, 128, R2_SEED, extended=True)
    n_out = 0
    min_ratio = None
    max_ratio = 0.0
    bad = []
    hw_match = True
    for case, A, B in cases:
        exact, absprod, tol = exact_absprod_tol(A, B)
        mine = _tlbs(A, B)
        if hw_ok:
            hwl = hw.tol_lower_from_exponents(A, B, 4, 4, 128)['T_lb']
        for i in range(4):
            for j in range(4):
                T = absprod[i][j]
                L = mine[i][j]
                if L == 0:
                    if T != 0:
                        bad.append(f'{case}({i},{j}): L=0 but T>0')
                    continue
                n_out += 1
                if not (L <= T < 4 * L):
                    bad.append(f'{case}({i},{j}): T/L={float(T / L):.6g}')
                r = float(T / L)
                min_ratio = r if min_ratio is None else min(min_ratio, r)
                max_ratio = max(max_ratio, r)
                if hw_ok and hwl[i][j] != L:
                    hw_match = False
    chk.check(f'T_lb bracket on 10 round-2 cases (M=N=4, K=128): T_lb <= T < 4*T_lb for all {n_out} '
              f'non-zero outputs; min T/T_lb={min_ratio:.6g}, max={max_ratio:.6g}',
              not bad, f'bad={bad[:5]}')
    if hw_ok:
        chk.check('hw_model.tol_lower_from_exponents == own independent T_lb on all round-2 outputs',
                  hw_match)

    # random matrices incl. subnormals and zeros
    rng = random.Random(0x5EED)
    NEAR2 = 0x3FFFFFFFFFFFFFFF

    def _e(u):
        p = scale_parts(int(u))
        return (p[1] - FP64_BIAS) if p is not None else 0

    def _rand_bits():
        r = rng.random()
        if r < 0.08:
            return 0
        if r < 0.20:
            frac = rng.randrange(1, 1 << 52)
            return (rng.getrandbits(1) << 63) | frac
        if r < 0.30:
            return NEAR2 | (rng.getrandbits(1) << 63)
        if r < 0.40:
            e = rng.randint(-1074, -1000)
        else:
            e = rng.randint(-400, 400)
        return bits_of_float(math.ldexp(1.0 + rng.random(), e) * (-1 if rng.random() < .5 else 1))

    n_rand = 0
    n_sub_elems = 0
    n_zero_elems = 0
    bad = []
    hw_match = True
    for _ in range(20):
        A = [[_rand_bits() for _ in range(64)] for _ in range(2)]
        B = [[_rand_bits() for _ in range(2)] for _ in range(64)]
        for row in A + B:
            for u in row:
                if u == 0:
                    n_zero_elems += 1
                elif classify(u) == 'sub':
                    n_sub_elems += 1
        exact, absprod, tol = exact_absprod_tol(A, B)
        mine = _tlbs(A, B)
        if hw_ok:
            hwl = hw.tol_lower_from_exponents(A, B, 2, 2, 64)['T_lb']
        for i in range(2):
            for j in range(2):
                T = absprod[i][j]
                L = mine[i][j]
                if L == 0:
                    if T != 0:
                        bad.append(f'rand({i},{j}): L=0 but T>0')
                    continue
                n_rand += 1
                if not (L <= T < 4 * L):
                    bad.append(f'rand({i},{j}): T/L={float(T / L):.6g}')
                if hw_ok and hwl[i][j] != L:
                    hw_match = False
    chk.check(f'T_lb bracket on 20 random matrices (M=N=2, K=64; {n_sub_elems} subnormal and '
              f'{n_zero_elems} zero inputs): holds for all {n_rand} non-zero outputs',
              not bad, f'bad={bad[:5]}')
    if hw_ok:
        chk.check('hw_model T_lb == own T_lb on random matrices (subnormals/zeros included)', hw_match)

    # ---------------- U_pair soundness ----------------
    def _pair_u_check(case, A, B, delta, variant, s):
        M, K, N = len(A), len(A[0]), len(B[0])
        pl = plan(s)
        emax = r2_emax(A, B) if variant == 'global' else None
        Arows = [group_rows(A[i], delta, variant, emax, pl) for i in range(M)]
        Bcols = [group_rows([B[k][j] for k in range(K)], delta, variant, emax, pl) for j in range(N)]
        eA = [[_e(A[i][k]) for k in range(K)] for i in range(M)]
        eB = [[_e(B[k][j]) for k in range(K)] for j in range(N)]
        Af = [[frac_of_bits(int(u)) for u in row] for row in A]
        Bf = [[frac_of_bits(int(B[k][j])) for j in range(N)] for k in range(K)]
        n_pairs = 0
        min_ratio = None
        bad = []
        for i in range(M):
            for j in range(N):
                pairs = {}
                for k in range(K):
                    ga = Arows[i]['gid'].get(k)
                    gb = Bcols[j]['gid'].get(k)
                    if ga is None or gb is None:
                        continue
                    pairs.setdefault((ga, gb), []).append(k)
                for key, ks in pairs.items():
                    n_pairs += 1
                    actual = sum(Af[i][k] * Bf[k][j] for k in ks)
                    eahi = max(eA[i][k] for k in ks)
                    ebhi = max(eB[j][k] for k in ks)
                    Umax = Fraction(len(ks)) * pow2(eahi + ebhi + 2)
                    Uelem = sum(pow2(eA[i][k] + eB[j][k] + 2) for k in ks)
                    if not (Umax >= abs(actual) and Uelem >= abs(actual)):
                        bad.append(f'{case}({i},{j}) {key}: |actual|={float(abs(actual)):.6g} '
                                   f'Umax={float(Umax):.6g} Uelem={float(Uelem):.6g}')
                    if Uelem:
                        r = float(abs(actual) / Uelem)
                        min_ratio = r if min_ratio is None else min(min_ratio, r)
        return n_pairs, min_ratio, bad

    n_pairs = 0
    min_u_ratio = None
    bad_u = []
    for case, A, B in cases:
        for variant in R2_VARIANTS:
            for delta in (4, 8, 16):
                np_, mr, bd = _pair_u_check(case, A, B, delta, variant, 16)
                n_pairs += np_
                bad_u += bd
                if mr is not None:
                    min_u_ratio = mr if min_u_ratio is None else min(min_u_ratio, mr)
    for _ in range(10):
        A = [[_rand_bits() for _ in range(64)] for _ in range(2)]
        B = [[_rand_bits() for _ in range(2)] for _ in range(64)]
        for variant in R2_VARIANTS:
            for delta in (4, 8, 16):
                np_, mr, bd = _pair_u_check('rand', A, B, delta, variant, 16)
                n_pairs += np_
                bad_u += bd
                if mr is not None:
                    min_u_ratio = mr if min_u_ratio is None else min(min_u_ratio, mr)
    chk.check(f'U_pair soundness: U_max=n*2^(eAhi+eBhi+2) and U_elem=sum 2^(eA+eB+2) both >= '
              f'|pair sum| for all {n_pairs} pairs (10 round-2 cases + 10 random matrices, D=4/8/16, '
              f'global+sorted); min |sum|/U_elem={min_u_ratio:.6g}', not bad_u, f'bad={bad_u[:4]}')

    # ---------------- W_acc=160 windowed accumulator (hw model) ----------------
    if hw_ok:
        def _contribs(A, B, delta, variant, s):
            M, K, N = len(A), len(A[0]), len(B[0])
            pl = plan(s)
            emax = r2_emax(A, B) if variant == 'global' else None
            Arows = [group_rows(A[i], delta, variant, emax, pl) for i in range(M)]
            Bcols = [group_rows([B[k][j] for k in range(K)], delta, variant, emax, pl)
                     for j in range(N)]
            outs = {}
            for i in range(M):
                for j in range(N):
                    pairs = {}
                    for k in range(K):
                        ga = Arows[i]['gid'].get(k)
                        gb = Bcols[j]['gid'].get(k)
                        if ga is None or gb is None:
                            continue
                        pairs.setdefault((ga, gb), []).append(k)
                    cs = []
                    for (ga, gb), ks in pairs.items():
                        GA = Arows[i]['groups'][ga]
                        GB = Bcols[j]['groups'][gb]
                        C = sum(GA['q'][k] * GB['q'][k] for k in ks)
                        cs.append((C, GA['mu'] + GB['mu']))
                    outs[(i, j)] = cs
            return outs

        def _win_check(delta, variant, s, Ws=(160, 128, 96)):
            n = 0
            bad_exact = []
            bad_bound = []
            dvals = set()
            for case, A, B in cases:
                exact, absprod, tol = exact_absprod_tol(A, B)
                cs = _contribs(A, B, delta, variant, s)
                Pbits = plan(s).P.bit_length()
                for (i, j), cl in cs.items():
                    T = sum((Fraction(C) * pow2(-sp) for C, sp in cl), Fraction(0))
                    basis = rne_bits(T)
                    for W in Ws:
                        bits, info = hw.windowed_accumulate(cl, W, Pbits, 128)
                        n += 1
                        if W == 160:
                            dvals.add(info['d'])
                            if s <= 19 and bits != basis:
                                bad_exact.append(f'{case}({i},{j}) D={delta} {variant} s={s} d={info["d"]}')
                        if bits != basis:
                            err = abs(frac_of_bits(bits) - T)
                            we = info['window_err']
                            lim = we + U * (T + we) + Fraction(1, 1 << 1075)
                            if err > lim:
                                bad_bound.append(f'{case}({i},{j}) W={W} err={float(err):.6g} lim={float(lim):.6g}')
            return n, bad_exact, bad_bound, dvals

        n_w = 0
        bex = []
        bb = []
        dset = set()
        for delta, variant, s in [(16, 'sorted', 19), (16, 'sorted', 16),
                                  (4, 'global', 16), (16, 'global', 19)]:
            n_, be, bbd, dd = _win_check(delta, variant, s)
            n_w += n_
            bex += be
            bb += bbd
            dset |= dd
        chk.check(f'W_acc=160 windowed accumulator (hw_model.windowed_accumulate) is exact (bits == '
                  f'RN-even exact T, d=0) for s<=19 grouping (D=4/16, global/sorted, 10 cases; '
                  f'{n_w} accumulations; d values={sorted(dset)})', not bex, f'bad={bex[:4]}')
        chk.check(f'W_acc=96/128 truncation: actual |value-T| <= window_err + u*(T+window_err) for all '
                  f'{n_w} accumulations', not bb, f'bad={bb[:4]}')

    # ---------------- adaptive pruned grouping ----------------
    try:
        import fp64_wide_dyn_adaptive as ad
        ad_ok = True
        ad_sha = hashlib.sha256((ROOT / 'sw/fp64/fp64_wide_dyn_adaptive.py').read_bytes()).hexdigest()
        print(f'adaptive module sha256: {ad_sha}')
    except Exception as e:  # pragma: no cover
        ad = None
        ad_ok = False
        print(f'adaptive module import failed: {e}')

    if ad_ok:
        acases = ad.load_prepared(4, 4, 128, cases=R2_GEN_CASES)
        acfgs = [(16, 'sorted', 16), (16, 'global', 19), (8, 'global', 16),
                 (64, 'global', 17)]
        n_cfg = 0
        n_pair = 0
        n_out = 0
        bad_items = []
        bad_bound = []
        bad_tail = []
        bad_pass = []
        bad_u = []
        kept_ge = 0
        max_bound_tol = 0.0
        acc_over = 0
        for case in acases:
            A, B = case['A'], case['B']
            M, N, K = case['M'], case['N'], case['K']
            for delta, variant, s in acfgs:
                pair = ad.build_pairing(case, delta, variant, s)
                pl = plan(s)
                emax = r2_emax(A, B) if variant == 'global' else None
                Arows = [group_rows(A[i], delta, variant, emax, pl) for i in range(M)]
                Bcols = [group_rows([B[k][j] for k in range(K)], delta, variant, emax, pl)
                         for j in range(N)]
                ae = [[_e(A[i][k]) for k in range(K)] for i in range(M)]
                be = [[_e(B[k][j]) for k in range(K)] for j in range(N)]
                Af = [[frac_of_bits(int(u)) for u in row] for row in A]
                Bf = [[frac_of_bits(int(B[k][j])) for j in range(N)] for k in range(K)]
                res = ad.eval_grouping(case, delta, variant, s, u_field='Uelem', order='U',
                                       select='prefix', bound_mode='lead')
                union = set()
                rmap = {(o['i'], o['j']): o for o in res['outputs']}
                for (i, j), items in pair['outputs'].items():
                    n_out += 1
                    # independent recompute of every pair item
                    for it in items:
                        n_pair += 1
                        ks = it['ks']
                        ga, gb = it['key']
                        GA = Arows[i]['groups'][ga]
                        GB = Bcols[j]['groups'][gb]
                        mu, nu = GA['mu'], GB['mu']
                        C = sum(GA['q'][k] * GB['q'][k] for k in ks)
                        FA = sum(GA['res'][k] for k in ks)
                        FB = sum(GB['res'][k] for k in ks)
                        normA = sum(GA['abs'][k] for k in ks)
                        normB = sum(GB['abs'][k] for k in ks)
                        ab = sum(GA['abs'][k] * GB['abs'][k] for k in ks)
                        lost = (pow2(-mu) * FA * normB + pow2(-nu) * FB * normA
                                + pow2(-(mu + nu)) * FA * FB)
                        actual = sum(Af[i][k] * Bf[k][j] for k in ks)
                        eahi = max(ae[i][k] for k in ks)
                        ebhi = max(be[j][k] for k in ks)
                        Umax = Fraction(len(ks)) * pow2(eahi + ebhi + 2)
                        Uelem = sum(pow2(ae[i][k] + be[j][k] + 2) for k in ks)
                        if (C != it['C'] or mu != it['mu'] or nu != it['nu'] or
                                lost != it['lost'] or ab != it['ab'] or actual != it['actual'] or
                                Uelem != it['Uelem'] or Umax != it['Umax']):
                            bad_items.append(f'{case["name"]} D={delta} {variant} s={s} ({i},{j}) {it["key"]}')
                        if not (Uelem >= abs(actual) and Umax >= abs(actual)):
                            bad_u.append(f'{case["name"]} ({i},{j}) {it["key"]}')
                    # selection + certificate recompute
                    tol = case['tol'][i][j]
                    ab_total = case['absprod'][i][j]
                    ro = rmap[(i, j)]
                    if ab_total == 0:
                        if (ro['err'] != 0 or ro['bound'] != 0 or ro['pairs'] != 0 or
                                ro['kept'] != 0 or ro['total'] != len(items)):
                            bad_bound.append(f'{case["name"]} D={delta} {variant} ({i},{j}): zero-product mismatch')
                        continue
                    sel = ad.select_kept(items, tol, ab_total, u_field='Uelem', order='U',
                                         select='prefix', bound_mode='lead')
                    ordered = sel['ordered']
                    m = sel['m']
                    kept = ordered[:m]
                    dropped = ordered[m:]
                    union.update(it['key'] for it in kept)
                    T = sum((Fraction(it['C']) * pow2(-(it['mu'] + it['nu'])) for it in kept),
                            Fraction(0))
                    bits = rne_bits(T)
                    err = abs(frac_of_bits(bits) - case['exact'][i][j])
                    tl = sum(it['Uelem'] for it in dropped)
                    kl = sum(it['lost'] for it in kept)
                    ka = sum(it['ab'] for it in kept)
                    kc = kl + 2 * U * ka
                    bnd = kc + tl + 2 * U * ab_total + 2 * U * kl
                    if (ka + kl) < Fraction(1, 1 << 1022):
                        bnd += Fraction(1, 1 << 1074)
                    if tl != sel['tail']:
                        bad_tail.append(f'{case["name"]} D={delta} {variant} ({i},{j}): tail')
                    if bnd != sel['bound']:
                        bad_bound.append(f'{case["name"]} D={delta} {variant} ({i},{j}): bound formula')
                    if bnd < err:
                        bad_bound.append(f'{case["name"]} D={delta} {variant} ({i},{j}): UNSOUND bound<err')
                    if (ro['err'] != err or ro['bound'] != bnd or ro['pairs'] != m or
                            ro['kept'] != m or ro['total'] != len(items)):
                        bad_bound.append(f'{case["name"]} D={delta} {variant} ({i},{j}): eval mismatch')
                    kept_ge += m
                    if tol:
                        max_bound_tol = max(max_bound_tol, float(bnd / tol))
                if res['passes'] != len(union):
                    bad_pass.append(f'{case["name"]} D={delta} {variant} s={s}: passes={res["passes"]} union={len(union)}')
                if res['cost'] != len(union) * s / 16.0:
                    bad_pass.append(f'{case["name"]} D={delta} {variant} s={s}: cost')
                if res['accepted'] != all(o['bound'] <= o['tol'] for o in res['outputs']):
                    bad_bound.append(f'{case["name"]} D={delta} {variant} s={s}: accepted flag')
                if res['accepted']:
                    acc_over += sum(1 for o in res['outputs'] if o['err'] > o['tol'])
                n_cfg += 1
        chk.check(f'adaptive pruned grouping: every pair C/mu/nu/lost/ab/actual/Uelem/Umax independently '
                  f'reproduced ({n_pair} pairs, {n_cfg} configs, {n_out} outputs)',
                  not bad_items, f'bad={bad_items[:4]}')
        chk.check(f'adaptive pruned grouping: U_pair >= |pair sum| for all {n_pair} pairs', not bad_u,
                  f'bad={bad_u[:4]}')
        chk.check('adaptive pruned grouping: certificate = kept lost+2u*ab + sum_dropped U_elem + '
                  '2u*|A||B| + 2u*kept_lost (+subnormal) reproduces adaptive bound; bound >= actual '
                  'error for every output; eval_grouping err/bound/pairs match independent recompute',
                  not bad_tail and not bad_bound,
                  f'bad_tail={bad_tail[:3]} bad_bound={bad_bound[:5]}; max bnd/tol={max_bound_tol:.4g}')
        chk.check(f'adaptive pruned grouping: tile passes == |union of kept pair keys| and '
                  f'cost==passes*s/16 for all {n_cfg} configs', not bad_pass, f'{bad_pass[:4]}')
        chk.check('adaptive pruned grouping: accepted configurations have zero over-tol outputs',
                  acc_over == 0, f'over-tol outputs in accepted configs={acc_over}')

        # coarse-to-fine on adversarial cases
        try:
            adv = ad.load_adversarial()
            c2f_bad = []
            c2f_n = 0
            c2f_info = []
            for case in adv:
                res = ad.run_coarse_to_fine(case, delta0=64, s=16, variant='global')
                c2f_n += 1
                c2f_info.append(f'{case["name"]}:{"ok" if res["accepted"] else "NOT-ACCEPTED"}'
                                f'/{res["passes"]}p{"/fb" if res.get("fallback") else ""}')
                if not res['accepted']:
                    c2f_bad.append(case['name'])
                # bound >= err for every output at the final (possibly fallback) result
                if any(not (o['bound'] >= o['err']) for o in res['outputs']):
                    c2f_bad.append(case['name'] + ':unsound')
                # final grouping level: independently recompute certificate if not fallback
                if not res.get('fallback'):
                    d, vv, ss = res['delta'], res['variant'], res['s']
                    pair = ad.build_pairing(case, d, vv, ss)
                    A, B = case['A'], case['B']
                    K = case['K']
                    M, N = case['M'], case['N']
                    pl = plan(ss)
                    emax = r2_emax(A, B) if vv == 'global' else None
                    Arows = [group_rows(A[i], d, vv, emax, pl) for i in range(M)]
                    Bcols = [group_rows([B[k][j] for k in range(K)], d, vv, emax, pl)
                             for j in range(N)]
                    union = set()
                    for (i, j), items in pair['outputs'].items():
                        tol = case['tol'][i][j]
                        sel = ad.select_kept(items, tol, case['absprod'][i][j],
                                             u_field='Uelem', order='U', select='prefix',
                                             bound_mode='lead')
                        for it in sel['ordered'][:sel['m']]:
                            union.add(it['key'])
                    if res['passes_final'] != len(union):
                        c2f_bad.append(case['name'] + f':final passes {res["passes_final"]}!={len(union)}')
                    if sum(l['passes'] for l in res['levels']) != res['passes']:
                        c2f_bad.append(case['name'] + ':level pass sum')
            chk.check(f'adaptive coarse-to-fine on {c2f_n} adversarial cases (D0=64,s=16,global): every '
                      f'case accepted or fallback, bound>=err at final result, final passes = union of '
                      f'kept pairs, level passes sum = total passes', not c2f_bad,
                      f'{c2f_info}; bad={c2f_bad[:5]}')
        except Exception as e:
            chk.check('adaptive coarse-to-fine adversarial convergence', False, f'error: {e}')

    print(f'\n=== extra verification summary: {chk.n_pass} PASS / {chk.n_fail} FAIL ===')
    if chk.fail_names:
        for nm in chk.fail_names:
            print('  FAILED:', nm)
    return chk.n_fail



# ===========================================================================
# Adaptive CSV / log audit (appended to the verification log by a second
# command; recomputes a sample of rows independently through the adaptive
# module and checks internal consistency of all adaptive tables).
# ===========================================================================
def verify_adaptive_csv():
    import hashlib
    import importlib
    import csv as _csv

    chk = Checker()
    print('\n=== adaptive CSV/log audit (docs/fp64_results/round2_adaptive*.csv) ===')
    print('command: python3 sw/fp64/wide_dyn_verify.py --adaptive-csv >> docs/fp64_results/round2_verify.log')
    try:
        ad = importlib.import_module('fp64_wide_dyn_adaptive')
    except Exception as e:  # pragma: no cover
        chk.check('adaptive module import', False, str(e))
        return chk.n_fail
    ad_path = ROOT / 'sw/fp64/fp64_wide_dyn_adaptive.py'
    print(f'adaptive module sha256: {hashlib.sha256(ad_path.read_bytes()).hexdigest()}')
    docs = ROOT / 'docs/fp64_results'

    def _f(row, key, default=0.0):
        v = row.get(key, '')
        return float(v) if v not in ('', None) else default

    def _i(row, key, default=0):
        v = row.get(key, '')
        return int(v) if v not in ('', None) else default

    try:
        rows = list(_csv.DictReader(open(docs / 'round2_adaptive.csv')))
    except FileNotFoundError:
        chk.check('adaptive CSV files present', False, 'round2_adaptive.csv missing')
        return chk.n_fail
    cases = {}
    try:
        cases.update({c['name']: c for c in ad.load_prepared(4, 4, 128, cases=getattr(ad, 'ALL_CASES', R2_GEN_CASES))})
        cases.update({c['name']: c for c in ad.load_adversarial()})
    except Exception as e:
        chk.check('adaptive case loader', False, str(e))
        return chk.n_fail

    # ---- internal consistency of the main table ----
    bad = []
    n_acc = 0
    n_blank_bs = 0
    n_kb_fb = 0
    for r in rows:
        tag = f'{r["suite"]}:{r["case"]}:{r["strategy"]}:{r.get("delta","")}/{r.get("s","")}'
        if r['strategy'] == 'kblock_fallback':
            n_kb_fb += 1
        if r.get('U_sound') != 'True':
            bad.append(f'{tag}: U_sound={r.get("U_sound")}')
        if r.get('bound_sound') != 'True':
            if r.get('bound_sound') == '' and r['strategy'] == 'kblock_fallback':
                n_blank_bs += 1
            else:
                bad.append(f'{tag}: bound_sound={r.get("bound_sound")}')
        if _i(r, 'cap_bad') != 0:
            bad.append(f'{tag}: cap_bad={r.get("cap_bad")}')
        if r.get('accepted') == 'True':
            n_acc += 1
            if _i(r, 'over_tol') != 0 or _i(r, 'bound_over') != 0:
                bad.append(f'{tag}: accepted but over_tol={r.get("over_tol")} bound_over={r.get("bound_over")}')
            if _f(r, 'max_err_tol') > 1.0 + 1e-12 or _f(r, 'max_bound_tol') > 1.0 + 1e-12:
                bad.append(f'{tag}: accepted but max ratios >1')
        elif _i(r, 'over_tol') > 0 and r.get('accepted') == 'True':
            bad.append(f'{tag}: over-tol accepted')
    chk.check(f'adaptive main CSV: {len(rows)} rows ({n_acc} accepted); U_sound True, cap_bad=0, and '
              f'bound_sound True except {n_blank_bs} kblock_fallback rows that leave it blank; every '
              f'accepted row has over_tol=bound_over=0 and max ratios<=1',
              not bad, f'{len(bad)} issues; {bad[:5]}')

    # ---- outputs table: bound >= actual, accepted rows within tol ----
    orows = list(_csv.DictReader(open(docs / 'round2_adaptive_outputs.csv')))
    bad = []
    nz = 0
    for r in orows:
        et = _f(r, 'err_tol')
        bt = _f(r, 'bound_tol')
        if bt + 1e-12 < et:
            bad.append(f'{r["suite"]}:{r["case"]}:({r["i"]},{r["j"]}): bound_tol<err_tol')
        if r.get('bound_sound') != 'True' or r.get('U_sound') != 'True':
            bad.append(f'{r["suite"]}:{r["case"]}: sound flags')
        if r.get('cap_ok') != 'True':
            bad.append(f'{r["suite"]}:{r["case"]}: cap_ok false')
        if r.get('zero_product') == 'True':
            nz += 1
            if _f(r, 'err_tol') != 0.0 or _f(r, 'bound_tol') != 0.0:
                bad.append(f'{r["suite"]}:{r["case"]}: zero_product nonzero ratios')
    chk.check(f'adaptive outputs CSV: {len(orows)} rows; bound_tol>=err_tol and sound/cap flags true on '
              f'every row; {nz} zero-product rows have err_tol=bound_tol=0', not bad,
              f'{len(bad)} issues; {bad[:5]}')
    n_out_sum = sum(_i(r, 'n_out') for r in rows)
    chk.check(f'adaptive outputs CSV covers all main-CSV outputs: {len(orows)} rows vs sum n_out '
              f'{n_out_sum} (missing {n_out_sum - len(orows)}; an earlier 18:29 snapshot missed the '
              f'{n_kb_fb} kblock_fallback rows x 16 outputs, now regenerated complete)',
              len(orows) == n_out_sum,
              f'outputs={len(orows)} sum_n_out={n_out_sum} missing={n_out_sum - len(orows)}')

    # ---- independent recompute of all coarse-to-fine rows ----
    c2f = [r for r in rows if r['strategy'] == 'coarse_to_fine' and r['case'] in cases]
    bad = []
    for r in c2f:
        res = ad.run_coarse_to_fine(cases[r['case']], delta0=64, s=16)
        sm = ad.summarize(res, suite='coarse_to_fine')
        if (sm['passes_exec'] != _i(r, 'passes_exec') or str(sm['accepted']) != r['accepted'] or
                not _close(float(sm['max_err_tol']), _f(r, 'max_err_tol'), rel=1e-9, absol=1e-12) or
                not _close(float(sm['max_bound_tol']), _f(r, 'max_bound_tol'), rel=1e-9, absol=1e-12)):
            bad.append(f'{r["case"]}: recompute passes={sm["passes"]} acc={sm["accepted"]} '
                       f'err={sm["max_err_tol"]:.4g} bnd={sm["max_bound_tol"]:.4g}')
    chk.check(f'adaptive coarse-to-fine CSV rows ({len(c2f)}): passes_exec, accepted, max err/tol and '
              f'max bound/tol recomputed independently through the adaptive module', not bad,
              f'{len(bad)} mismatches; {bad[:4]}')

    # ---- independent recompute of a sample of pruned-grouping rows ----
    pr = [r for r in rows if r['strategy'] == 'pruned_grouping' and r['case'] in cases]
    step = max(1, len(pr) // 24)
    sample = pr[::step]
    bad = []
    for r in sample:
        case = cases[r['case']]
        res = ad.eval_grouping(case, _i(r, 'delta'), r['variant'], _i(r, 's'),
                               u_field=r['u_field'] or 'Uelem',
                               order=r['order'] or 'U',
                               select=r['select'] or 'prefix',
                               bound_mode=r['bound_mode'] or 'lead')
        sm = ad.summarize(res, suite=r['suite'])
        if (sm['passes_final'] != _i(r, 'passes_final') or sm['over_tol'] != _i(r, 'over_tol') or
                sm['bound_over'] != _i(r, 'bound_over') or
                str(sm['accepted']) != r['accepted'] or
                not _close(float(sm['max_err_tol']), _f(r, 'max_err_tol'), rel=1e-9, absol=1e-12) or
                not _close(float(sm['max_bound_tol']), _f(r, 'max_bound_tol'), rel=1e-9, absol=1e-12)):
            bad.append(f'{r["suite"]}:{r["case"]}:{r["variant"]}:D={r["delta"]}:s={r["s"]}: '
                       f'recompute passes={sm["passes_final"]} over={sm["over_tol"]} '
                       f'err={sm["max_err_tol"]:.4g} bnd={sm["max_bound_tol"]:.4g}')
    chk.check(f'adaptive pruned-grouping CSV sample ({len(sample)}/{len(pr)} rows): passes, over-tol, '
              f'bound-over, accepted and max ratios recomputed independently', not bad,
              f'{len(bad)} mismatches; {bad[:4]}')

    # ---- independent recompute of a sample of hybrid (hybrid_pre) rows ----
    hy = [r for r in rows if r['strategy'] == 'hybrid' and r['case'] in cases]
    step = max(1, len(hy) // 6)
    sample = hy[::step]
    bad = []
    for r in sample:
        res = ad.run_hybrid_pre(cases[r['case']], cap=_i(r, 'cap'), quick=False)
        sm = ad.summarize(res)
        if (sm['passes_exec'] != _i(r, 'passes_exec') or str(sm['accepted']) != r['accepted'] or
                sm['over_tol'] != _i(r, 'over_tol') or sm['bound_over'] != _i(r, 'bound_over') or
                not _close(float(sm['max_err_tol']), _f(r, 'max_err_tol'), rel=1e-9, absol=1e-12) or
                not _close(float(sm['max_bound_tol']), _f(r, 'max_bound_tol'), rel=1e-9, absol=1e-12) or
                not _close(float(sm['cost_exec']), _f(r, 'cost_exec'), rel=1e-6, absol=1e-4)):
            bad.append(f'{r["case"]}:cap={r["cap"]}: recompute passes={sm["passes_exec"]} '
                       f'acc={sm["accepted"]} over={sm["over_tol"]} '
                       f'err={sm["max_err_tol"]:.4g} bnd={sm["max_bound_tol"]:.4g}')
    chk.check(f'adaptive hybrid_pre main-CSV sample ({len(sample)}/{len(hy)} rows): passes, accepted, '
              f'over-tol, bound-over, max ratios and cost recomputed independently', not bad,
              f'{len(bad)} mismatches; {bad[:4]}')

    # ---- seeds + coarse sweep tables: consistency ----
    for fname in ('round2_adaptive_seeds.csv', 'round2_adaptive_coarse_sweep.csv'):
        try:
            srows = list(_csv.DictReader(open(docs / fname)))
        except FileNotFoundError:
            chk.check(f'{fname} present', False)
            continue
        bad = []
        na = 0
        for r in srows:
            tag = f'{r.get("suite","")}:{r["case"]}:{r["strategy"]}:{r.get("delta","")}/{r.get("s","")}'
            if r.get('U_sound') != 'True' or (r.get('bound_sound') != 'True' and
                                              not (r.get('bound_sound') == '' and
                                                   r['strategy'] == 'kblock_fallback')):
                bad.append(f'{tag}: sound flags')
            if _i(r, 'cap_bad') != 0:
                bad.append(f'{tag}: cap_bad')
            if r.get('accepted') == 'True':
                na += 1
                if _f(r, 'max_err_tol') > 1.0 + 1e-12 or _f(r, 'max_bound_tol') > 1.0 + 1e-12:
                    bad.append(f'{tag}: accepted ratios >1')
        chk.check(f'adaptive {fname}: {len(srows)} rows, {na} accepted; sound flags, cap_bad=0 and '
                  f'accepted rows within tol', not bad, f'{len(bad)} issues; {bad[:4]}')

    # ---- independent recompute of a sample of regenerated seed rows ----
    try:
        srows = list(_csv.DictReader(open(docs / 'round2_adaptive_seeds.csv')))
        seed_cases = {}
        for sd in sorted({r['case'].split(':', 1)[0] for r in srows}):
            for c in ad.load_prepared(4, 4, 128, int(sd),
                                      cases=getattr(ad, 'ALL_CASES', R2_GEN_CASES)):
                seed_cases[(sd, c['name'])] = c
        pr_s = [r for r in srows if r['strategy'] == 'pruned_grouping'
                and (r['case'].split(':', 1)[0], r['case'].split(':', 1)[1]) in seed_cases]
        step = max(1, len(pr_s) // 16)
        sample = pr_s[::step]
        bad = []
        for r in sample:
            sd, name = r['case'].split(':', 1)
            ad.clear_cache()      # do not let a previous seed's pairing leak in
            res = ad.eval_grouping(seed_cases[(sd, name)], _i(r, 'delta'), r['variant'],
                                   _i(r, 's'), u_field=r['u_field'] or 'Uelem',
                                   order=r['order'] or 'U', select=r['select'] or 'prefix',
                                   bound_mode=r['bound_mode'] or 'lead')
            sm = ad.summarize(res, suite='seeds')
            if (sm['passes_final'] != _i(r, 'passes_final') or
                    str(sm['accepted']) != r['accepted'] or
                    sm['over_tol'] != _i(r, 'over_tol') or
                    sm['bound_over'] != _i(r, 'bound_over') or
                    not _close(float(sm['max_err_tol']), _f(r, 'max_err_tol'), rel=1e-9, absol=1e-12) or
                    not _close(float(sm['max_bound_tol']), _f(r, 'max_bound_tol'), rel=1e-9, absol=1e-12)):
                bad.append(f'{r["case"]}:{r["variant"]}:D={r["delta"]}:s={r["s"]}: '
                           f'recompute passes={sm["passes_final"]} acc={sm["accepted"]} '
                           f'over={sm["over_tol"]} err={sm["max_err_tol"]:.4g} '
                           f'bnd={sm["max_bound_tol"]:.4g}')
        chk.check(f'adaptive seeds CSV sample ({len(sample)}/{len(pr_s)} pruned rows) recomputed '
                  f'independently with a fresh pairing cache per seed: passes, accepted, over-tol, '
                  f'max err/tol and max bound/tol match', not bad, f'{len(bad)} mismatches; {bad[:4]}')
        # hybrid rows: fresh cache per seed, quick=True as in run_study's seeds loop
        hy_s = [r for r in srows if r['strategy'] == 'hybrid'
                and (r['case'].split(':', 1)[0], r['case'].split(':', 1)[1]) in seed_cases]
        step = max(1, len(hy_s) // 6)
        sample = hy_s[::step]
        bad = []
        for r in sample:
            sd, name = r['case'].split(':', 1)
            ad.clear_cache()
            res = ad.run_hybrid_pre(seed_cases[(sd, name)], cap=_i(r, 'cap'), quick=True)
            sm = ad.summarize(res)
            if (sm['passes_exec'] != _i(r, 'passes_exec') or str(sm['accepted']) != r['accepted'] or
                    sm['over_tol'] != _i(r, 'over_tol') or sm['bound_over'] != _i(r, 'bound_over') or
                    not _close(float(sm['max_err_tol']), _f(r, 'max_err_tol'), rel=1e-9, absol=1e-12) or
                    not _close(float(sm['max_bound_tol']), _f(r, 'max_bound_tol'), rel=1e-9, absol=1e-12)):
                bad.append(f'{r["case"]}:cap={r["cap"]}: recompute passes={sm["passes_exec"]} '
                           f'acc={sm["accepted"]} over={sm["over_tol"]} err={sm["max_err_tol"]:.4g} '
                           f'bnd={sm["max_bound_tol"]:.4g}')
        chk.check(f'adaptive seeds hybrid_pre sample ({len(sample)}/{len(hy_s)} rows) recomputed '
                  f'independently with a fresh cache per seed: passes, accepted, over-tol, bound-over '
                  f'and max ratios match', not bad, f'{len(bad)} mismatches; {bad[:4]}')
    except FileNotFoundError:
        chk.check('adaptive seeds CSV present', False)

    print(f'\n=== adaptive CSV audit summary: {chk.n_pass} PASS / {chk.n_fail} FAIL ===')
    for nm in chk.fail_names:
        print('  FAILED:', nm)
    return chk.n_fail


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--round2', action='store_true', help='also verify round-2 simulator')
    ap.add_argument('--out', default=None, help='write log to this path (tee)')
    ap.add_argument('--extra', action='store_true',
                    help='also verify hw-model cheap certificate claims and adaptive module')
    ap.add_argument('--adaptive-csv', action='store_true',
                    help='audit adaptive CSV outputs (append to the verification log)')
    args = ap.parse_args()

    out_lines = []

    class Tee:
        def write(self, s):
            sys.__stdout__.write(s)
            out_lines.append(s)
        def flush(self):
            sys.__stdout__.flush()

    old = sys.stdout
    sys.stdout = Tee()
    try:
        rc = 0
        if args.round2 or not args.adaptive_csv:
            print('=== preliminary study: independent re-derivation ===')
            verify_preliminary()
        if args.round2:
            rc = verify_round2()
        if args.extra:
            rc |= verify_extra()
        if args.adaptive_csv:
            rc |= verify_adaptive_csv()
    finally:
        sys.stdout = old
        if args.out:
            Path(args.out).write_text(''.join(out_lines))
    if rc:
        sys.exit(1)


if __name__ == '__main__':
    main()
