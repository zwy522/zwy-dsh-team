#!/usr/bin/env python3
"""Bit-exact FP64 reference model for the OzCore FP64 extension.

Reference path only: FP64 decode/encode, tight row/column scaling, s=14/15/16
CRT with capacity checks, RN-even output, lost-bit error certificate, and
special-value handling.  All arithmetic is Python integer/rational; no native
FP64 multiply/add is used to form the result (float only at the test boundary).
"""
from __future__ import annotations
import math, struct, json
from fractions import Fraction
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import ozcore_fp64_proto as proto

FP64_M = 52
FP64_BIAS = 1023
U = Fraction(1, 1 << 53)
VISIBLE = 8
S_LIST = (14, 15, 16)


def bits_of_float(x):
    return struct.unpack('<Q', struct.pack('<d', float(x)))[0]


def float_of_bits(u):
    return struct.unpack('<d', struct.pack('<Q', int(u) & ((1 << 64) - 1)))[0]


def classify(u):
    er = (u >> 52) & 0x7ff
    frac = u & ((1 << 52) - 1)
    if er == 0x7ff:
        return 'nan' if frac else 'inf'
    if er == 0:
        return 'zero' if frac == 0 else 'sub'
    return 'norm'


def sign_of(u):
    return (u >> 63) & 1


def parts_for_scale(u):
    """Return (sign, exp_raw_normalized, mant53) or (0,0,0) for zero.

    Normal numbers use the raw FP64 exponent and 53-bit mantissa.  Subnormal
    numbers are normalized to a 53-bit mantissa; exp_raw can be <= 0, which is
    exactly what the exponent-difference scaler needs.
    """
    s = sign_of(u)
    er = (u >> 52) & 0x7ff
    frac = u & ((1 << 52) - 1)
    if er == 0:
        if frac == 0:
            return 0, 0, 0
        m = frac
        shift = 0
        while m < (1 << 52):
            m <<= 1
            shift += 1
        return s, 1 - shift, m
    return s, er, (1 << 52) | frac


def bits_fraction(u):
    """Exact Fraction value of a finite FP64 bit pattern."""
    s = sign_of(u)
    er = (u >> 52) & 0x7ff
    frac = u & ((1 << 52) - 1)
    if er == 0:
        if frac == 0:
            return Fraction(0)
        v = Fraction(frac, 1 << 1074)
    elif er == 0x7ff:
        raise ValueError('non-finite')
    else:
        m = (1 << 52) | frac
        e = er - FP64_BIAS - 52
        v = Fraction(m << e) if e >= 0 else Fraction(m, 1 << (-e))
    return -v if s else v


def tight_shift_bits(vals, pl, visible=VISIBLE):
    """HLS-faithful tightly-bounded scaler on a vector of FP64 bit patterns."""
    parts = [parts_for_scale(int(u)) for u in vals]
    nz = [p for p in parts if p[2] != 0]
    if not nz:
        return dict(mu=0, shift_tmp=0, lz=0, frac_M=0, borrow=0, amax=0,
                    max_exp=0, all_zero=True)
    max_exp = max(p[1] for p in nz)
    lz_temp = 0
    for sgn, er, m in nz:
        delta = max_exp - er
        if delta >= visible:
            left = 1
        else:
            trunc_len = max(53 - visible + delta, 0)
            low = m & ((1 << trunc_len) - 1) if trunc_len else 0
            left = m >> trunc_len
            if low:
                left += 1
        lz_temp += (1 << (2 * visible)) if left >= (1 << visible) else left * left
    b = lz_temp.bit_length() - 1 if lz_temp else 0
    lz = b - 2 * visible + 2
    frac_M = (((lz_temp >> (b - visible)) & 0xff) + 1) if b >= visible else 0
    borrow = 1 if frac_M > pl['M_frac'] else 0
    shift_tmp = (pl['Pe'] - lz - borrow - 1) >> 1
    amax = max_exp - FP64_BIAS
    mu = shift_tmp - amax
    return dict(mu=mu, shift_tmp=shift_tmp, lz=lz, frac_M=frac_M, borrow=borrow,
                amax=amax, max_exp=max_exp, all_zero=False, lz_temp=lz_temp)


