#!/usr/bin/env python3
"""Study feasible fixes for wide-dynamic-range distortion in Ozaki-II FP64.

Compares single-scale baseline vs block-scaled (K-blocking) with exact
cross-block accumulation, and an adaptive certificate-driven block split.
All FP64 values are handled through sw/fp64/ozcore_fp64_ref.py.
"""
from __future__ import annotations
import math, random, sys
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'scripts'))
import ozcore_fp64_ref as r          # noqa: E402
import ozcore_fp64_proto as proto    # noqa: E402

M = N = 2
K = 128
S = 16


def fbits(v):
    return r.bits_of_float(v)


def pow2(e):
    return Fraction(1 << e) if e >= 0 else Fraction(1, 1 << (-e))


def frac_to_bits(f):
    if f == 0:
        return 0
    sgn = 1 if f < 0 else 0
    f = abs(f)
    n, d = f.numerator, f.denominator
    assert d & (d - 1) == 0
    bits, ov, un, sub = r.int_to_fp64_rne(n if not sgn else -n, -(d.bit_length() - 1))
    return bits


def exact_matrix(A, B):
    Af = [[r.bits_fraction(u) for u in row] for row in A]
    Bf = [[r.bits_fraction(u) for u in row] for row in B]
    exact = [[sum(Af[i][k] * Bf[k][j] for k in range(K)) for j in range(N)] for i in range(M)]
    absprod = [[sum(abs(Af[i][k] * Bf[k][j]) for k in range(K)) for j in range(N)] for i in range(M)]
    gk = r.gamma(K)
    tol = [[gk * absprod[i][j] for j in range(N)] for i in range(M)]
    return exact, absprod, tol


def baseline(A, B, s):
    res = r.gemm_fp64_bits(A, B, s)
    return res['C_bits'], res


def block_scaled(A, B, s, block, adaptive=False):
    """Block-scaled exact combination; optional certificate-driven splitting."""
    pl = proto.plan(s)
    P = pl['P']
    # per output accumulate Fraction and a conservative bound sum
    out = [[Fraction(0) for _ in range(N)] for _ in range(M)]
    bnd = [[Fraction(0) for _ in range(N)] for _ in range(M)]
    passes = 0
    # block errors depend on A row and B col; process block-by-block
    def add_block(k0, k1):
        nonlocal passes
        passes += 1
        Asub = [row[k0:k1] for row in A]
        Bsub = [B[k] for k in range(k0, k1)]
        Aints, mu, lamA, resA = r.scale_bits_matrix(Asub, pl, axis=1)
        Bints, nu, lamB, resB = r.scale_bits_matrix(Bsub, pl, axis=0)
        Cint = [[sum(Aints[i][k] * Bints[k][j] for k in range(k1 - k0))
                 for j in range(N)] for i in range(M)]
        cert = r.certificate(Asub, Bsub, mu, nu, resA, resB, pl)
        for i in range(M):
            for j in range(N):
                out[i][j] += Fraction(Cint[i][j]) * pow2(-(mu[i] + nu[j]))
                bnd[i][j] += cert['bound'][i][j]
        return cert
    if not adaptive:
        for k0 in range(0, K, block):
            add_block(k0, min(K, k0 + block))
        return out, bnd, passes
    # iterative adaptive: start with blocks of size `block`, split a block if
    # its own certificate is unsafe (bound > gamma(len)*absprod for that block)
    stack = []
    for k0 in range(0, K, block):
        stack.append((k0, min(K, k0 + block)))
    while stack:
        k0, k1 = stack.pop(0)
        cert = add_block(k0, k1)
        # split if any output block certificate is unsafe and block > 1
        if k1 - k0 > 1 and not cert['crt_safe']:
            mid = (k0 + k1) // 2
            stack.append((k0, mid))
            stack.append((mid, k1))
            # remove the block's contribution (will be replaced by halves)
            # (recompute by subtract)
            Asub = [row[k0:k1] for row in A]
            Bsub = [B[k] for k in range(k0, k1)]
            Aints, mu, lamA, resA = r.scale_bits_matrix(Asub, pl, axis=1)
            Bints, nu, lamB, resB = r.scale_bits_matrix(Bsub, pl, axis=0)
            Cint = [[sum(Aints[i][k] * Bints[k][j] for k in range(k1 - k0))
                     for j in range(N)] for i in range(M)]
            for i in range(M):
                for j in range(N):
                    out[i][j] -= Fraction(Cint[i][j]) * pow2(-(mu[i] + nu[j]))
                    bnd[i][j] -= cert['bound'][i][j]
    return out, bnd, passes


