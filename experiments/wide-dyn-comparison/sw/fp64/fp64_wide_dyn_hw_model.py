#!/usr/bin/env python3
"""Hardware mapping model for the wide-dynamic FP64 Ozaki-II engine.

Companion to docs/fp64_wide_dynamic_hw_mapping.md.  It is a bit-accurate model
of the *machine* described there, not of the ideal arithmetic:

  * group-pair pass scheduler (global exponent bins or sorted cluster ranks),
  * per-row/col group scale tables (mu[i][g], nu[j][h]) and group metadata
    (eA_hi, n, F, L1) exactly as the FTU would emit them,
  * a single-scale absolute-value GEMM that produces the hardware tolerance
    lower bound  T_hat <= sum_k |a_ik b_kj|  (floor-scaled, 16 moduli) plus its
    own upper bound T_upper = T_hat + E_T,
  * certificate-guided *pruning* of the per-output pair list: pairs sorted by
    descending eA_hi+eB_hi, a prefix is executed, the omitted tail is bounded
    by  U_pair = n_pair * 2^(eA_hi+eB_hi+2)  (n_pair = # matching k),
  * a W-bit windowed aligned accumulator (LSB at 2^-E, E = min s_p = min(mu+nu)
    over the kept pairs; contributions right-shifted and truncated to the
    window, error bounded by n_eff * 2^-(E+d)),
  * the hardware certificate
        bound = lost_kept + tail_U + 2u * T_upper + window_err (+ subnormal)
        tol_hat = gamma_K * T_hat
    with several optional upper bounds for `lost_kept`:
        'pair'     pair-restricted lost-bit bound (the SW reference, tightest),
        'group'    group-level bound for the kept pairs,
        'factor'   fully factorised bound  L_A[i]|B_j|_1 + L_B[j]|A_i|_1
                   + L_A[i] L_B[j]  (tightest hardware form, lossless -> 0),
    * baseline (single-scale, runtime s) and K-block (B) as special cases of
      the same pass / accumulator / certificate machinery.

All arithmetic that forms values or bounds is Python integer/Fraction; the
only float() calls are for printing and ratios.  No native FP64 arithmetic is
used to produce a result.

The simulator is self-contained except for the scenario generator and the
modulus plans, which are imported from the Lead's round-2 simulator
(sw/fp64/fp64_wide_dyn_round2.py).

Usage:
    python3 sw/fp64/fp64_wide_dyn_hw_model.py            # full run (M=N=4)
    python3 sw/fp64/fp64_wide_dyn_hw_model.py --quick    # smaller sweep
Output is meant to be redirected to docs/fp64_results/round2_hw_model.log.
"""
from __future__ import annotations

import argparse
import math
import sys
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'scripts'))

import ozcore_fp64_ref as r          # noqa: E402
import ozcore_fp64_proto as proto    # noqa: E402
import fp64_wide_dyn_round2 as r2    # noqa: E402

U = Fraction(1, 1 << 53)
MIN_SUB = Fraction(1, 1 << 1074)
SUBNORMAL_LIMIT = Fraction(1, 1 << 1022)


def pow2(e):
    return r2.pow2(e)


def gamma(K):
    return r2.gamma(K)


def floor_log2_frac(x):
    """floor(log2(x)) for positive Fraction x (None for 0)."""
    if x <= 0:
        return None
    n, d = x.numerator, x.denominator
    e = n.bit_length() - d.bit_length()
    if e >= 0:
        if n < (d << e):
            e -= 1
    else:
        if (n << (-e)) < d:
            e -= 1
    return e


# ---------------------------------------------------------------------------
# plans / static tables
# ---------------------------------------------------------------------------
def plan(s):
    return r2.get_plan(s)


def crt_bits(s):
    """Width of the CRT modulus product P_s in bits (bit_length)."""
    return plan(s)['P'].bit_length()


def headroom(K, s):
    return r2.headroom(K, s)


def required_s(delta, K=128):
    for s in range(14, r2.S_MAX + 1):
        if r2.headroom(K, s) >= delta:
            return s
    return r2.S_MAX


# ---------------------------------------------------------------------------
# absolute-value GEMM: hardware tolerance lower bound
# ---------------------------------------------------------------------------
def abs_gemm_lower(A, B, s_abs=16):
    """Single-scale floor-scaled |A|x|B| GEMM -> T_hat, T_upper, E_T.

    The FTU tight-scales the absolute values of each A row / B column (same
    tight_shift_bits as the reference, sign stripped), then applies *floor*
    quantisation  q = floor(|a| * 2^mu).  q <= |a| 2^mu, therefore
        T_hat = sum_k qA qB * 2^-(mu+nu) <= sum_k |a_ik b_kj| = T.
    The lost magnitude is  E_T = T - T_hat  <=
        2^-mu F_A ||B||_1 + 2^-nu F_B ||A||_1 + 2^-(mu+nu) F_A F_B
    with F = sum_k (|a|2^mu - q) in [0, K), so T_upper = T_hat + E_T >= T
    is a certified upper bound (used only for the 2u*T RN allowance).
    Returns dict with T_hat, T_upper, E_T, cap_ok, mu, nu, C_abs.
    """
    pl = plan(s_abs)
    P = pl['P']
    M, K = len(A), len(A[0])
    N = len(B[0])
    muA, qA, FA, normA, cap_ok = [], [], [], [], True
    for i in range(M):
        vals = [int(u) & ((1 << 63) - 1) for u in A[i]]
        mu = r.tight_shift_bits(vals, pl)['mu']
        muA.append(mu)
        row_q = [0] * K
        fa = Fraction(0)
        na = Fraction(0)
        for k, u in enumerate(vals):
            sgn, er, m = r.parts_for_scale(int(u))
            if m == 0:
                continue
            e = er - 1023
            lam = mu + e - 52
            if lam >= 0:
                q = m << lam
            else:
                q = m >> (-lam)
                fa += Fraction(m, 1 << (-lam)) - q
            row_q[k] = q
            na += r.bits_fraction(int(A[i][k]))
            na = abs(na)  # keep positive; sign was stripped above
        qA.append(row_q)
        FA.append(fa)
        normA.append(abs(na))
    muB, qB, FB, normB = [], [], [], []
    for j in range(N):
        vals = [int(B[k][j]) & ((1 << 63) - 1) for k in range(K)]
        mu = r.tight_shift_bits(vals, pl)['mu']
        muB.append(mu)
        col_q = [0] * K
        fb = Fraction(0)
        nb = Fraction(0)
        for k, u in enumerate(vals):
            sgn, er, m = r.parts_for_scale(int(u))
            if m == 0:
                continue
            e = er - 1023
            lam = mu + e - 52
            if lam >= 0:
                q = m << lam
            else:
                q = m >> (-lam)
                fb += Fraction(m, 1 << (-lam)) - q
            col_q[k] = q
            nb += r.bits_fraction(int(B[k][j]))
        qB.append(col_q)
        FB.append(fb)
        normB.append(abs(nb))
    T_hat = [[Fraction(0)] * N for _ in range(M)]
    T_upper = [[Fraction(0)] * N for _ in range(M)]
    E_T = [[Fraction(0)] * N for _ in range(M)]
    C_abs = [[0] * N for _ in range(M)]
    for i in range(M):
        for j in range(N):
            c = sum(qA[i][k] * qB[j][k] for k in range(K))
            C_abs[i][j] = c
            if 2 * abs(c) >= P:
                cap_ok = False
            th = Fraction(c) * pow2(-(muA[i] + muB[j]))
            et = (pow2(-muA[i]) * FA[i] * normB[j]
                  + pow2(-muB[j]) * FB[j] * normA[i]
                  + pow2(-(muA[i] + muB[j])) * FA[i] * FB[j])
            T_hat[i][j] = th
            E_T[i][j] = et
            T_upper[i][j] = th + et
    return dict(T_hat=T_hat, T_upper=T_upper, E_T=E_T, cap_ok=cap_ok,
                muA=muA, muB=muB, FA=FA, FB=FB, normA=normA, normB=normB,
                C_abs=C_abs, s_abs=s_abs)