def round_div_pow2(n, k):
    """Round non-negative integer n / 2^k to nearest-even -> integer."""
    if k <= 0:
        return n << (-k)
    q = n >> k
    rem = n & ((1 << k) - 1)
    half = 1 << (k - 1)
    if rem > half or (rem == half and (q & 1)):
        q += 1
    return q


def int_to_fp64_rne(acc, shift_exp):
    """Exact RN-even conversion of acc * 2^shift_exp -> FP64 bits.

    Returns (bits, overflow, underflow, subnormal).  Inputs/outputs use only
    Python integers; no native FP64 arithmetic.
    """
    if acc == 0:
        return 0, False, False, False
    sign = 1 if acc < 0 else 0
    mag = abs(int(acc))
    msb = mag.bit_length() - 1
    e = msb + shift_exp
    if e > 1023:
        return (sign << 63) | (0x7ff << 52), True, False, False
    if e < -1022:
        # subnormal / underflow: value in units of 2^-1074
        k = -(shift_exp + 1074)
        q = round_div_pow2(mag, k)
        if q == 0:
            return sign << 63, False, True, False
        if q < (1 << 52):
            return (sign << 63) | q, False, False, True
        # rounded up to minimum normal
        return (sign << 63) | (1 << 52), False, False, False
    # normal: keep 53 significant bits, round discarded bits RN-even
    k = msb - 52
    q = round_div_pow2(mag, k)
    if q >= (1 << 53):
        q >>= 1
        e += 1
        if e > 1023:
            return (sign << 63) | (0x7ff << 52), True, False, False
    exp_field = e + FP64_BIAS
    frac = q - (1 << 52)
    return (sign << 63) | (exp_field << 52) | frac, False, False, False


def scale_bits_matrix(Mbits, pl, axis, visible=VISIBLE, rounding='ceil'):
    """Tightly scale each row (axis=1) or column (axis=0) of FP64 bit matrix."""
    rows = len(Mbits)
    cols = len(Mbits[0])
    if axis == 1:
        shifts = [0] * rows
        ints = [[0] * cols for _ in range(rows)]
        lam = [[0] * cols for _ in range(rows)]
        res = [[Fraction(0)] * cols for _ in range(rows)]
        for i in range(rows):
            r = tight_shift_bits(Mbits[i], pl, visible)
            if r['all_zero']:
                continue
            mu = r['mu']
            shifts[i] = mu
            for j in range(cols):
                u = int(Mbits[i][j])
                if classify(u) == 'zero':
                    continue
                sgn, er, m = parts_for_scale(u)
                e = er - FP64_BIAS
                l = mu + e - FP64_M
                lam[i][j] = l
                q = proto.round_ceil_mag(m, l, sgn) if rounding == 'ceil' else (
                    proto.round_ceil_mag(m, l, sgn) if rounding == 'ceil' else 0)
                if rounding == 'rn':
                    if l >= 0:
                        qa = m << l
                    else:
                        qa = round_div_pow2(m, -l)
                    q = -qa if sgn else qa
                ints[i][j] = q
                if l < 0:
                    sh = -l
                    res[i][j] = Fraction((abs(q) << sh) - m, 1 << sh)
        return ints, shifts, lam, res
    shifts = [0] * cols
    ints = [[0] * cols for _ in range(rows)]
    lam = [[0] * cols for _ in range(rows)]
    res = [[Fraction(0)] * cols for _ in range(rows)]
    for j in range(cols):
        col = [Mbits[i][j] for i in range(rows)]
        r = tight_shift_bits(col, pl, visible)
        if r['all_zero']:
            continue
        nu = r['mu']
        shifts[j] = nu
        for i in range(rows):
            u = int(Mbits[i][j])
            if classify(u) == 'zero':
                continue
            sgn, er, m = parts_for_scale(u)
            e = er - FP64_BIAS
            l = nu + e - FP64_M
            lam[i][j] = l
            q = proto.round_ceil_mag(m, l, sgn) if rounding == 'ceil' else 0
            if rounding == 'rn':
                if l >= 0:
                    qa = m << l
                else:
                    qa = round_div_pow2(m, -l)
                q = -qa if sgn else qa
            ints[i][j] = q
            if l < 0:
                sh = -l
                res[i][j] = Fraction((abs(q) << sh) - m, 1 << sh)
    return ints, shifts, lam, res