def gen_case(kind, rng):
    A = [[0] * K for _ in range(M)]
    B = [[0] * N for _ in range(K)]
    if kind == 'normal':
        for i in range(M):
            for k in range(K):
                A[i][k] = r.bits_of_float((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20) * (-1 if rng.random() < .5 else 1))
        for k in range(K):
            for j in range(N):
                B[k][j] = r.bits_of_float((2.0 + rng.random()) * 2.0 ** rng.randint(-20, 20) * (-1 if rng.random() < .5 else 1))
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
                A[i][k] = r.bits_of_float(math.copysign(2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
        for k in range(K):
            for j in range(N):
                B[k][j] = r.bits_of_float(math.copysign(2.0 ** int(rng.gauss(0, 30)), rng.random() - .5))
    elif kind == 'illcond':
        # alternating huge terms that cancel to a tiny result
        for i in range(M):
            for k in range(K):
                A[i][k] = fbits(2.0 ** 500) if k % 2 == 0 else fbits(1.0)
                A[i][k] = A[i][k] | (1 << 63) if (k // 2) % 2 else A[i][k]
        for k in range(K):
            for j in range(N):
                B[k][j] = fbits(1.0) if k % 2 == 0 else fbits(2.0 ** 500)
                B[k][j] = B[k][j] | (1 << 63) if k % 4 >= 2 else B[k][j]
    return A, B


def run():
    rng = random.Random(20261230)
    kinds = ['normal', 'wide60', 'wide1000', 'cancel', 'hpc_lognormal', 'illcond']
    print(f'K={K} M={M} N={N} s={S}')
    for kind in kinds:
        A, B = gen_case(kind, rng)
        exact, absprod, tol = exact_matrix(A, B)
        base_bits, base_res = baseline(A, B, S)
        base_bad = 0
        base_ratio = 0.0
        for i in range(M):
            for j in range(N):
                err = abs(r.bits_fraction(base_bits[i][j]) - exact[i][j])
                ratio = float(err / tol[i][j]) if tol[i][j] else 0.0
                base_ratio = max(base_ratio, ratio)
                if ratio > 1:
                    base_bad += 1
        print(f'\ncase {kind}: baseline cert_safe={base_res["cert"]["crt_safe"]} '
              f'outputs_over_tol={base_bad}/{M*N} max err/tol={base_ratio:.3g}')
        for block in (64, 32, 16, 8, 4, 2, 1):
            out, bnd, passes = block_scaled(A, B, S, block, adaptive=False)
            bad = 0; max_ratio = 0.0
            for i in range(M):
                for j in range(N):
                    bits = frac_to_bits(out[i][j])
                    err = abs(r.bits_fraction(bits) - exact[i][j])
                    ratio = float(err / tol[i][j]) if tol[i][j] else 0.0
                    max_ratio = max(max_ratio, ratio)
                    if ratio > 1:
                        bad += 1
            print(f'  block={block:3d} passes={passes:3d} over_tol={bad}/{M*N} '
                  f'max_err/tol={max_ratio:.3g}')
        out, bnd, passes = block_scaled(A, B, S, 64, adaptive=True)
        bad = 0; max_ratio = 0.0
        for i in range(M):
            for j in range(N):
                bits = frac_to_bits(out[i][j])
                err = abs(r.bits_fraction(bits) - exact[i][j])
                ratio = float(err / tol[i][j]) if tol[i][j] else 0.0
                max_ratio = max(max_ratio, ratio)
                if ratio > 1:
                    bad += 1
        print(f'  adaptive(start=64) passes={passes} over_tol={bad}/{M*N} max_err/tol={max_ratio:.3g}')


def strata_case(A, B, W, s):
    """2D exponent-strata pair decomposition for one output (row 0, col 0)."""
    pl = proto.plan(s)
    arow, bcol = A[0], [B[k][0] for k in range(K)]
    Af = [r.bits_fraction(u) for u in arow]
    Bf = [r.bits_fraction(u) for u in bcol]
    exact = sum(Af[k] * Bf[k] for k in range(K))
    absprod = sum(abs(Af[k] * Bf[k]) for k in range(K))
    tol = r.gamma(K) * absprod

    def exp_raw(u):
        _, er, m = r.parts_for_scale(int(u))
        return None if m == 0 else er

    pairs = {}
    for k in range(K):
        ea, eb = exp_raw(arow[k]), exp_raw(bcol[k])
        if ea is None or eb is None:
            continue
        pairs.setdefault((ea // W, eb // W), []).append(k)
    total = Fraction(0)
    bound = Fraction(0)
    for _, ks in pairs.items():
        kset = set(ks)
        Asub = [[arow[k] if k in kset else 0 for k in range(K)]]
        Bsub = [[bcol[k] if k in kset else 0] for k in range(K)]
        Aints, mu, la, ra = r.scale_bits_matrix(Asub, pl, axis=1)
        Bints, nu, lb, rb = r.scale_bits_matrix(Bsub, pl, axis=0)
        Cint = sum(Aints[0][k] * Bints[k][0] for k in range(K))
        total += Fraction(Cint) * pow2(-(mu[0] + nu[0]))
        cert = r.certificate(Asub, Bsub, mu, nu, ra, rb, pl)
        bound += cert['bound'][0][0]
    bits = frac_to_bits(total)
    err = abs(r.bits_fraction(bits) - exact)
    return (len(pairs), float(err / tol) if tol else 0.0,
            float(bound / tol) if tol else 0.0)


def run_strata_study():
    rng = random.Random(20261230)
    kinds = ['normal', 'wide60', 'wide1000', 'cancel', 'hpc_lognormal', 'illcond']
    print('\n=== 2D exponent-strata pair decomposition (row 0 x col 0, s=16) ===')
    for kind in kinds:
        A, B = gen_case(kind, rng)
        line = f'{kind:14s}'
        for W in (4, 8, 16, 32):
            np, er, br = strata_case(A, B, W, 16)
            line += f'  W={W:2d}: pairs={np:3d} err/tol={er:.2g} bnd/tol={br:.2g}'
        print(line)


if __name__ == '__main__':
    run()
    run_strata_study()