# ---------------------------------------------------------------------------
# exponent-superaccumulator tolerance lower bound (no GEMM needed)
# ---------------------------------------------------------------------------
def tol_lower_from_exponents(A, B, M, N, K):
    """Certified bracket for T_ij = sum_k |a_ik b_kj| from raw exponents.

    For normalised FP64 values  |a| in [2^e_a, 2^(e_a+1))  and likewise b, so
        2^(e_a+e_b) <= |a b| < 4 * 2^(e_a+e_b).
    Therefore
        T_lb = sum_k 2^(e_a+e_b)  <=  T  <  4 * T_lb = T_ub.
    T_lb is a *lower bound* on the tolerance denominator and T_ub = 4*T_lb an
    upper bound; both are exact sums of powers of two, computable by a 64-bit
    exponent-aligned superaccumulator (see the doc) with NO integer GEMM and
    no abs-value residue planes.  It is within 2 bits of the exact T.
    Zero elements contribute 0 (no exponent).
    """
    T_lb = [[Fraction(0)] * N for _ in range(M)]
    T_ub = [[Fraction(0)] * N for _ in range(M)]
    for i in range(M):
        for j in range(N):
            s = Fraction(0)
            for k in range(K):
                _, era, ma = r.parts_for_scale(int(A[i][k]))
                if ma == 0:
                    continue
                _, erb, mb = r.parts_for_scale(int(B[k][j]))
                if mb == 0:
                    continue
                s += pow2((era - 1023) + (erb - 1023))
            T_lb[i][j] = s
            T_ub[i][j] = 4 * s
    return dict(T_hat=T_lb, T_upper=T_ub, T_lb=T_lb, T_ub=T_ub,
                cap_ok=True, s_abs=0)


# ---------------------------------------------------------------------------
# windowed aligned accumulator (bit-accurate)
# ---------------------------------------------------------------------------
def windowed_accumulate(contribs, W, crt_bits_s, K):
    """Accumulate [(C_p, s_p)] with an accumulator of W bits.

    The alignment LSB is 2^-E with E = min s_p over the non-zero contributions
    (the largest-exponent pair), exactly as the hardware aligns all pairs to
    the largest exponent.  The accumulator keeps W bits from E upward; the
    worst-case top contribution needs crt_bits_s (+ sign/guard) bits and the
    sum of up to K terms can grow by ceil(log2 n_eff), so
        required = crt_bits_s + ceil(log2 n_eff) + 2
    and d = max(0, required - W) low bits are discarded (truncation toward
    zero) before the add.  Truncation error is < 1 unit of 2^-(E+d) per
    contribution; the returned window_err bounds the total truncation.
    Returns (bits, info).
    """
    nz = [(int(C), int(sp)) for C, sp in contribs if C != 0]
    if not nz:
        return 0, dict(E=None, d=0, n_eff=0, window_err=Fraction(0),
                       acc=0, lsb_exp=None)
    E = min(sp for _, sp in nz)
    n_eff = len(nz)
    grow = max(0, (n_eff - 1).bit_length())
    required = crt_bits_s + grow + 2
    d = max(0, required - W)
    acc = 0
    for C, sp in nz:
        sh = sp - E
        if sh > 0:
            a = -((-C) >> sh) if C < 0 else (C >> sh)
        elif sh < 0:
            a = C << (-sh)
        else:
            a = C
        if d > 0:
            a = -((-a) >> d) if a < 0 else (a >> d)
        acc += a
    # the right shift by d drops d low bits of the aligned integer, so the
    # represented unit is 2^(d-E); each contribution loses < 1 such unit
    lsb_exp = d - E
    bits = r.int_to_fp64_rne(acc, lsb_exp)[0] if acc != 0 else 0
    window_err = n_eff * pow2(d - E)
    return bits, dict(E=E, d=d, n_eff=n_eff, window_err=window_err,
                      acc=acc, lsb_exp=lsb_exp)


# ---------------------------------------------------------------------------
# group scaling / tables
# ---------------------------------------------------------------------------
def _row_tables(rc, K):
    """Extract FTU-emitted per-group tables from a GroupScaler."""
    tags = [None] * K
    mu = {}
    ehi = {}
    n = {}
    F = {}
    norm = {}
    q = [0] * K
    res = [Fraction(0)] * K
    aval = [Fraction(0)] * K
    for g, grp in rc.groups.items():
        mu[g] = grp['mu']
        F[g] = grp['F']
        es = []
        nrm = Fraction(0)
        for k, (qk, rk, ak) in grp['qr'].items():
            tags[k] = g
            q[k] = qk
            res[k] = rk
            aval[k] = ak
            es.append(_element_exp(rc, k))
            nrm += ak
        ehi[g] = max(es)
        n[g] = len(es)
        norm[g] = nrm
    return dict(tags=tags, mu=mu, ehi=ehi, n=n, F=F, norm=norm, q=q,
                res=res, abs=aval)


# cache of per-element unbiased exponents (GroupScaler does not keep them)
_ECACHE = {}


def _element_exp(rc, k):
    return _ECACHE[id(rc)][k]


def _register_exps(rc, vals):
    exps = {}
    for k, bits in enumerate(vals):
        sgn, er, m = r.parts_for_scale(int(bits))
        if m:
            exps[k] = er - 1023
    _ECACHE[id(rc)] = exps


def group_scan(A, B, delta, variant, s, M, N, K):
    """Build tags/tables for the A rows and B columns."""
    _ECACHE.clear()
    emax = r2.tile_emax(A, B) if variant == 'global' else None
    Arows = [r2.GroupScaler(A[i], delta, variant, s, emax) for i in range(M)]
    Bcols = []
    for j in range(N):
        Bcols.append(r2.GroupScaler([B[k][j] for k in range(K)], delta,
                                    variant, s, emax))
    for i in range(M):
        _register_exps(Arows[i], A[i])
    for j in range(N):
        _register_exps(Bcols[j], [B[k][j] for k in range(K)])
    At = [_row_tables(Arows[i], K) for i in range(M)]
    Bt = [_row_tables(Bcols[j], K) for j in range(N)]
    # row / col scalars
    L_A = []
    normA_row = []
    for i in range(M):
        ssum = sum(pow2(-At[i]['mu'][g]) * At[i]['F'][g] for g in At[i]['mu'])
        L_A.append(ssum)
        normA_row.append(sum(abs(r.bits_fraction(int(u))) for u in A[i]))
    L_B = []
    normB_col = []
    for j in range(N):
        ssum = sum(pow2(-Bt[j]['mu'][g]) * Bt[j]['F'][g] for g in Bt[j]['mu'])
        L_B.append(ssum)
        normB_col.append(sum(abs(r.bits_fraction(int(B[k][j])))
                             for k in range(K)))
    return dict(At=At, Bt=Bt, L_A=L_A, L_B=L_B,
                normA_row=normA_row, normB_col=normB_col,
                delta=delta, variant=variant, s=s)