def crt_reconstruct_int(residues, pl):
    P = pl['P']
    w = pl['w']
    total = 0
    for r, wi in zip(residues, w):
        total += (int(r) % P) * wi
    total %= P
    if total > P // 2:
        total -= P
    return total


def abs_int_matrix_prod(A, B):
    m, K = len(A), len(A[0])
    n = len(B[0])
    return [[sum(abs(A[i][k] * B[k][j]) for k in range(K)) for j in range(n)] for i in range(m)]


def gamma(K):
    return Fraction(K, 1 << 53) / (1 - Fraction(K, 1 << 53))


def certificate(A_bits, B_bits, mu, nu, resA, resB, pl):
    """Exact-error certificate bound per output plus DGEMM tolerance test.

    F_A[i] = sum_k |a_ik*2^mu_i - qA_ik| (scaled lost-bit units)
    F_B[j] = sum_k |b_kj*2^nu_j - qB_kj|
    bound[i,j] = 2^-mu_i F_A[i] ||B[:,j]||_1
               + 2^-nu_j F_B[j] ||A[i,:]||_1
               + 2^-(mu_i+nu_j) F_A[i] F_B[j]
    crt_safe additionally requires no CRT capacity overflow and exact CRT.
    """
    m, K = len(A_bits), len(A_bits[0])
    n = len(B_bits[0])
    Af = [[bits_fraction(u) for u in row] for row in A_bits]
    Bf = [[bits_fraction(B_bits[i][j]) for j in range(n)] for i in range(K)]
    normA = [sum(abs(v) for v in row) for row in Af]
    normB = [sum(abs(Bf[k][j]) for k in range(K)) for j in range(n)]
    absprod = [[sum(abs(Af[i][k] * Bf[k][j]) for k in range(K)) for j in range(n)] for i in range(m)]
    gk = gamma(K)
    tol = [[gk * absprod[i][j] for j in range(n)] for i in range(m)]
    bound = []
    safe = True
    for i in range(m):
        row = []
        for j in range(n):
            fa = sum(resA[i])
            fb = sum(resB[k][j] for k in range(K))
            def pow2(e):
                return Fraction(1 << e) if e >= 0 else Fraction(1, 1 << (-e))
            b = pow2(-mu[i]) * fa * normB[j] + pow2(-nu[j]) * fb * normA[i] + \
                pow2(-mu[i] - nu[j]) * fa * fb
            # RN-even output rounding contributes at most ~u*|AB|; keep a
            # 2u conservative allowance so the reported bound also covers the
            # final int->FP64 conversion.
            b += 2 * U * absprod[i][j]
            # If the result magnitude can fall in the subnormal/underflow
            # range, RN-even output quantization may contribute up to one
            # minimum-subnormal unit; include it as a conservative bound.
            if absprod[i][j] < Fraction(1, 1 << 1022):
                b += Fraction(1, 1 << 1074)
            row.append(b)
            if b > tol[i][j]:
                safe = False
        bound.append(row)
    return dict(bound=bound, tol=tol, crt_safe=safe, gamma_k=gk,
                normA=normA, normB=normB, absprod=absprod)


