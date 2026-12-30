#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OzCore 紧界缩放 + FP64 输入 (s = 14/15/16) 的 Python 原型脚本。

功能
----
1. 忠实复现 OzCore HLS (scaler_compressing_see_mantissa_v2.h) 的紧界缩放:
   - 每个行(A) / 列(B) 取最大指数, 用 8-bit 截断+上取整尾数估计平方和 lz_temp,
     经 lz / frac_M / borrow / M_exponent / M_frac 得到 shift_tmp = (M_exp - lz - borrow - 1) >> 1,
     再减去 amax = max_exp - bias 得 mu;
   - 元素移位 lambda = mu + e - M (M=52, FP64 显式尾数位): lambda>=0 左移精确,
     lambda<0 时右移并对被截断位做“向上取整幅度”(HLS: 有截断位则 +1), 即 ceil-magnitude。
2. CRT 还原: 前 s 个模数 {256,255,253,251,247,241,239,233,229,227,223,217,211,199,197,193}
   s=14/15/16, 对称余数, Garner 混合基重构, 对称区间 [-P/2, P/2), 再按 2^{-(mu+nu)} 反缩放。
3. 精度验证: 与精确有理参考 (整数累积) 比较, 并与 numpy DGEMM (fp64) 的误差对比。
4. 指数跨度实验: 扫描一行/一列中 max 与最小元素的指数差 Delta, 找出:
   - Delta_full: 最小元素仍保留全部 53 bit 尾数的最大跨度 (lambda >= 0);
   - Delta_lost: 最小元素被量化到 <=1 个整数单位 (保留位 <= 0) 的最小跨度;
   - Delta_dgemm: OzCore 误差不再与 DGEMM 同量级 (相对误差 > u = 2^-53) 的最小跨度;
   - 以及“隔离小元素”和“良态随机求和”两种输出条件数下的阈值差异。