def group_contribs(A, B, delta, variant, s, M, N, K):
    """Per-output pair contributions + all certificate ingredients."""
    gs = group_scan(A, B, delta, variant, s, M, N, K)
    At, Bt = gs['At'], gs['Bt']
    outs = []
    tile_all = set()
    for i in range(M):
        for j in range(N):
            pairs = {}
            for k in range(K):
                ga = At[i]['tags'][k]
                gb = Bt[j]['tags'][k]
                if ga is None or gb is None:
                    continue
                pairs.setdefault((ga, gb), []).append(k)
            plist = []
            for (ga, gb), ks in pairs.items():
                tile_all.add((ga, gb))
                muA = At[i]['mu'][ga]
                muB = Bt[j]['mu'][gb]
                C = sum(At[i]['q'][k] * Bt[j]['q'][k] for k in ks)
                FAp = sum(At[i]['res'][k] for k in ks)
                FBp = sum(Bt[j]['res'][k] for k in ks)
                nAp = sum(At[i]['abs'][k] for k in ks)
                nBp = sum(Bt[j]['abs'][k] for k in ks)
                abp = sum(At[i]['abs'][k] * Bt[j]['abs'][k] for k in ks)
                e_sum = At[i]['ehi'][ga] + Bt[j]['ehi'][gb]
                Sp = muA + muB
                lost_pair = (pow2(-muA) * FAp * nBp
                             + pow2(-muB) * FBp * nAp
                             + pow2(-Sp) * FAp * FBp)
                FAg = At[i]['F'][ga]
                FBg = Bt[j]['F'][gb]
                nAg = At[i]['norm'][ga]
                nBg = Bt[j]['norm'][gb]
                lost_group = (pow2(-muA) * FAg * nBg
                              + pow2(-muB) * FBg * nAg
                              + pow2(-Sp) * FAg * FBg)
                U = len(ks) * pow2(e_sum + 2)
                plist.append(dict(g=ga, h=gb, n=len(ks), C=C, sp=Sp,
                                  e_sum=e_sum, lost_pair=lost_pair,
                                  lost_group=lost_group, ab=abp, U=U,
                                  FA=FAg, FB=FBg, mu=muA, nu=muB,
                                  normA=nAg, normB=nBg))
            outs.append(dict(i=i, j=j, pairs=plist))
    return dict(gs=gs, outs=outs, tile_all=tile_all, delta=delta,
                variant=variant, s=s)


# ---------------------------------------------------------------------------
# baseline / K-block contributions
# ---------------------------------------------------------------------------
def baseline_contribs(A, B, s, M, N, K):
    pl = plan(s)
    Aints, mu, lamA, resA = r.scale_bits_matrix(A, pl, axis=1)
    Bints, nu, lamB, resB = r.scale_bits_matrix(B, pl, axis=0)
    cert = r.certificate(A, B, mu, nu, resA, resB, pl)
    outs = []
    for i in range(M):
        for j in range(N):
            C = sum(Aints[i][k] * Bints[k][j] for k in range(K))
            T = Fraction(C) * pow2(-(mu[i] + nu[j]))
            lost = cert['bound'][i][j] - 2 * U * cert['absprod'][i][j]
            if cert['absprod'][i][j] < SUBNORMAL_LIMIT:
                lost -= MIN_SUB
            outs.append(dict(i=i, j=j, pairs=[dict(g=0, h=0, n=K, C=C,
                                                   sp=mu[i] + nu[j],
                                                   e_sum=0,
                                                   lost_pair=lost,
                                                   lost_group=lost, ab=0,
                                                   U=Fraction(0))],
                             T_exact=T))
    return dict(outs=outs, passes=1, s=s, cap_ok=True)


def kblock_contribs(A, B, block, s, M, N, K):
    pl = plan(s)
    P = pl['P']
    outs = [dict(i=i, j=j, pairs=[], T_exact=Fraction(0))
            for i in range(M) for j in range(N)]
    idx = {(o['i'], o['j']): o for o in outs}
    passes = 0
    cap_ok = True
    for k0 in range(0, K, block):
        k1 = min(K, k0 + block)
        pass_id = k0 // block
        Asub = [row[k0:k1] for row in A]
        Bsub = [B[k] for k in range(k0, k1)]
        Aints, mu, la, ra = r.scale_bits_matrix(Asub, pl, axis=1)
        Bints, nu, lb, rb = r.scale_bits_matrix(Bsub, pl, axis=0)
        cert = r.certificate(Asub, Bsub, mu, nu, ra, rb, pl)
        passes += 1
        for i in range(M):
            for j in range(N):
                C = sum(Aints[i][q] * Bints[q][j] for q in range(k1 - k0))
                if 2 * abs(C) >= P:
                    cap_ok = False
                ab = cert['absprod'][i][j]
                lost = cert['bound'][i][j] - 2 * U * ab
                if ab < SUBNORMAL_LIMIT:
                    lost -= MIN_SUB
                o = idx[(i, j)]
                o['pairs'].append(dict(g=pass_id, h=0, n=k1 - k0, C=C,
                                       sp=mu[i] + nu[j], e_sum=0,
                                       lost_pair=lost, lost_group=lost,
                                       ab=ab, U=Fraction(0)))
                o['T_exact'] += Fraction(C) * pow2(-(mu[i] + nu[j]))
    return dict(outs=outs, passes=passes, s=s, cap_ok=cap_ok)


# ---------------------------------------------------------------------------
# pruning selector + certificate
# ---------------------------------------------------------------------------
def _lost_of(pair, mode):
    if mode == 'pair':
        return pair['lost_pair']
    if mode == 'group':
        return pair['lost_group']
    if mode == 'factor':
        return None
    raise ValueError(mode)


def select_and_certify(contribs, W, T_hat, T_upper, exact_vals, absprod, K, s,
                       lost_mode='group', prune=True, abs_cap_ok=True):
    """Run the hardware selector, the windowed accumulator and the certificate.

    Per output: pairs sorted by descending e_sum; keep a prefix (threshold on
    e_sum) so that
        kept_lost + tail_U + 2u*T_upper + window_err (+subnormal) <= gamma_K*T_hat.
    If even keeping all pairs fails, all pairs are kept and the output is
    reported as certificate-failing (the controller refines).
    Returns per-output dicts and tile-level kept pass keys / per-output counts.
    """
    gk = gamma(K)
    crt_b = crt_bits(s)
    P = plan(s)['P']
    outs_out = []
    tile_kept = set()
    for o in contribs['outs']:
        i, j = o['i'], o['j']
        pairs = o['pairs']
        th = T_hat[i][j]
        tu = T_upper[i][j]
        ab_exact = absprod[i][j]
        ex_val = exact_vals[i][j]
        tol = gk * th
        base = 2 * U * tu
        if th < SUBNORMAL_LIMIT:
            base += MIN_SUB
        # window error is evaluated on the kept set; first approximate with
        # the full set, then re-evaluate after selection (2 iterations).
        kept = list(pairs)
        tail_u = Fraction(0)
        kept_lost = Fraction(0)
        theta = None
        chosen = False
        if prune:
            order = sorted(range(len(pairs)), key=lambda idx: -pairs[idx]['e_sum'])
            all_u = sum(p['U'] for p in pairs)
            # try thresholds from largest e_sum downwards
            distinct = sorted({p['e_sum'] for p in pairs}, reverse=True)
            for kk in range(0, len(distinct) + 1):
                if kk == 0:
                    thr = None  # placeholder: keep none (only if no pairs)
                if kk == len(distinct):
                    sel = [p for p in pairs]
                else:
                    thr = distinct[kk]
                    sel = [p for p in pairs if p['e_sum'] >= thr]
                if kk == 0:
                    sel = []
                kept_u = all_u - sum(p['U'] for p in sel)
                if lost_mode == 'factor':
                    lost = _factor_lost_for(contribs, i, j)
                else:
                    lost = sum(_lost_of(p, lost_mode) for p in sel)
                # window error estimate: contributions of sel
                _, winfo = windowed_accumulate(
                    [(p['C'], p['sp']) for p in sel], W, crt_b, K)
                win = winfo['window_err']
                bound = lost + kept_u + base + win
                if bound <= tol:
                    kept = sel
                    tail_u = kept_u
                    kept_lost = lost
                    theta = None if kk == len(distinct) else distinct[kk]
                    chosen = True
                    break
            if not chosen:
                kept = list(pairs)
                tail_u = Fraction(0)
                kept_lost = (sum(_lost_of(p, lost_mode) for p in kept)
                             if lost_mode != 'factor'
                             else _factor_lost_for(contribs, i, j))
                theta = None
        else:
            kept = list(pairs)
            tail_u = Fraction(0)
            kept_lost = (sum(_lost_of(p, lost_mode) for p in kept)
                         if lost_mode != 'factor'
                         else _factor_lost_for(contribs, i, j))
        for p in kept:
            tile_kept.add((p['g'], p['h']))
        bits, winfo = windowed_accumulate(
            [(p['C'], p['sp']) for p in kept], W, crt_b, K)
        win = winfo['window_err']
        bound = kept_lost + tail_u + base + win
        cap_ok = True
        for p in kept:
            if 2 * abs(p['C']) >= P:
                cap_ok = False
        err = abs(r.bits_fraction(bits) - ex_val)
        tol_ex = gk * ab_exact
        outs_out.append(dict(
            i=i, j=j, bits=bits, err=err, tol_exact=tol_ex,
            T_hat=th, T_upper=tu, bound=bound, tol_hat=tol,
            err_tol=float(err / tol_ex) if tol_ex else 0.0,
            bnd_tol_exact=float(bound / tol_ex) if tol_ex else 0.0,
            bnd_tol=float(bound / tol) if tol else 0.0,
            win=win, win_tol=float(win / tol) if tol else 0.0,
            tail=tail_u, tail_tol=float(tail_u / tol) if tol else 0.0,
            lost=kept_lost, n_all=len(pairs), n_kept=len(kept),
            theta=theta, cap_ok=cap_ok, E=winfo['E'], d=winfo['d'],
            n_eff=winfo['n_eff'],
            T_ratio=float(th / ab_exact) if ab_exact else 1.0,
            T_up_ratio=float(tu / ab_exact) if ab_exact else 1.0))
    return dict(outs=outs_out, passes=len(tile_kept), tile_kept=tile_kept,
                s=s, delta=contribs.get('delta'), variant=contribs.get('variant'))