def _finite_gemm_bits(A_bits, B_bits, s, visible=VISIBLE, rounding='ceil'):
    pl = proto.plan(s)
    Aints, mu, lamA, resA = scale_bits_matrix(A_bits, pl, axis=1, visible=visible, rounding=rounding)
    Bints, nu, lamB, resB = scale_bits_matrix(B_bits, pl, axis=0, visible=visible, rounding=rounding)
    m, K = len(A_bits), len(A_bits[0])
    n = len(B_bits[0])
    Cint_exact = [[sum(Aints[i][k] * Bints[k][j] for k in range(K)) for j in range(n)] for i in range(m)]
    c_max = max(abs(v) for row in Cint_exact for v in row)
    crt_ok = (2 * c_max < pl['P'])
    outs = []
    for mi, mod in enumerate(pl['moduli']):
        outs.append([[sum((Aints[i][k] % mod) * (Bints[k][j] % mod) for k in range(K)) % mod
                      for j in range(n)] for i in range(m)])
    Cint_crt = []
    for i in range(m):
        Cint_crt.append([crt_reconstruct_int([outs[r][i][j] for r in range(s)], pl) for j in range(n)])
    crt_exact = Cint_crt == Cint_exact
    C_bits = [[0] * n for _ in range(m)]
    flags = []
    for i in range(m):
        for j in range(n):
            b, ov, un, sub = int_to_fp64_rne(Cint_crt[i][j], -(mu[i] + nu[j]))
            C_bits[i][j] = b
            flags.append((ov, un, sub))
    cert = certificate(A_bits, B_bits, mu, nu, resA, resB, pl)
    cert['crt_safe'] = bool(cert['crt_safe'] and crt_ok and crt_exact and
                            not any(f[0] for f in flags))
    # exact real sum + actual output error (bit-exact model output vs exact real AB)
    Af = [[bits_fraction(u) for u in rowb] for rowb in A_bits]
    Bf = [[bits_fraction(B_bits[k][j]) for j in range(n)] for k in range(K)]
    actual = []
    for i in range(m):
        row = []
        for j in range(n):
            exact_sum = sum(Af[i][k] * Bf[k][j] for k in range(K))
            if classify(C_bits[i][j]) == 'inf':
                row.append(float('inf'))
            else:
                row.append(abs(bits_fraction(C_bits[i][j]) - exact_sum))
        actual.append(row)
    flat_actual = [v for row in actual for v in row]
    max_actual = max(flat_actual, key=lambda x: float(x)) if flat_actual else 0
    max_bound = max((v for row in cert['bound'] for v in row), default=Fraction(0))
    cert_valid = all((actual[i][j] is not None) and
                     (not isinstance(actual[i][j], float) or math.isfinite(actual[i][j])) and
                     cert['bound'][i][j] >= actual[i][j]
                     for i in range(m) for j in range(n))
    return dict(C_bits=C_bits, pl=pl, mu=mu, nu=nu, Cint_exact=Cint_exact,
                Cint_crt=Cint_crt, c_max=c_max, crt_ok=crt_ok, crt_exact=crt_exact,
                cert=cert, actual_error=actual, max_actual=max_actual,
                max_bound=max_bound, cert_valid=cert_valid, flags=flags)


def _special_gemm_bits(A_bits, B_bits):
    m, K = len(A_bits), len(A_bits[0])
    n = len(B_bits[0])
    C = [[0] * n for _ in range(m)]
    flags = []
    for i in range(m):
        for j in range(n):
            nan = False
            infs = []
            any_nonzero = False
            all_neg = True
            for k in range(K):
                ua, ub = int(A_bits[i][k]), int(B_bits[k][j])
                ka, kb = classify(ua), classify(ub)
                if ka == 'nan' or kb == 'nan':
                    nan = True
                elif ka == 'inf' or kb == 'inf':
                    if (ka == 'inf' and kb == 'zero') or (kb == 'inf' and ka == 'zero'):
                        nan = True
                    else:
                        sgn = sign_of(ua) ^ sign_of(ub)
                        infs.append(sgn)
                else:
                    fa, fb = bits_fraction(ua), bits_fraction(ub)
                    if fa != 0 and fb != 0:
                        any_nonzero = True
                        if (fa < 0) ^ (fb < 0):
                            all_neg = False
            if nan:
                C[i][j] = 0x7ff8000000000000
            elif infs:
                if 0 in infs and 1 in infs:
                    C[i][j] = 0x7ff8000000000000
                else:
                    C[i][j] = (infs[0] << 63) | (0x7ff << 52)
            elif not any_nonzero:
                C[i][j] = (1 << 63) if all_neg and K > 0 else 0
            else:
                C[i][j] = 0  # finite path should have been used
            flags.append((nan, bool(infs)))
    return C, flags


def has_special(A_bits, B_bits):
    return any(classify(int(u)) in ('nan', 'inf') for row in A_bits for u in row) or \
           any(classify(int(u)) in ('nan', 'inf') for row in B_bits for u in row)


def gemm_fp64_bits(A_bits, B_bits, s):
    """Run the reference FP64 GEMM path on FP64 bit-pattern matrices."""
    if s not in S_LIST:
        raise ValueError('s must be 14, 15 or 16')
    if has_special(A_bits, B_bits):
        C, flags = _special_gemm_bits(A_bits, B_bits)
        return dict(C_bits=C, special=True, flags=flags)
    return _finite_gemm_bits(A_bits, B_bits, s)