用法: python3 scripts/ozcore_fp64_proto.py [--quick]
"""
import argparse
import json
import math
import os
import struct

import numpy as np

# ---------------------------------------------------------------------------
# 模数 / 参数
# ---------------------------------------------------------------------------
MODULI = [256, 255, 253, 251, 247, 241, 239, 233, 229, 227, 223, 217, 211, 199, 197, 193]
S_LIST = [14, 15, 16]
FP64_M = 52          # 显式尾数位
FP64_SIG = 53        # 含隐含位的有效位
FP64_BIAS = 1023
VISIBLE = 8          # OzCore 的 bS (用于估计平方和的可见尾数位)
U = 2.0 ** -53       # FP64 单位舍入 (半个 ulp 相对)


def P_of(s):
    p = 1
    for m in MODULI[:s]:
        p *= m
    return p


def plan(s):
    moduli = MODULI[:s]
    P = P_of(s)
    Pe = P.bit_length() - 1
    # P/2^Pe 的 8 位小数部分 (与 HLS M_frac LUT 同一来源)
    M_frac = (P >> (Pe - VISIBLE)) & 0xFF
    # 与论文/论文表给的值一致 (s<=12 校验用)
    Mi = [P // m for m in moduli]
    inv = [pow(mi, -1, m) for mi, m in zip(Mi, moduli)]
    # CRT 权重 c_i = Mi * inv_i mod P
    w = [(mi * vi) % P for mi, vi in zip(Mi, inv)]
    return dict(s=s, moduli=moduli, P=P, Pe=Pe, M_frac=M_frac, w=w)


# ---------------------------------------------------------------------------
# 位工具
# ---------------------------------------------------------------------------
def bits_of(x):
    """返回 (sign, exp_raw, mant53) 对 |x|; x 为有限非零 fp64。"""
    b = struct.unpack(">Q", struct.pack(">d", abs(float(x))))[0]
    sign = x < 0
    exp_raw = (b >> 52) & 0x7FF
    mant = (b & ((1 << 52) - 1)) | (1 << 52)
    return sign, exp_raw, mant


def fp64_parts(x):
    """x = m * 2^(e - 52), m in [2^52, 2^53), e 为无偏指数; 零返回 (0, 0, 0)。"""
    if x == 0.0:
        return 0, 0, 0
    sign, exp_raw, mant = bits_of(x)
    return (1 if sign else 0), exp_raw - FP64_BIAS, mant


# ---------------------------------------------------------------------------
# OzCore 紧界缩放 (HLS 忠实版)
# ---------------------------------------------------------------------------
def tight_shift_row(vals, pl, visible=VISIBLE):
    """对一行(A) 或一列(B) 的 K 个 fp64 元素计算 (mu, shift_tmp, lz, frac_M,
    borrow, amax, max_exp)。零元素忽略; 全零返回 mu=0。

    忠实复现 HLS arr_max_compress + scaler:
      - max_exp = 所有元素指数域的最大值
      - 对每个元素: Delta = max_exp - exp_i
        Delta >= visible  -> left = (mant != 0)
        else trunc_len = 53 - visible + Delta, left = mant >> trunc_len,
             若被截位非零则 left += 1
      - lz_temp = sum(left^2) (9-bit left 进位时取 2^(2v))
      - lz = msb(lz_temp); if !is_int: lz = lz - 2v + 2
      - frac_M = (lz>=8) ? (bits[lz-8..lz-1] of lz_temp) + 1 : 0
      - borrow = frac_M > M_frac
      - shift_tmp = (M_exp - lz - borrow - 1) >> 1  (算术右移/floor)
      - amax = max_exp - bias; mu = shift_tmp - amax
    """
    parts = [fp64_parts(v) for v in vals]
    nz = [(sgn, e, m) for (sgn, e, m) in parts if m != 0]
    if not nz:
        return dict(mu=0, shift_tmp=0, lz=0, frac_M=0, borrow=0,
                    amax=0, max_exp=0, all_zero=True)
    exps_raw = [e + FP64_BIAS for (_, e, _) in nz]
    max_exp_raw = max(exps_raw)
    # 以最大指数元素的尾数作为代表 (HLS 仅按指数选 max 元素, 同指数任取)
    K = len(vals)
    log2_K = (K - 1).bit_length() if K > 1 else 0
    lz_temp = 0
    for (_, e, m), er in zip(nz, exps_raw):
        delta = max_exp_raw - er
        if delta >= visible:
            left = 1
        else:
            trunc_len = (FP64_SIG - visible + delta)
            trunc_len = max(trunc_len, 0)
            low = m & ((1 << trunc_len) - 1) if trunc_len > 0 else 0
            left = m >> trunc_len
            if low:
                left += 1
        if left >= (1 << visible):
            lz_add = 1 << (2 * visible)
        else:
            lz_add = left * left
        lz_temp += lz_add
    if lz_temp == 0:
        b = 0
    else:
        b = lz_temp.bit_length() - 1
    lz = b - 2 * visible + 2
    if b >= visible:
        frac_M = ((lz_temp >> (b - visible)) & 0xFF) + 1
    else:
        frac_M = 0
    borrow = 1 if frac_M > pl["M_frac"] else 0
    shift_tmp = (pl["Pe"] - lz - borrow - 1) >> 1   # Python >> 对负数是 floor
    amax = max_exp_raw - FP64_BIAS
    mu = shift_tmp - amax
    return dict(mu=mu, shift_tmp=shift_tmp, lz=lz, frac_M=frac_M,
                borrow=borrow, amax=amax, max_exp=max_exp_raw, all_zero=False,
                lz_temp=lz_temp)


def round_ceil_mag(mant, shift_lambda, sign):
    """HLS element_shift 语义: 值 = mant * 2^lambda (mant 53-bit, 含隐含位).
    lambda>=0 左移精确; lambda<0 右移, 若被截位非零则幅度 +1 (ceil magnitude),
    再按符号取负。返回 Python 整数。"""
    lam = shift_lambda
    if lam >= 0:
        q = mant << lam
    else:
        sh = -lam
        if sh >= mant.bit_length():
            q = 0
            # 任何被截断的非零位 -> HLS round=1 => 幅度 1
            if mant != 0:
                q = 1
        else:
            low = mant & ((1 << sh) - 1)
            q = mant >> sh
            if low:
                q += 1
    return -q if sign else q


def scale_matrix(M, P, axis, visible=VISIBLE, rounding="ceil", calc_stats=False):
    """对矩阵 M (2D fp64) 的每行(axis=1)或每列(axis=0) 做紧界缩放.
    axis=1: A 每行 (K 维) 独立缩放 -> mu[i], Aint[i,h] = round(A[i,h]*2^mu[i])
    axis=0: B 每列 (K 维) 独立缩放 -> nu[j], Bint[h,j] = round(B[h,j]*2^nu[j])
    返回 (int 矩阵 object array, shifts 数组, 每元素 lambda 矩阵, 统计)。"""
    pl = plan(s_of_p(P))
    M = np.asarray(M, dtype=np.float64)
    if axis == 1:
        K = M.shape[1]
        shifts = np.zeros(M.shape[0], dtype=np.int64)
        lam_mat = np.zeros(M.shape, dtype=np.int64)
        ints = np.zeros(M.shape, dtype=object)
        for i in range(M.shape[0]):
            r = tight_shift_row(M[i, :], pl, visible)
            if r["all_zero"]:
                shifts[i] = 0
                ints[i, :] = 0
                lam_mat[i, :] = 0
                continue
            mu = r["mu"]
            shifts[i] = mu
            for j in range(K):
                sgn, e, m = fp64_parts(M[i, j])
                if m == 0:
                    ints[i, j] = 0
                    lam_mat[i, j] = 0
                    continue
                lam = mu + e - FP64_M
                lam_mat[i, j] = lam
                if rounding == "ceil":
                    ints[i, j] = round_ceil_mag(m, lam, sgn)
                elif rounding == "trunc":
                    ints[i, j] = (-1 if sgn else 1) * ((m << lam) if lam >= 0 else (m >> (-lam)))
                else:  # rn (round half even)
                    if lam >= 0:
                        q = m << lam
                    else:
                        sh = -lam
                        q = m >> sh
                        rem = m & ((1 << sh) - 1)
                        half = 1 << (sh - 1)
                        if rem > half or (rem == half and (q & 1)):
                            q += 1
                    ints[i, j] = -q if sgn else q
        stats = dict(shifts=shifts.copy(), lam=lam_mat)
        return ints, shifts, stats
    else:
        K = M.shape[0]
        shifts = np.zeros(M.shape[1], dtype=np.int64)
        ints = np.zeros(M.shape, dtype=object)
        lam_mat = np.zeros(M.shape, dtype=np.int64)
        for j in range(M.shape[1]):
            col = M[:, j]
            r = tight_shift_row(col, pl, visible)
            if r["all_zero"]:
                shifts[j] = 0
                ints[:, j] = 0
                lam_mat[:, j] = 0
                continue
            nu = r["mu"]
            shifts[j] = nu
            for i in range(K):
                sgn, e, m = fp64_parts(col[i])
                if m == 0:
                    ints[i, j] = 0
                    lam_mat[i, j] = 0
                    continue
                lam = nu + e - FP64_M
                lam_mat[i, j] = lam
                if rounding == "ceil":
                    ints[i, j] = round_ceil_mag(m, lam, sgn)
                elif rounding == "trunc":
                    ints[i, j] = (-1 if sgn else 1) * ((m << lam) if lam >= 0 else (m >> (-lam)))
                else:
                    if lam >= 0:
                        q = m << lam
                    else:
                        sh = -lam
                        q = m >> sh
                        rem = m & ((1 << sh) - 1)
                        half = 1 << (sh - 1)
                        if rem > half or (rem == half and (q & 1)):
                            q += 1
                    ints[i, j] = -q if sgn else q
        stats = dict(shifts=shifts.copy(), lam=lam_mat)
        return ints, shifts, stats


def s_of_p(P):
    """反查 P 对应的 s (仅用于 scale_matrix 的 M_frac/Pe)。"""
    for s in range(1, len(MODULI) + 1):
        if P_of(s) == P:
            return s
    raise ValueError("P not in prefix list")


# ---------------------------------------------------------------------------
# 精确参考 & DGEMM
# ---------------------------------------------------------------------------
def exact_gemm(A, B):
    """用整数/精确累加算 A@B 的 round-to-nearest fp64 (正确舍入, 单次舍入)。"""
    A = np.asarray(A, dtype=np.float64)
    B = np.asarray(B, dtype=np.float64)
    m, K = A.shape
    n = B.shape[1]
    # 预分解
    Ap = [[fp64_parts(A[i, h]) for h in range(K)] for i in range(m)]
    Bp = [[fp64_parts(B[h, j]) for j in range(n)] for h in range(K)]
    C = np.zeros((m, n), dtype=np.float64)
    for i in range(m):
        for j in range(n):
            terms = []
            for h in range(K):
                sa, ea, ma = Ap[i][h]
                sb, eb, mb = Bp[h][j]
                if ma == 0 or mb == 0:
                    continue
                sgn = (sa ^ sb)
                prod = ma * mb
                if sgn:
                    prod = -prod
                terms.append((prod, ea + eb - 2 * FP64_M))
            if not terms:
                C[i, j] = 0.0
                continue
            emin = min(t[1] for t in terms)
            S = 0
            for p, ex in terms:
                S += p << (ex - emin)
            C[i, j] = math.ldexp(float(S), emin)
    return C


def exact_int_gemm(Aint, Bint):
    """整数矩阵乘积 (Python int, object array)。"""
    m, K = Aint.shape
    n = Bint.shape[1]
    out = np.zeros((m, n), dtype=object)
    for i in range(m):
        for j in range(n):
            acc = 0
            for h in range(K):
                acc += int(Aint[i, h]) * int(Bint[h, j])
            out[i, j] = acc
    return out


def crt_parts(Aint, Bint, pl):
    """按模数做整数 GEMM (对称余数), 返回每个模数的 (m,n) int64 结果数组。"""
    moduli = pl["moduli"]
    outs = []
    for m in moduli:
        ra = np.vectorize(lambda v: int(v) % m)(Aint).astype(np.int64)
        rb = np.vectorize(lambda v: int(v) % m)(Bint).astype(np.int64)
        # 对称
        ra = np.where(ra > m // 2, ra - m, ra)
        rb = np.where(rb > m // 2, rb - m, rb)
        c = ra @ rb
        c = np.where(c > m // 2, c - m, c) if False else c % m
        c = np.where(c > m // 2, c - m, c)
        outs.append(c)
    return outs


def crt_reconstruct(outs, pl):
    """Garner/加权重构, 对称区间 [-P/2, P/2)。"""
    P = pl["P"]
    w = pl["w"]
    moduli = pl["moduli"]
    m, n = outs[0].shape
    out = np.zeros((m, n), dtype=object)
    for r, wi, p in zip(outs, w, moduli):
        ro = np.array([int(v) for v in r.ravel()], dtype=object).reshape(r.shape)
        acc = (out + (ro * wi) % P) % P
        out = acc
    # 对称
    half = P // 2
    flat = [int(v) for v in out.ravel()]
    sym = [(v - P if v > half else v) for v in flat]
    return np.array(sym, dtype=object).reshape(m, n)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_case(A, B, s, rounding="ceil", visible=VISIBLE):
    """返回 dict: 误差、CRT 溢出、mu/nu 等。"""
    pl = plan(s)
    A = np.asarray(A, dtype=np.float64)
    B = np.asarray(B, dtype=np.float64)
    Aint, mu, stA = scale_matrix(A, pl["P"], axis=1, visible=visible, rounding=rounding)
    Bint, nu, stB = scale_matrix(B, pl["P"], axis=0, visible=visible, rounding=rounding)
    Cint_exact = exact_int_gemm(Aint, Bint)
    c_max = max(abs(int(v)) for v in Cint_exact.ravel())
    crt_ok = (2 * c_max < pl["P"])
    outs = crt_parts(Aint, Bint, pl)
    Cint_crt = crt_reconstruct(outs, pl)
    crt_exact = all(int(a) == int(b) for a, b in zip(Cint_exact.ravel(), Cint_crt.ravel()))
    C_ref = exact_gemm(A, B)
    scale = np.ldexp(1.0, -(mu[:, None] + nu[None, :]))  # 2^{-(mu+nu)}
    C_int_dbl = np.vectorize(lambda v: float(int(v)))(Cint_crt)
    C = C_int_dbl * scale
    C_dgemm = A @ B
    return dict(C=C, C_ref=C_ref, C_dgemm=C_dgemm, mu=mu, nu=nu,
                Aint=Aint, Bint=Bint, lamA=stA["lam"], lamB=stB["lam"],
                c_max=c_max, crt_ok=crt_ok, crt_exact=crt_exact,
                P=pl["P"], Cint_exact=Cint_exact, Cint_crt=Cint_crt)


def rel_err(X, Ref):
    """相对 Frobenius 误差; Ref 全 0 时用绝对误差归一。"""
    X = np.asarray(X, dtype=np.float64)
    Ref = np.asarray(Ref, dtype=np.float64)
    num = np.linalg.norm(X - Ref)
    den = np.linalg.norm(Ref)
    return float(num / den) if den > 0 else float(num)


def relmax_err(X, Ref):
    X = np.asarray(X, dtype=np.float64)
    Ref = np.asarray(Ref, dtype=np.float64)
    den = np.max(np.abs(Ref))
    return float(np.max(np.abs(X - Ref)) / den) if den > 0 else float(np.max(np.abs(X - Ref)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    out = {}
    print("=" * 78)
    print("OzCore FP64 原型  (s=14/15/16, 紧界缩放, HLS 忠实版)")
    print("=" * 78)
    # 参数表
    print("\n[1] 模数/参数")
    for s in S_LIST:
        pl = plan(s)
        print(f"  s={s}: P=2^{math.log2(pl['P']):.4f}  Pe={pl['Pe']}  M_frac={pl['M_frac']}  "
              f"模数={pl['moduli']}")
    out["plans"] = {str(s): {k: v for k, v in plan(s).items() if k not in ("w",)}
                    for s in S_LIST}

    # ------------------------------------------------------------------
    # [2] 指数跨度理论阈值: 行内 K 个元素, 1 个 max + 若干小元素
    #     mu 由 HLS 算法算, lambda = mu + e - M.
    #     full: lambda>=0 (最小元素保持 53 bit)
    #     lost: 保留位 <=0 (53+lambda<=0)
    # ------------------------------------------------------------------
    print("\n[2] 理论阈值 (HLS 紧界; K 个元素, 最小元素 2^{-Delta})")
    print("    列: s, K, mu, lambda_max, Delta_full(full 53b), Delta_lost(<=1 unit)")
    th = {}
    for s in S_LIST:
        pl = plan(s)
        for K in (2, 8, 128):
            # 单 max=1.0 + 其余为 2^{-Delta} (取 Delta 大时近似 (K-1) 个极小 -> 平方和约 1)
            def row_mu(delta):
                row = np.ones(K, dtype=np.float64)
                row[1:] = 2.0 ** (-delta) if delta < 900 else 0.0
                return tight_shift_row(row, pl)["mu"]
            # 用 Delta=200 估计单 max 行的 mu 基准
            mu0 = row_mu(200)
            # 求最小 Delta 使 row_mu 稳定 (nz 小元素对 lz 无影响)
            # lambda_max = mu0 + 0 - 52 (max 元素 e=0)
            lam_max = mu0 + 0 - FP64_M
            # Delta_full: 最小元素 (e=-Delta) 的 lambda = mu0 - Delta - 52 >= 0
            d_full = mu0 - FP64_M
            # Delta_lost: 53 + lambda <= 0  => mu0 - Delta - 52 + 53 <= 0 => Delta >= mu0 + 1
            d_lost = mu0 + 1
            th[(s, K)] = dict(mu=mu0, lam_max=lam_max, d_full=d_full, d_lost=d_lost)
            print(f"  s={s} K={K:4d}: mu={mu0:3d}  lam_max={lam_max:3d}  "
                  f"Delta_full={d_full:3d}  Delta_lost={d_lost:3d}")
    out["theory"] = {f"s{s}_K{K}": v for (s, K), v in th.items()}

    # ------------------------------------------------------------------
    # [3] 随机 FP64 矩阵 (指数随机) 的精度: OzCore vs DGEMM
    # ------------------------------------------------------------------
    print("\n[3] 随机 FP64 矩阵 (exponent ~ U[-20,20]) 误差 vs 精确参考")
    rng = np.random.default_rng(12345)
    m = n = 16
    K = 64 if args.quick else 128
    A = rng.uniform(0.5, 1.0, (m, K)) * np.exp2(rng.integers(-20, 21, (m, K)))
    B = rng.uniform(0.5, 1.0, (K, n)) * np.exp2(rng.integers(-20, 21, (K, n)))
    A *= rng.choice([-1.0, 1.0], (m, K))
    B *= rng.choice([-1.0, 1.0], (K, n))
    C_ref = exact_gemm(A, B)
    dgemm_err = rel_err(A @ B, C_ref)
    print(f"  DGEMM vs exact: rel_Fro={dgemm_err:.3e}  rel_max={relmax_err(A @ B, C_ref):.3e}")
    out["random"] = {}
    for s in S_LIST:
        r = run_case(A, B, s)
        e_fro = rel_err(r["C"], C_ref)
        e_max = relmax_err(r["C"], C_ref)
        ratio = e_fro / dgemm_err if dgemm_err > 0 else float("nan")
        out["random"][str(s)] = dict(err_fro=e_fro, err_max=e_max, dgemm_err=dgemm_err,
                                     ratio=ratio, crt_ok=bool(r["crt_ok"]),
                                     crt_exact=bool(r["crt_exact"]),
                                     c_max_bits=int(r["c_max"]).bit_length())
        print(f"  s={s}: err_Fro={e_fro:.3e}  err_max={e_max:.3e}  "
              f"ratio_vs_DGEMM={ratio:.2f}  crt_ok={r['crt_ok']}  crt_exact={r['crt_exact']}  "
              f"c_max_bits={int(r['c_max']).bit_length()}")

    # ------------------------------------------------------------------
    # [4] 指数跨度实验 A: 隔离小元素 (输出只由小元素决定, 条件数 ~ 1)
    #     A=[[1, 2^-D]] (或 K 个 1 + 小元素), B 选中该小元素 -> C = 2^-D
    # ------------------------------------------------------------------
    print("\n[4] 指数跨度实验 A: 隔离小元素 (C=2^-D, 行/列跨度=D)")
    print("    s  K   D_full  D_err>u  D_lost  | err@D=D_full, D_lost")
    expA = {}
    for s in S_LIST:
        pl = plan(s)
        for Kc in (2, 128):
            recs = []
            for D in range(0, 121):
                # A row: [1, ..., 1, 2^-D] 最后一个为小元素; B 选最后一个
                Arow = np.ones((1, Kc), dtype=np.float64)
                Arow[0, -1] = 2.0 ** (-D)
                Bcol = np.zeros((Kc, 1), dtype=np.float64)
                Bcol[-1, 0] = 1.0
                r = run_case(Arow, Bcol, s)
                ref = 2.0 ** (-D)
                err = abs(float(r["C"][0, 0]) - ref) / ref if ref > 0 else 0.0
                lam_small = int(r["lamA"][0, -1])
                recs.append(dict(D=D, err=err, lam_small=lam_small,
                                 c=float(r["C"][0, 0])))
            d_err_u = next((x["D"] for x in recs if x["err"] > U), None)
            d_full = next((x["D"] for x in recs if x["lam_small"] < 0), None)
            d_lost = next((x["D"] for x in recs if 53 + x["lam_small"] <= 0), None)
            # 理论
            mu0 = tight_shift_row(np.ones(Kc), pl)["mu"]
            expA[f"s{s}_K{Kc}"] = dict(d_full_meas=d_full, d_err_u=d_err_u,
                                       d_lost_meas=d_lost, mu_ones=mu0, recs=recs)
            print(f"  s={s} K={Kc:4d}: d_full={d_full}  d_err>u={d_err_u}  d_lost={d_lost}  "
                  f"(mu_ones={mu0})")

    # ------------------------------------------------------------------
    # [5] 指数跨度实验 B: 良态求和 (K-1 个 1 + 1 个小元素, B 全 1)
    #     C = (K-1) + 2^-D, 条件数 ~ 1
    # ------------------------------------------------------------------
    print("\n[5] 指数跨度实验 B: 良态求和 (K-1 个 1 + 1 个 2^-D, B=ones)")
    print("    s  K   D_err>u(DGEMM)  D_err>10u  | err@40, err@50, err@60")
    expB = {}
    for s in S_LIST:
        pl = plan(s)
        for Kc in (8, 128):
            recs = []
            for D in range(0, 121):
                Arow = np.ones((1, Kc), dtype=np.float64)
                Arow[0, -1] = 2.0 ** (-D)
                Bcol = np.ones((Kc, 1), dtype=np.float64)
                r = run_case(Arow, Bcol, s)
                ref = (Kc - 1) + 2.0 ** (-D)
                err = abs(float(r["C"][0, 0]) - ref) / abs(ref)
                recs.append(dict(D=D, err=err))
            d_err_u = next((x["D"] for x in recs if x["err"] > U), None)
            d_err_10u = next((x["D"] for x in recs if x["err"] > 10 * U), None)
            expB[f"s{s}_K{Kc}"] = dict(d_err_u=d_err_u, d_err_10u=d_err_10u, recs=recs)
            def e_at(D):
                for x in recs:
                    if x["D"] == D:
                        return x["err"]
                return None
            print(f"  s={s} K={Kc:4d}: D_err>u={d_err_u}  D_err>10u={d_err_10u}  "
                  f"err(40)={e_at(40):.2e}  err(50)={e_at(50):.2e}  err(60)={e_at(60):.2e}")

    # ------------------------------------------------------------------
    # [6] 消去情形 (条件数 ~ 2^D): A=[1, 2^-D], B=[1, -2^D] -> C=0
    # ------------------------------------------------------------------
    print("\n[6] 指数跨度实验 C: 消去 (A=[1, 1.3*2^-D], B=[1,-2^D], 真值 -0.3)")
    expC = {}
    for s in S_LIST:
        recs = []
        for D in range(0, 91):
            A = np.array([[1.0, 1.3 * (2.0 ** (-D))]], dtype=np.float64)
            B = np.array([[1.0], [-(2.0 ** D)]], dtype=np.float64)
            r = run_case(A, B, s)
            c = float(r["C"][0, 0])
            ref = float(exact_gemm(A, B)[0, 0])   # 用真实输入乘积作参考
            err = abs(c - ref) / abs(ref)
            lam_small = int(r["lamA"][0, 1])
            recs.append(dict(D=D, c=c, err=err, lam_small=lam_small))
        d_err_u = next((x["D"] for x in recs if x["err"] > U), None)
        d_err_10u = next((x["D"] for x in recs if x["err"] > 10 * U), None)
        d_full = next((x["D"] for x in recs if x["lam_small"] < 0), None)
        expC[str(s)] = dict(d_full=d_full, d_err_u=d_err_u, d_err_10u=d_err_10u, recs=recs)
        def e_at(D):
            for x in recs:
                if x["D"] == D:
                    return x["err"]
            return None
        print(f"  s={s}: d_full={d_full}  d_err>u={d_err_u}  d_err>10u={d_err_10u}  "
              f"err(3)={e_at(3):.2e}  err(10)={e_at(10):.2e}  err(30)={e_at(30):.2e}  err(50)={e_at(50):.2e}")

    if args.json:
        os.makedirs(os.path.dirname(args.json) or ".", exist_ok=True)
        with open(args.json, "w") as f:
            json.dump({"out": out, "expA": expA, "expB": expB, "expC": expC}, f,
                      ensure_ascii=False, default=str, indent=1)
        print(f"\n(结果已写入 {args.json})")


if __name__ == "__main__":
    main()