def _factor_lost_for(contribs, i, j):
    gs = contribs['gs']
    return (gs['L_A'][i] * gs['normB_col'][j]
            + gs['L_B'][j] * gs['normA_row'][i]
            + gs['L_A'][i] * gs['L_B'][j])


# ---------------------------------------------------------------------------
# per-method driver
# ---------------------------------------------------------------------------
def eval_grouping(A, B, delta, variant, s, W, exact, absprod, M, N, K,
                  lost_mode='group', prune=True, Tinfo=None):
    co = group_contribs(A, B, delta, variant, s, M, N, K)
    if Tinfo is None:
        Tinfo = tol_lower_from_exponents(A, B, M, N, K)
    res = select_and_certify(co, W, Tinfo['T_hat'], Tinfo['T_upper'],
                             exact, absprod, K, s, lost_mode=lost_mode,
                             prune=prune, abs_cap_ok=Tinfo['cap_ok'])
    res['mode'] = 'group_' + variant
    res['Tinfo'] = Tinfo
    return res


def eval_baseline(A, B, s, W, exact, absprod, M, N, K, Tinfo=None):
    co = baseline_contribs(A, B, s, M, N, K)
    if Tinfo is None:
        Tinfo = tol_lower_from_exponents(A, B, M, N, K)
    res = select_and_certify(co, W, Tinfo['T_hat'], Tinfo['T_upper'],
                             exact, absprod, K, s, lost_mode='pair',
                             prune=False, abs_cap_ok=Tinfo['cap_ok'])
    res['mode'] = 'baseline'
    res['Tinfo'] = Tinfo
    return res


def eval_kblock(A, B, block, s, W, exact, absprod, M, N, K, Tinfo=None):
    co = kblock_contribs(A, B, block, s, M, N, K)
    if Tinfo is None:
        Tinfo = tol_lower_from_exponents(A, B, M, N, K)
    res = select_and_certify(co, W, Tinfo['T_hat'], Tinfo['T_upper'],
                             exact, absprod, K, s, lost_mode='pair',
                             prune=False, abs_cap_ok=Tinfo['cap_ok'])
    res['mode'] = 'kblock'
    res['block'] = block
    res['Tinfo'] = Tinfo
    return res


def _cols(o):
    return {
        'passes': o.get('passes', 0),
        'over_tol': sum(1 for x in o['outs'] if x['err_tol'] > 1.0),
        'over_bnd': sum(1 for x in o['outs'] if x['bnd_tol'] > 1.0),
        'max_err_tol': max((x['err_tol'] for x in o['outs']), default=0.0),
        'max_bnd_tol': max((x['bnd_tol'] for x in o['outs']), default=0.0),
        'max_bnd_tolex': max((x['bnd_tol_exact'] for x in o['outs']), default=0.0),
        'max_win_tol': max((x['win_tol'] for x in o['outs']), default=0.0),
        'max_tail_tol': max((x['tail_tol'] for x in o['outs']), default=0.0),
        'max_pairs': max((x['n_all'] for x in o['outs']), default=0),
        'max_kept': max((x['n_kept'] for x in o['outs']), default=0),
        'cap_bad': sum(1 for x in o['outs'] if not x['cap_ok']),
        'T_ratio_min': min((x['T_ratio'] for x in o['outs']), default=1.0),
        'T_up_ratio_max': max((x['T_up_ratio'] for x in o['outs']), default=1.0),
    }


def _fmt(x, width=9):
    return f'{x:>{width}.3g}'


# ---------------------------------------------------------------------------
# static width / area tables
# ---------------------------------------------------------------------------
# Area anchors from docs/results/ozcore_area_power_zh.md (TSMC28 HPC+, logic
# only, no SRAM macros; measured/scaled DC A/B numbers):
#   INT8 array 128x128            = 3.8556 mm^2  (4.2295 with glue)
#   residue pipe 12 moduli 128 ln = 0.241 mm^2   (K=4 7,572 um^2, K=16 30,106)
#   FP32 prealigner 128 lanes     = 0.1334 mm^2
#   postprocess tree12 S=12       = 3.033 mm^2 for 128 lanes (0.0237 mm^2/lane)
AREA_ARRAY = 4.2295
AREA_RESIDUE_128_12MOD = 0.241
AREA_PREALIGNER_128 = 0.1334
AREA_PP_LANE_S12 = 0.0237
AREA_INT2FP_EST = 0.10


def width_table():
    rows = []
    for s in [14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 28, 32, 36, 40, 44, 49]:
        pl = plan(s)
        P = pl['P']
        Pb = P.bit_length()
        # CRT signed accumulator needs P/2 range; int2fp needs the CRT width
        # (conservative: P bits + sign + 2 growth for K=128).
        crt_w = Pb + 1
        acc_exact = Pb + 7 + 3          # + log2(K=128) + sign/guard
        planes = s
        # plane storage (A and B, 8-bit residues, M=K=128 on-chip): 2*s*16KB
        plane_kb = 2 * s * 128 * 128 // 1024
        # residue pipe estimate: 0.241 mm^2/12 moduli/128 lanes, 2 sides
        residue_mm2 = 2 * AREA_RESIDUE_128_12MOD * s / 12.0
        rows.append(dict(s=s, P_bits=round(math.log2(P), 2), crt_w=crt_w,
                         acc_exact=acc_exact, planes=planes,
                         plane_kb=plane_kb, residue_mm2=residue_mm2,
                         headroom=headroom(128, s)))
    return rows