def make_vectors(out_path=None, seed=1234):
    """Generate normal / wide-dynamic-range / cancellation / overflow /
    subnormal / special validation vectors and a binary container read by
    C/HLS testbenches."""
    import random
    rng = random.Random(seed)
    cases = []

    def norm_matrix(m, n, exp_lo=-20, exp_hi=20):
        out = []
        for _ in range(m):
            row = []
            for _ in range(n):
                v = rng.uniform(1.0, 2.0) * (2.0 ** rng.randint(exp_lo, exp_hi))
                if rng.random() < 0.5:
                    v = -v
                row.append(bits_of_float(v))
            out.append(row)
        return out

    for s in S_LIST:
        A = norm_matrix(2, 4, -10, 10)
        B = norm_matrix(4, 2, -10, 10)
        cases.append((f'random_s{s}', s, A, B))
    # wide dynamic range and cancellation
    A = [[bits_of_float(1.0)] + [bits_of_float(2.0 ** -60)] * 3]
    B = [[bits_of_float(1.0)] for _ in range(4)]
    cases.append(('wide_range_s16', 16, A, B))
    A = [[bits_of_float(1.0), bits_of_float(1.3 * 2.0 ** -20)]]
    B = [[bits_of_float(1.0)], [bits_of_float(-(2.0 ** 20))]]
    cases.append(('cancellation_s16', 16, A, B))
    # overflow boundary (finite inputs, output overflow)
    A = [[bits_of_float(2.0 ** 900), bits_of_float(2.0 ** 900)]]
    B = [[bits_of_float(2.0 ** 200)], [bits_of_float(2.0 ** 200)]]
    cases.append(('overflow_s14', 14, A, B))
    # subnormal input / output
    A = [[bits_of_float(2.0 ** -1070), bits_of_float(2.0 ** -1070)]]
    B = [[bits_of_float(2.0 ** -10)], [bits_of_float(2.0 ** -10)]]
    cases.append(('subnormal_s15', 15, A, B))
    # specials: NaN and Inf propagation
    cases.append(('nan_s16', 16,
                  [[0x7ff8000000000000, bits_of_float(1.0)]],
                  [[bits_of_float(1.0)], [bits_of_float(1.0)]]))
    cases.append(('inf_zero_s16', 16,
                  [[0x7ff0000000000000, bits_of_float(1.0)]],
                  [[bits_of_float(0.0)], [bits_of_float(1.0)]]))
    manifest = []
    for name, s, A, B in cases:
        r = gemm_fp64_bits(A, B, s)
        manifest.append(dict(name=name, s=s, M=len(A), N=len(B[0]), K=len(A[0]),
                             C_bits=[[f'{u:016x}' for u in row] for row in r['C_bits']],
                             flags=r.get('flags'), crt_safe=r.get('cert', {}).get('crt_safe'),
                             max_actual=str(r.get('max_actual')), max_bound=str(r.get('max_bound'))))
    if out_path is not None:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open('wb') as f:
            f.write(b'OZF64V1\x00')
            f.write(struct.pack('<I', len(cases)))
            for name, s, A, B in cases:
                r = gemm_fp64_bits(A, B, s)
                nb = name.encode()
                f.write(struct.pack('<I', len(nb)))
                f.write(nb)
                f.write(struct.pack('<IIII', s, len(A), len(B[0]), len(A[0])))
                for row in A:
                    f.write(struct.pack('<' + 'Q' * len(row), *[int(u) for u in row]))
                for row in B:
                    f.write(struct.pack('<' + 'Q' * len(row), *[int(u) for u in row]))
                for row in r['C_bits']:
                    f.write(struct.pack('<' + 'Q' * len(row), *[int(u) for u in row]))
                f.write(struct.pack('<I', 0))
        (out_path.with_suffix('.json')).write_text(json.dumps(manifest, indent=1))
    return cases, manifest


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--vectors', default=str(ROOT / 'sw/fp64/fp64_vectors.bin'))
    args = ap.parse_args()
    cases, manifest = make_vectors(args.vectors)
    print(f'generated {len(cases)} FP64 vectors -> {args.vectors}')
    for m in manifest:
        print(m['name'], 's=', m['s'], 'crt_safe=', m['crt_safe'],
              'max_actual=', m['max_actual'][:24])