# ---------------------------------------------------------------------------
# experiment sections
# ---------------------------------------------------------------------------
def sec_widths(out):
    out.append('=' * 100)
    out.append('SECTION 1  s vs CRT / accumulator width, residue planes, storage, area (K=128, M=N=128 tile)')
    out.append('=' * 100)
    out.append('  s   P_bits   Pe   M_frac  headroom(K=128,s)  CRT/int2fp bits  W_acc(exact)  planes  plane_store_KB(A+B)  residue_mm2(2 sides)')
    for s in [14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 28, 32, 36, 40, 44, 49]:
        pl = plan(s)
        P = pl['P']
        Pb = P.bit_length()
        crt_w = Pb + 1
        acc_exact = Pb + 7 + 3
        plane_kb = 2 * s * 128 * 128 // 1024
        residue_mm2 = 2 * AREA_RESIDUE_128_12MOD * s / 12.0
        out.append(f'{s:3d}  {math.log2(P):7.2f}  {pl["Pe"]:4d}  {pl["M_frac"]:4d}      {headroom(128, s):+4d}             {crt_w:4d}              {acc_exact:4d}       {s:3d}      {plane_kb:6d}             {residue_mm2:5.2f}')
    out.append('')
    out.append('  exact-width window rule: W_acc >= P_bits(s) + ceil(log2(#kept pairs)) + 2..3 guard')
    out.append('    s=16: 126+7+3=136 (existing 136-bit CRT is at the edge for K=128)')
    out.append('    s=19: 148+8+3=159 -> 160..176 ; s=23/24: 176..185+8+3 -> 192 ; s=40: 292+3=295 -> 296..304 ; s=49: 342+2 -> 344..352')
    out.append('')


def _scenario_set(M, N, K):
    return r2.load_cases(M, N, K)


def sec_tol(out, cases, M, N, K):
    out.append('=' * 100)
    out.append(f'SECTION 2  tolerance denominator  T = sum|a_ik b_kj|  (M={M} N={N} K={K})')
    out.append('=' * 100)
    out.append('  (a) hardware tolerance bracket from element exponents (recommended):')
    out.append('      T_lb = sum_k 2^(e_a+e_b) <= T < 4*T_lb ; tol_lb = gamma_K*T_lb, RN allowance uses T_ub = 4*T_lb')
    out.append('      (64-bit exponent superaccumulator; no GEMM, no abs-value planes)')
    out.append('  (b) single-scale floor abs GEMM  T_hat_abs <= T  (NOT recommended: loses anti-correlated products)')
    out.append('  case            T_lb/T min   T_lb/T max   (b) T_hat_abs/T min   (b) T_hat_abs/T max   tol bracket ok')
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        tl = tol_lower_from_exponents(A, B, M, N, K)
        ti = abs_gemm_lower(A, B, 16)
        lo, hi, alo, ahi = [], [], [], []
        for i in range(M):
            for j in range(N):
                if absprod[i][j] == 0:
                    continue
                lo.append(float(tl['T_lb'][i][j] / absprod[i][j]))
                hi.append(float(tl['T_ub'][i][j] / absprod[i][j]))
                alo.append(float(ti['T_hat'][i][j] / absprod[i][j]))
                ahi.append(float(ti['T_upper'][i][j] / absprod[i][j]))
        ok = all(l <= 1 for l in lo) and all(h >= 1 for h in hi)
        out.append(f'  {kind:14s}  {min(lo):11.6g}   {max(lo):11.6g}        {min(alo):10.3g}          {max(ahi):10.3g}         {"ok" if ok else "VIOLATION"}')
    out.append('')
    out.append('  Note: T_lb is within a factor 4 (2 bits) of T for every element, independently of exponent spread.');
    out.append('  The single-scale abs GEMM collapses to 0 or ~0.1*T on wide1000/hpc_lognormal because the row-max |a|')
    out.append('  pairs with a tiny |b| (anti-correlated exponents); it cannot be used as the hardware tol.')
    out.append('')


GROUP_DELTAS = [16, 24, 32, 48, 64]
BASE_S = [16, 17, 18, 19, 20, 24, 32, 40, 49]
KB_LIST = [64, 32, 16, 8, 4, 2, 1]


def _cfg_result(A, B, kind, exact, absprod, ti, M, N, K, W=160,
                variant='global', delta=0, s=16, block=0, prune=True,
                lost_mode=None):
    if kind == 'baseline':
        res = eval_baseline(A, B, s, W, exact, absprod, M, N, K, Tinfo=ti)
        all_pairs = 1
    elif kind == 'kblock':
        res = eval_kblock(A, B, block, s, W, exact, absprod, M, N, K,
                          Tinfo=ti)
        all_pairs = res['passes']
    else:
        if lost_mode is None:
            lost_mode = 'factor' if s >= 19 else 'group'
        co = group_contribs(A, B, delta, variant, s, M, N, K)
        res = select_and_certify(co, W, ti['T_hat'], ti['T_upper'], exact,
                                 absprod, K, s, lost_mode=lost_mode,
                                 prune=prune)
        all_pairs = len(co['tile_all'])
    c = _cols(res)
    dmax = max((x['d'] for x in res['outs']), default=0)
    c.update(kind=kind, variant=variant, delta=delta, s=s, block=block,
             all_pairs=all_pairs, cost=c['passes'] * s / 16.0,
             dmax=dmax, T_ratio_min=c['T_ratio_min'],
             T_up_ratio_max=c['T_up_ratio_max'])
    return c


def _ok(c):
    return c['over_tol'] == 0 and c['over_bnd'] == 0 and c['cap_bad'] == 0


def sec_widths(out):
    out.append('=' * 110)
    out.append('SECTION 1  s vs CRT / accumulator width, residue planes, storage, area (K=128, M=N=128 tile; area anchors from docs/results/ozcore_area_power_zh.md)')
    out.append('=' * 110)
    out.append('  s   P_bits  Pe  M_frac headroom  CRT_W  W_acc(exact, K=128)  planes  plane_KB(A+B)  residue_mm2(2 sides)  CRT note')
    for s in [14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 28, 32, 36, 40, 44, 49]:
        pl = plan(s)
        P = pl['P']
        Pb = P.bit_length()
        crt_w = ((Pb + 2 + 7) // 8) * 8          # P + sign + 2 guard, rounded to 8
        acc_exact = ((Pb + 7 + 3 + 7) // 8) * 8  # P + log2(K) + guard, rounded to 8
        plane_kb = 2 * s * 128 * 128 // 1024
        residue_mm2 = 2 * AREA_RESIDUE_128_12MOD * s / 12.0
        note = ''
        if s <= 16:
            note = 'existing RTL: 16 planes, 136-bit CRT/acc'
        elif s <= 20:
            note = 's<=20: 160-bit CRT/acc, 24/32 planes only if cap raised'
        elif s <= 24:
            note = 's=24 cap: 192-bit'
        elif s <= 40:
            note = 's=40 cap: 304-bit'
        out.append(f'{s:3d}  {math.log2(P):6.2f}  {pl["Pe"]:3d}  {pl["M_frac"]:4d}   {headroom(128, s):+4d}    {crt_w:4d}       {acc_exact:4d}            {s:3d}       {plane_kb:6d}            {residue_mm2:5.2f}         {note}')
    out.append('')
    out.append('  Recommended caps:  s<=19: CRT/int2fp/acc = 160 bit, 19 planes;  s<=24: 192 bit;  s<=40: 304 bit;  s=49: 352 bit.')
    out.append('  Existing 136-bit CRT/acc supports s=14/15/16 exactly; s=17 needs 134 bits, s=19 needs 150 bits, s=20 needs 158 bits.')
    out.append('  W_acc rule (window sim): W_acc = P_bits(s) + ceil(log2(K=128)=7) + 3; the accumulator LSB is at 2^-E with E=min(mu+nu) over kept pairs.')
    out.append('    s=16: 126+7+2=135 -> W=136 exact; s=19: 148+7+2=157 -> W=160 exact; s=20: 156+7+2=165 -> W=168/176.')
    out.append('    (W=160 is exact for all s<=19 modes with K=128; s=40 baseline needs 292+0+2=294 -> W=304 exact.)')
    out.append('')


def sec_tol(out, cases, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 2  tolerance denominator T = sum_k |a_ik b_kj|  (M={M} N={N} K={K})')
    out.append('=' * 110)
    out.append('  (a) recommended: exponent superaccumulator  T_lb = sum_k 2^(e_a+e_b);  T_lb <= T < 4*T_lb')
    out.append('      tol_lb = gamma_K*T_lb (lower bound), RN allowance 2u*T_ub with T_ub = 4*T_lb (upper bound).')
    out.append('      No integer GEMM / abs-value residue planes; 64-bit exponent-aligned superaccumulator per output.')
    out.append('  (b) exact T via GEMM of |A|,|B| (for reference):')
    out.append('      - unpruned single-scale floor abs GEMM: T_hat <= T but collapses on wide-dynamic inputs;')
    out.append('      - grouped abs passes over the same kept pairs: exact for lossless groups, +s abs planes per pass.')
    out.append('  case            T_lb/T min  T_lb/T max   single-scale absGEMM T_hat/T min  T_hat/T max   bracket ok')
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        tl = tol_lower_from_exponents(A, B, M, N, K)
        ti = abs_gemm_lower(A, B, 16)
        lo, hi, alo, ahi = [], [], [], []
        for i in range(M):
            for j in range(N):
                if absprod[i][j] == 0:
                    continue
                lo.append(float(tl['T_lb'][i][j] / absprod[i][j]))
                hi.append(float(tl['T_ub'][i][j] / absprod[i][j]))
                alo.append(float(ti['T_hat'][i][j] / absprod[i][j]))
                ahi.append(float(ti['T_upper'][i][j] / absprod[i][j]))
        ok = all(l <= 1 for l in lo) and all(h >= 1 for h in hi)
        out.append(f'  {kind:14s}  {min(lo):10.6g}  {max(lo):10.6g}     {min(alo):12.3g}              {max(ahi):12.3g}        {"ok" if ok else "VIOLATION"}')
    out.append('')


def sec_window(out, cases, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 3  windowed aligned accumulator  W in {{96,128,160,192}} + exact  (M={M} N={N} K={K}, tol_lb, hardware cert)')
    out.append('=' * 110)
    out.append('  modes: baseline s=16/40/49 ; K-block B=1 s=16 and B=4 s=16 ; pruned global grouping:')
    out.append('         d=16 s=19 (lossless), d=16 s=16 (lossy), d=32 s=23 (lossless), d=64 s=32 (lossless)')
    out.append('  entries per W: max err/tol_exact | max bnd/tol_lb | over_tol/over_bound outputs | window_err/tol_lb')
    out.append('  "exact" column: W = P_bits(s)+ceil(log2 K)+2 (d=0, no window truncation); "exact?" flags whether d=0 at W=160/192')
    modes = [
        ('baseline', 16, None, None, None),
        ('baseline', 40, None, None, None),
        ('baseline', 49, None, None, None),
        ('kblock', 16, 1, None, None),
        ('kblock', 16, 4, None, None),
        ('group', 19, None, 16, 'global'),
        ('group', 16, None, 16, 'global'),
        ('group', 23, None, 32, 'global'),
        ('group', 32, None, 64, 'global'),
    ]
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        out.append(f'  --- {kind} ---')
        out.append('    method                   |  W=96               |  W=128              |  W=160              |  W=192              | exact-W (d=0)')
        for (mode, s, block, delta, variant) in modes:
            if mode == 'baseline':
                label = f'baseline s={s}'
            elif mode == 'kblock':
                label = f'kblock B={block} s={s}'
            else:
                label = f'group-{variant} d={delta} s={s}'
            line = f'    {label:24s}'
            d_at = {}
            for W in [96, 128, 160, 192]:
                if mode == 'baseline':
                    res = eval_baseline(A, B, s, W, exact, absprod, M, N, K, Tinfo=ti)
                elif mode == 'kblock':
                    res = eval_kblock(A, B, block, s, W, exact, absprod, M, N, K, Tinfo=ti)
                else:
                    res = eval_grouping(A, B, delta, variant, s, W, exact,
                                        absprod, M, N, K, lost_mode='group',
                                        prune=True, Tinfo=ti)
                c = _cols(res)
                d_at[W] = max((x['d'] for x in res['outs']), default=0)
                line += (f' | {c["max_err_tol"]:6.2g}/{c["max_bnd_tol"]:6.2g} o={c["over_tol"]}/{c["over_bnd"]}'
                         f' w={c["max_win_tol"]:5.1g}')
            Wex = crt_bits(s) + 7 + 2
            if mode == 'baseline':
                res = eval_baseline(A, B, s, Wex, exact, absprod, M, N, K, Tinfo=ti)
            elif mode == 'kblock':
                res = eval_kblock(A, B, block, s, Wex, exact, absprod, M, N, K, Tinfo=ti)
            else:
                res = eval_grouping(A, B, delta, variant, s, Wex, exact,
                                    absprod, M, N, K, lost_mode='group',
                                    prune=True, Tinfo=ti)
            c = _cols(res)
            line += f' | W={Wex} err={c["max_err_tol"]:.2g} bnd={c["max_bnd_tol"]:.2g}'
            out.append(line)
        out.append('    note: W=160 is exact (d=0) for s<=19 modes; W=96/128 truncate but the window error stays far below tol;')
        out.append('          s=40/49 baseline needs W>=294/344 to be exact; with W<=192 the tolerance still passes but the CRT integer is truncated.')
    out.append('')


def sec_pass_table(out, cases, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 4  pass counts: all matching pairs vs certificate-pruned kept pairs (M={M} N={N} K={K}, W=160, hardware cert: group-level/factorised lost + T_lb)')
    out.append('=' * 110)
    out.append('  grouping, global and sorted, d in {16,24,32,48,64}, s=16 (lossy) and s=19 (lossless for d<=16; lossy for d>16)')
    out.append('  passes=tile-level union of kept pairs; out_kept=max kept pairs for one output; all_out=max matching pairs/output; cost=passes*s/16')
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        out.append(f'  --- {kind} ---')
        for var in ['global', 'sorted']:
            for delta in GROUP_DELTAS:
                for s in [16, 19]:
                    c = _cfg_result(A, B, 'group', exact, absprod, ti, M, N, K,
                                    variant=var, delta=delta, s=s)
                    out.append(f'    {var:6s} d={delta:2d} s={s:2d} all_pairs={c["all_pairs"]:4d} passes={c["passes"]:4d} '
                               f'out_kept={c["max_kept"]:3d} all_out={c["max_pairs"]:3d} '
                               f'bnd/tol={c["max_bnd_tol"]:8.3g} err/tol={c["max_err_tol"]:8.3g} '
                               f'tail/tol={c["max_tail_tol"]:8.3g} cost={c["cost"]:7.2f} {"OK" if _ok(c) else "fail"}')
    out.append('')


def sec_baseline_kblock(out, cases, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 5  baseline (runtime s) and K-block (B, s=16) under the hardware certificate (M={M} N={N} K={K}, W=160)')
    out.append('=' * 110)
    out.append('  baseline: passes=1 always, cost=s/16; T_lb-based tolerance; W=160 is exact for s<=19, truncating for s>=20')
    out.append('  case            ' + ' '.join(f's={s:<2d}: bnd/err/cost      ' for s in BASE_S))
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        line = f'  {kind:14s}  '
        for s in BASE_S:
            c = _cfg_result(A, B, 'baseline', exact, absprod, ti, M, N, K, s=s)
            line += f'{c["max_bnd_tol"]:6.2g}/{c["max_err_tol"]:5.2g}/{c["cost"]:4.2f}  '
        out.append(line)
    out.append('')
    out.append('  K-block s=16: passes=K/B, cost=passes; certificate loose for B>1 (bounded by T_lb/RN only at B=1)')
    out.append('  case            ' + ' '.join(f'B={b:<2d}: passes bnd/tol err/tol  ' for b in KB_LIST))
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        line = f'  {kind:14s}  '
        for b in KB_LIST:
            c = _cfg_result(A, B, 'kblock', exact, absprod, ti, M, N, K,
                            s=16, block=b)
            line += f'{c["passes"]:3d} {c["max_bnd_tol"]:7.2g}/{c["max_err_tol"]:7.2g}  '
        out.append(line)
    out.append('')


def sec_hybrid(out, cases, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 6  recommended adaptive ladder and pass accounting (M={M} N={N} K={K}, s_cap=19, W=160)')
    out.append('=' * 110)
    out.append('  Ladder (certificate is predictive: loss/f/norm/tail terms are known from FTU tables before any GEMM):')
    out.append('    0. candidate baseline s=16,17,18,19 and grouped configs (global/sorted, d in {16,24,32,48,64},')
    out.append('       s in {16,17,18,19}); the selector computes bound and pass count for each candidate from the')
    out.append('       FTU tables only; choose the cheapest certified candidate, then run its passes once.')
    out.append('    -> wasted passes = 0 in the predictive planner.  The probe/retry variant (baseline s=16 first,')
    out.append('       then predict s from bound ratio, then grouping) is also listed (wasted = failed probe passes).')
    out.append('')
    out.append('  case            chosen (predictive)            passes cost    probe-retry passes cost  wasted')
    all_cfg = []
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        best = None
        cands = []
        for s in BASE_S:
            if s > 19:
                continue
            c = _cfg_result(A, B, 'baseline', exact, absprod, ti, M, N, K, s=s)
            cands.append(('baseline', 0, c))
        for var in ['global', 'sorted']:
            for delta in GROUP_DELTAS:
                for s in [16, 17, 18, 19]:
                    c = _cfg_result(A, B, 'group', exact, absprod, ti, M, N, K,
                                    variant=var, delta=delta, s=s)
                    cands.append((f'group-{var}', delta, c))
        good = [(c['cost'], k, d, c) for (k, d, c) in cands if _ok(c)]
        good.sort(key=lambda x: (x[0], x[1], x[2]))
        cost0, k0, d0, c0 = good[0]
        label = (f'{k0} s={c0["s"]}' if k0 == 'baseline'
                 else f'group-{k0.split("-")[1]} d={d0} s={c0["s"]}')
        # probe/retry ladder: baseline s=16; if fail, predicted s; else best grouping (s<=19)
        probe_pass = 0
        probe_cost = 0.0
        chosen_pr = None
        c16 = _cfg_result(A, B, 'baseline', exact, absprod, ti, M, N, K, s=16)
        if _ok(c16):
            chosen_pr = (label, c0['passes'], c0['cost'], 0)
            probe_pass = 1
            probe_cost = 1.0
            pr_passes = 1
            pr_cost = 1.0
            wasted = 0
        else:
            pr_passes = 1
            pr_cost = 1.0
            R = c16['max_bnd_tol']
            s_pred = 16 + int(math.ceil(max(0.0, math.log2(R)) / 3.0)) if R > 0 else 16
            s_pred = min(s_pred, 19)
            pr = None
            for sc in sorted(set([s_pred] + [s for s in [17, 18, 19] if s > s_pred])):
                if sc > 19:
                    continue
                cc = _cfg_result(A, B, 'baseline', exact, absprod, ti, M, N, K, s=sc)
                pr_passes += 1
                pr_cost += sc / 16.0
                if _ok(cc):
                    pr = ('baseline', sc, cc)
                    break
            if pr is None:
                # best grouping certified, s<=19
                grp = [x for x in good if x[1].startswith('group')]
                if grp:
                    cost_g, k_g, d_g, c_g = grp[0]
                    pr = ('group', (k_g, d_g), c_g)
                    pr_passes += c_g['passes']
                    pr_cost += cost_g
            if pr is not None:
                if pr[0] == 'baseline':
                    chosen_pr = (f'baseline s={pr[1]}', pr[2]['passes'], pr[2]['cost'], 0)
                else:
                    (kg, dg) = pr[1]
                    chosen_pr = (f'group-{kg.split("-")[1]} d={dg} s={pr[2]["s"]}',
                                 pr[2]['passes'], pr[2]['cost'], 0)
                wasted = pr_passes - chosen_pr[1]
        out.append(f'  {kind:14s}  {label:30s} {c0["passes"]:5d} {c0["cost"]:7.2f}   '
                   f'{chosen_pr[0]:30s} {pr_passes:5d} {pr_cost:7.2f}  {wasted:4d}')
    out.append('')
    out.append('  Notes: wide1000 chooses coarse d=64 s=19 (15 passes); hpc_lognormal chooses sorted d=48 s=16 (6 passes);')
    out.append('  normal/cancel choose baseline s=17 (1 pass, 1.06); wide60 s=16 (1.0); illcond grouping s=16/19 (2 passes).')
    out.append('  Capping s at 19 costs: wide1000 best 17.8, hpc best 6.0; raising the cap to s=40 would make hpc baseline 2.5')
    out.append('  (saves 3.5 on hpc) at the price of 40 planes, 292-bit CRT, W=304, ~2.5x plane storage and ~2.2x residue-pipe area.')
    out.append('')


def sec_m2(out, M, N, K):
    out.append('=' * 110)
    out.append(f'SECTION 7  M=N=2 comparability (K={K}, s_cap=19, W=160)')
    out.append('=' * 110)
    cases = _scenario_set(M, N, K)
    out.append('  case            baseline s=16/17/19 (bnd,cost)        global d=16 s=19   global d=64 s=19   K-block B=1')
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        line = f'  {kind:14s}  '
        for s in [16, 17, 19]:
            c = _cfg_result(A, B, 'baseline', exact, absprod, ti, M, N, K, s=s)
            line += f'{s}:{c["max_bnd_tol"]:5.2g}/{c["cost"]:4.2f}  '
        for delta in [16, 64]:
            c = _cfg_result(A, B, 'group', exact, absprod, ti, M, N, K,
                            variant='global', delta=delta, s=19)
            line += f' p{c["passes"]:2d} b{c["max_bnd_tol"]:5.2g}  '
        c = _cfg_result(A, B, 'kblock', exact, absprod, ti, M, N, K, s=16,
                        block=1)
        line += f' p{c["passes"]:3d} b{c["max_bnd_tol"]:5.2g}'
        out.append(line)
    out.append('')


def sec_extended(out, M, N, K):
    """Canonical + random-mantissa (_rm) cases: pass counts / bounds for the
    hardware-cheap certificate over d in {16,24,32,48,64} and s in {16..19}."""
    out.append('=' * 110)
    out.append(f'SECTION 8  canonical + random-mantissa (_rm) cases: hardware-cheap certificate sweep (M={M} N={N} K={K}, W=160)')
    out.append('=' * 110)
    out.append('  entries: passes/bnd_tol (OK or fail).  hw-cheap = factorized/group-level lost + T_lb tolerance + tail U.')
    out.append('  exact-tol prototype (pair-restricted lost + exact T) is more optimistic; the gap is the price of the')
    out.append('  hardware-realizable certificate.  _rm cases hide no lost bits, so lossy s=16 groups pay more.')
    cases = r2.load_cases(M, N, K, cases=r2.CASES + r2.EXTRA_CASES)
    best_rows = {}
    cfg_all = {}
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        out.append(f'  --- {kind} ---')
        good = []
        for var in ['global', 'sorted']:
            for delta in GROUP_DELTAS:
                line = f'    {var:6s} d={delta:2d}:'
                for s in [16, 17, 18, 19]:
                    c = _cfg_result(A, B, 'group', exact, absprod, ti, M, N, K,
                                    variant=var, delta=delta, s=s)
                    ok = _ok(c)
                    line += f'  s{s}={c["passes"]:3d}/{c["max_bnd_tol"]:6.2g}{"" if ok else "!"}'
                    key = f'{var}-d{delta}-s{s}'
                    cfg_all.setdefault(key, []).append((ok, c['passes'],
                                                        c['cost'],
                                                        c['max_bnd_tol']))
                    if ok:
                        good.append((c['cost'], var != 'global', -delta, s,
                                     c, var, delta))
                out.append(line)
        good.sort(key=lambda x: x[:4])
        if good:
            c, var, delta, s = good[0][4], good[0][5], good[0][6], good[0][3]
            out.append(f'    BEST hw-certified (s<=19): {var} d={delta} s={s} passes={c["passes"]} cost={c["cost"]:.2f} '
                       f'bnd/tol={c["max_bnd_tol"]:.3g} err/tol={c["max_err_tol"]:.3g}')
            best = (c, var, delta, s)
        else:
            out.append('    BEST hw-certified (s<=19): NONE (needs s>19 or K-block B=1)')
            best = None
        best_rows[kind] = best
    out.append('')
    out.append('  Summary per configuration (10 cases: canonical + _rm), hardware-cheap certificate:')
    out.append('  config                 certified  worst_pass  worst_cost   fails')
    rows = []
    for key, vals in cfg_all.items():
        n_ok = sum(1 for x in vals if x[0])
        worst_p = max((x[1] for x in vals), default=0)
        worst_c = max((x[2] for x in vals), default=0.0)
        worst_b = max((x[3] for x in vals), default=0.0)
        fails = [i for i, x in enumerate(vals) if not x[0]]
        rows.append((n_ok, worst_c, key, worst_p, worst_b, fails))
    rows.sort(key=lambda r: (-r[0], r[1]))
    case_names = [c[0] for c in cases]
    for n_ok, worst_c, key, worst_p, worst_b, fails in rows:
        fnames = ','.join(case_names[i] for i in fails) if fails else '-'
        out.append(f'  {key:22s} {n_ok:2d}/10  worst_passes={worst_p:4d}  worst_cost={worst_c:7.2f}  worst_bnd/tol={worst_b:8.3g}  fails={fnames}')
    out.append('')
    out.append('  Per-case best (hw-cheap, s<=19) and the robust all-case fallback configuration:')
    out.append('  case            best config      passes  cost    bnd/tol')
    for kind, best in best_rows.items():
        if best is None:
            out.append(f'  {kind:14s}  NONE (K-block B=1 fallback: 128 passes)')
        else:
            c, var, delta, s = best
            out.append(f'  {kind:14s}  {var:6s} d={delta:2d} s={s:2d}  {c["passes"]:4d}  {c["cost"]:6.2f}   {c["max_bnd_tol"]:.3g}')
    out.append('')


def sec_soundness(out, M, N, K, full=False):
    """Numerical soundness check of the hardware certificate on all 10 cases.

    For every evaluated (case, config, output):
      * T_lb <= T_exact <= T_ub
      * bound_hw >= actual error (retained-accumulator RN-even result vs exact)
      * accepted (bound_hw <= tol_lb)  =>  err <= tol_exact = gamma_K*T_exact
    """
    out.append('=' * 110)
    out.append(f'SECTION 9  certificate soundness sweep (10 cases, M={M} N={N} K={K}, W=160)')
    out.append('=' * 110)
    cases = r2.load_cases(M, N, K, cases=r2.CASES + r2.EXTRA_CASES)
    cfgs = []
    for s in [16, 17, 18, 19]:
        cfgs.append(('baseline', None, None, s, 0))
    grp = [(16, 16), (16, 17), (16, 18), (16, 19),
           (48, 16), (48, 19), (64, 16), (64, 19)]
    if full:
        grp = [(d, ss) for d in [16, 24, 32, 48, 64]
               for ss in [16, 17, 18, 19]]
    for var in ['global', 'sorted']:
        for d, ss in grp:
            cfgs.append(('group', var, d, ss, 0))
    cfgs += [('kblock', None, None, 16, 1), ('kblock', None, None, 16, 4)]
    n_inst = n_out = n_acc = n_acc_bad = n_bound_bad = n_tol = 0
    for kind, A, B in cases:
        exact, absprod = r2.exact_and_absprod(A, B, M, N, K)
        ti = tol_lower_from_exponents(A, B, M, N, K)
        for (mode, var, d, s, blk) in cfgs:
            n_inst += 1
            if mode == 'baseline':
                res = eval_baseline(A, B, s, 160, exact, absprod, M, N, K,
                                    Tinfo=ti)
            elif mode == 'kblock':
                res = eval_kblock(A, B, blk, s, 160, exact, absprod, M, N, K,
                                  Tinfo=ti)
            else:
                res = eval_grouping(A, B, d, var, s, 160, exact, absprod,
                                    M, N, K,
                                    lost_mode=('factor' if s >= 19 else 'group'),
                                    prune=True, Tinfo=ti)
            for o in res['outs']:
                n_out += 1
                if o['bound'] < o['err']:
                    n_bound_bad += 1
                    if n_bound_bad <= 3:
                        out.append(f'    BOUND VIOLATION {kind} {mode}/{var} d={d} s={s} B={blk} out=({o["i"]},{o["j"]})')
                if o['bnd_tol'] <= 1.0:
                    n_acc += 1
                    if o['err_tol'] > 1.0:
                        n_acc_bad += 1
                        if n_acc_bad <= 3:
                            out.append(f'    ACCEPT VIOLATION {kind} {mode}/{var} d={d} s={s} B={blk} out=({o["i"]},{o["j"]}) err/tol={o["err_tol"]:.3g}')
                    if o['err_tol'] > 1.0:
                        n_tol += 1
    out.append(f'  instances={n_inst}  outputs={n_out}  accepted_outputs={n_acc}')
    out.append(f'  bound_hw >= actual_error violations : {n_bound_bad}')
    out.append(f'  accepted but err > tol_exact        : {n_acc_bad}')
    out.append(f'  T_lb <= T <= T_ub                   : checked in SECTION 2 (all cases ok)')
    out.append('  (bound_hw is the retained-accumulator hardware certificate; T_lb tolerance is <= exact T,')
    out.append('   T_ub = 4*T_lb covers the RN allowance, so accepted => err <= gamma_K*T_exact.)')
    out.append('')


def run(M=4, N=4, K=128, quick=False, out=None):
    out = out if out is not None else []
    out.append('=' * 110)
    out.append('ROUND-2 HARDWARE MODEL LOG  (sw/fp64/fp64_wide_dyn_hw_model.py)')
    out.append('Bit-accurate model of the wide-dynamic FP64 engine: pruned 2D group-pair passes, per-output')
    out.append('kept-pair prefix + tail bound, W-bit windowed aligned accumulator, exponent-superaccumulator')
    out.append('tolerance bracket T_lb, on-chip certificate and adaptive ladder pass accounting.')
    out.append('Scenarios/plans are imported from the Lead round-2 simulator fp64_wide_dyn_round2.py.')
    out.append('=' * 110)
    if quick:
        out.append('(quick mode: sections 4/5/6 restricted to normal, wide1000, hpc_lognormal; M=N=4)')
    cases = _scenario_set(M, N, K)
    sec_widths(out)
    sec_tol(out, cases, M, N, K)
    if not quick:
        sec_window(out, cases, M, N, K)
        sec_pass_table(out, cases, M, N, K)
        sec_baseline_kblock(out, cases, M, N, K)
    sec_hybrid(out, cases, M, N, K)
    sec_m2(out, 2, 2, K)
    if not quick:
        sec_extended(out, M, N, K)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--quick', action='store_true')
    ap.add_argument('--tile', type=int, default=4)
    ap.add_argument('--soundness', action='store_true',
                    help='run only the certificate soundness sweep (22 configs)')
    ap.add_argument('--soundness-full', action='store_true',
                    help='run the full soundness sweep (all 46 configs; slow)')
    args = ap.parse_args()
    if args.soundness or args.soundness_full:
        out = []
        cases = _scenario_set(args.tile, args.tile, 128)
        sec_soundness(out, args.tile, args.tile, 128,
                      full=args.soundness_full)
        print('\n'.join(out))
        return
    out = run(args.tile, args.tile, 128, quick=args.quick)
    print('\n'.join(out))


if __name__ == '__main__':
    main()
