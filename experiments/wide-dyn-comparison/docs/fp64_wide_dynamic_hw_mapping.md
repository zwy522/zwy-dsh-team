# FP64 wide-dynamic-range engine: hardware mapping (round 2)

Date: 2026-12-30. Status: **design + bit-accurate Python model**, no RTL changes yet.
Companion model/log: `sw/fp64/fp64_wide_dyn_hw_model.py`,
`docs/fp64_results/round2_hw_model.log` (all numbers below are from that log unless
stated otherwise). Scenarios/plans are imported from the Lead's
`sw/fp64/fp64_wide_dyn_round2.py`; the exact-simulation results are in
`docs/fp64_wide_dynamic_round2_report.md` and the adaptive study is the adaptive
teammate's.

Scope: map the *selected* next-round method onto the existing FP64 RTL
(`rtl/ozcore/fp64/rtl/*`, `rtl/ozcore/full_top/rtl/ozcore_fp64_*`,
`ozcore_full_core_rt.sv`, `ozcore_full_top_axi_rt.sv`). The selected method is a
**hybrid of (a) runtime-s single-scale Ozaki-II (s=14..19), (b) certificate-guided
pruned 2D exponent-interval grouping (global bins, sorted clusters optional), and
(c) K-block B=1 as the exact fallback**, all on the *same* array, plane storage,
aligned accumulator and certificate engine. Nothing in this document needs native
FP64 arithmetic or a host/FP64 fallback.

---

## 0. Executive summary

1. **One unified pass engine.** A "pass" is always one `M x N x K` INT8 GEMM using
   `s` residue planes, for a key `p`:
   * baseline: `p=0`, one group covering the whole row/column (s = 14..19);
   * K-block B: `p = k//B` (contiguous K slices), group scale per (row, block) /
     (col, block);
   * 2D grouping: `p=(g,h)` with `g` an exponent bin (global) or cluster rank
     (sorted), masks `tagA[i][k]==g` / `tagB[k][j]==h`.
   Passes use the existing prealigner residue planes + INT8 array; the outputs of
   a pass are `C_p` at scale `2^{-s_p}`, `s_p = mu[i][g] + nu[j][h]`, accumulated
   in a **W-bit windowed aligned accumulator**. All passes use the same CRT and
   int2fp (`s` runtime 14..19, W_crt = 160 bit, W_acc = 160 bit).
2. **Tolerance without an abs GEMM.** The tolerance denominator is
   `T_ij = sum_k |a_ik b_kj|`. A single-scale floor-scaled abs GEMM is **not** usable:
   it collapses under anti-correlated exponents (`T_hat/T = 0` for wide1000 and
   illcond, 0.11 for hpc_lognormal). Instead, a 64-bit **exponent
   superaccumulator** computes `T_lb = sum_k 2^(e_a+e_b)` with
   `T_lb <= T < 4*T_lb` (2 bits, for any exponent spread, zero GEMM passes).
   Hardware uses `tol_lb = gamma_K*T_lb` (lower bound) and `T_ub = 4*T_lb` (upper
   bound for the RN allowance). Exact `T` from `GEMM(|A|,|B|)` is an optional
   refinement (same kept pairs, `+s` abs planes per pass, ~2x array work); it is
   not required for soundness.
3. **Hardware-realizable certificate** (conservative, sound):
   `bound_hw = lost_kept + tail_U + 2u*T_ub + window_err (+ 2^-1074 subnormal)`,
   compared with `tol_lb`. `lost_kept` uses **group-level / factorised** lost-bit
   terms (no per-output pair-restricted sums): factorised
   `L_A[i]|B_j|_1 + L_B[j]|A_i|_1 + L_A[i]L_B[j]` for lossless/coarse bins, or the
   per-kept-pair group-level terms accumulated during passes. `tail_U` is the
   pruning tail `sum n_pair*2^(eA_hi+eB_hi+2)`. This is looser than the exact
   simulation certificate; §4 quantifies the gap.
4. **Recommended cap: s <= 19.** 19 residue planes, 160-bit CRT/int2fp/accumulator,
   W_acc = 160 is *exact* for every s <= 19 mode with K=128. The s<=19 hybrid
   certifies all six canonical scenarios (M=N=4): baseline s=17 for normal/cancel
   (1 pass, cost 1.06), baseline s=16 for wide60 (1.0), grouping for wide1000
   (global d=64 s=19, 15 passes, cost 17.8), hpc_lognormal (sorted d=48 s=16, 6
   passes, cost 6.0), illcond (global d=16 s=16, 2 passes, cost 2.0). It also
   certifies all four random-mantissa (`_rm`) cases: coarse Delta=64/48 is not
   safe on `_rm` (it loses the last bits of random mantissas); there only
   **Delta=16** certifies, with s=17 for wide1000_rm (29 passes, cost 30.8) and
   s=18 for hpc_rm (sorted, 27 passes, cost 30.4). **The robust
   all-10-case default is sorted d=16 s=18**: 10/10 certified, worst 30 passes,
   worst cost 33.75 (global d=16 s=18: 10/10, worst 43 passes, cost 48.38). s<=40 is only worth it if hpc baseline s=40
   (1 pass, cost 2.5) is chosen: it needs 40 planes, a 292-bit CRT and
   W_acc = 304.
5. **The certificate is predictive.** Loss terms, `T_lb`, `U_pair` and the kept
   prefix depend only on FTU tables (scales, `F`, norms, exponents) — not on the
   GEMM results. The controller therefore *plans* candidate configs (scalar
   work), picks the cheapest certified one, and runs its passes once:
   **wasted passes = 0** in the predictive planner. A probe/retry variant (run
   baseline s=16 first, then retry) is also quantified; it costs 1-2 extra passes
   per input.
6. **RTL deltas**: FTU group mode (tags + per-group scaler + group tables +
   parallel plane writes), 16 -> 19 plane banks, 136 -> 160-bit CRT/int2fp,
   read-path masking, wide accumulator SRAM + merge/CRT stage, selector,
   certificate engine (exponent superaccumulator, loss/L1 accumulators,
   comparator), controller FSM, AXI mode/registers, special-value policy in
   full_core/full_top, and removal of the per-pass 512-cycle sequential plane
   write bottleneck.

---

## 1. Selected architecture

### 1.1 Modes on one datapath

| mode | pass key | scale table | masks | when selected |
|---|---|---|---|---|
| baseline | `p=0` | `mu[i], nu[j]` (one per row/col) | none | narrow/medium/hpc: normal s=17, wide60 s=16, cancel s=17, (hpc s=40 if cap raised) |
| K-block B | `p=k//B` | `mu[i][p], nu[j][p]` | contiguous k-block | exact fallback B=1 (128 passes), B=2 if certified |
| grouping global | `(g,h)`, `g=(emax-e)//Delta` | `mu[i][g], nu[j][h]` | tag compare | wide1000 / illcond / cancellation, default for spread data |
| grouping sorted | `(rankA,rankB)` | same, ranks 0.. in descending exponent order | tag compare | optional; slightly fewer passes on hpc-like data, needs per-row sort |

All modes share: FTU (group) scaler, plane banks, masked array read, pass
scheduler, CRT/int2fp, W-bit accumulator, selector and certificate engine.
Baseline is the special case `G=1`; K-block is the special case "tags = k//B"
with contiguous masks. The controller walks a ladder of `(mode, s, Delta/B,
variant)` candidates and picks the cheapest certified one (§5).

### 1.2 Top-level datapath

```
raw A64 (M x K) ──┐   ┌──────────────────────────────┐   ┌────────────────────┐
raw B64 (N x K) ──┼──▶│ FTU-G                        │──▶│ A plane banks (s x M x K bytes) │
                  │   │  tag build (global/sorted)   │   │ B plane banks (s x N x K bytes) │
                  │   │  per-group tight scaler      │   └─────────┬──────────┘
                  │   │  q -> residues (s moduli)    │             │ read path: per-pass masks
                  │   │  F_A/F_B, L1, L_A/L_B, e_hi  │             ▼
                  │   └───────────────┬──────────────┘   ┌────────────────────┐
                  │                   │ tables           │ INT8 array (K-sliced) │
                  │                   ▼                  │ per plane r=0..s-1   │
                  │   ┌──────────────────────────────┐   └─────────┬──────────┘
                  └──▶│ T_lb exponent superaccumulator│             │ plane-dot RAM
                      │ (per output, no GEMM)         │             ▼
                      └──────────────┬───────────────┘   ┌────────────────────┐
                                     │ tol_lb, T_ub      │ merge stage         │
                                     ▼                   │ residues -> CRT     │
                      ┌──────────────────────────────┐   │ -> C_p              │
                      │ selector: per-output pair     │   │ align to E, add     │
                      │ list, sort by eA_hi+eB_hi,    │──▶│ C_p, sticky, window │
                      │ prefix, tail U, theta, kept   │   │ bound accum         │
                      └──────────────┬───────────────┘   └─────────┬──────────┘
                                     │ pass list + masks           ▼
                      ┌──────────────▼───────────────┐   ┌────────────────────┐
                      │ recompute controller FSM     │──▶│ W-bit accumulator   │
                      │ (ladder, pass accounting)    │   │ SRAM per output     │
                      └──────────────────────────────┘   └─────────┬──────────┘
                                                                   ▼
                                                        RN-even int2fp -> FP64 + flags
```

Key architectural choice: **planes are generated once per (mode, tags, s), not
per pass.** A pass only *masks* the stored planes at read time. This removes the
per-pass preprocess cost, which in the current RTL would dominate (512 cycles per
row per pass for sequential 16-plane writes).

---

## 2. FTU-G: group scaling, tags, tables, planes

### 2.1 Group definitions and tag width

* Element exponent: unbiased `e = er - 1023` from `parts_for_scale` (subnormals
  normalised, zeros excluded). `e` in [-1074, 1023] (12-bit signed).
* Tile anchor `emax = max e` over all nonzero A and B elements (one scalar per
  tile, computed during ingest).
* Global bins: `g = (emax - e) // Delta`, `Delta` in {4,5,8,16,24,32,48,64}.
  * For the full FP64 exponent span (2097 levels) and `Delta >= 8`: `G <= 263`;
    use **8-bit tags, Gmax = 256**.
  * For a 1000-bit tile span: `Delta=16 -> G <= 64` (6-bit tag), `Delta=64 ->
    G <= 16` (4-bit tag), `Delta=8 -> G <= 128` (7-bit tag). 8-bit tags cover
    all cases with margin.
  * With `Delta=4/5` and a full-range span, G can reach 512: either restrict
    `Gmax=256` to a <=1024-bit span or provide a 9-bit tag option (one extra
    tag bit, not the default).
* Sorted clusters: per row/column, sort nonzero elements by descending `e`
  (tie by k), greedy clusters with `e_hi - e <= Delta-1`, ids 0,1,...; tag =
  cluster rank <= 127 (**7 bits**). Optional; global bins are the default because
  they need no per-row sort and keep a shared pair key across rows/columns.
* Per-element tags: A `M x K` bytes, B `N x K` bytes. At M=K=128: 16 KB/side;
  at the study tile 4x4/K=128: 512 B/side. Exponents `eA/eB` are needed only
  during ingest for `T_lb`; they are not stored per element afterwards (group
  `e_hi` is stored instead).

### 2.2 Group scale tables (formats and sizes)

Per A row `i` / group `g` (B columns symmetric):

| field | bits | meaning |
|---|---:|---|
| `mu[i][g]` | 13 signed | tight-scaler output `shift_tmp - (max_exp-1023)`; magnitude up to ~1100 |
| `e_hi[i][g]` | 12 signed | max unbiased exponent of the group (for `U_pair = n*2^(e_hiA+e_hiB+2)`) |
| `n[i][g]` | 8 | number of elements in the group (<=128) |
| `F[i][g]` | 8 | `sum |a*2^mu - q|` in [0, n] (ceil-magnitude residual sum) |
| `norm[i][g]` | 64 | group L1 norm, normalised `{exp[12:0], mant[50:0]}` round-up |
| valid | 1 | group nonempty |

Packed directory entry: ~106 bits -> 14 bytes. Two organisations:

* **Direct-mapped by binary group id** (global bins): scale table `M x 256 x 13b`
  = 832 B/row; at M=4: 3.3 KB; at M=128: 106 KB per side. Tags index the table
  directly; a pair `(g,h)` needs 2 table reads per output.
* **Compact rank directory** (sorted, or global after re-ranking): `M x K`
  entries of `{gid[7:0]}` + tables; 128 entries/row. At M=128: ~26.6 KB per
  side. Recommended when `Gmax > K` or for sorted mode.

Group tables are written by the FTU during ingest and read by the selector (for
`F`, `norm`, `mu`, `e_hi`) and by the merge stage (for `lost_group`, `s_p`).
Sizes at the study tile (M=N=4) are negligible (<10 KB); at M=N=128 the full set
(scale + directory + tags) is ~0.2 MB per side, small next to the plane banks.

### 2.3 FTU-G microarchitecture (single pass per row)

The current prealigner takes one row of K=128 lanes and computes a single
`max_exp` / `L`; group scaling needs one `max_exp`, `L`, `mu` **per (row, group)**.
FTU-G still processes a row once, in four phases:

| phase | cycles (K=128) | function |
|---|---:|---|
| T tag | 128 (+sort) | unpack `e,m`; classify zero/special; `g=(emax-e)//Delta` (12-bit subtract + constant multiply-shift: /16,/32,/64 are shifts, /24,/48 use a 12x12 mult); for sorted: 128-entry bitonic sort (21 stages x 64 comparators, ~21 cycles) + greedy cluster scan (~128 cycles). Store tags. |
| P1 stats | 128-256 | serial 1 lane/cycle: read group slot `{max_exp[10:0], L[23:0], n[7:0], e_hi[11:0]}`, update `max_exp=max`, `L += left^2` (same 8-bit visible-byte ceiling as the current scaler), `n++`, write back. Same-group consecutive lanes stall one cycle (forwarding), so <=2K cycles. |
| P2 mu | <=128 | for each nonempty group: `lz`, `frac_M`, `borrow`, `shift_tmp = (Pe - lz - borrow - 1)>>1`, `mu = shift_tmp - (max_exp-1023)` using the existing S4 logic; 8 parallel small ALUs -> ~4 cycles per 8 groups. Write `mu`, `F`, `norm`, `e_hi`. |
| P3 q + F | 8-16 | per lane `lam = mu[tag] + e - 52`, `q = round_ceil_mag(m, lam, sign)` (existing S5 logic), accumulate `F[g] += residual`, `L1_row += |a|`, `L1_group[g] += |a|`. Use 16 lanes/cycle (8 cycles) with 16 lookup ports into the 256-entry `mu` table; store `q` (61b) and `q_shift` (8b) per lane. |
| P4 residues | 2 + 32 | existing 2-stage residue pipe over all K lanes once; write all s planes in parallel: 32 words/plane x s planes (K/4 words per plane), at 32 b/plane/cycle (s*32b = 608b write port; per-plane BRAMs already exist in `ozcore_full_top_axi_rt`). |

Per-row cost ~ **500-600 cycles** (comparable to the current 512-cycle plane
write + 5-stage prealigner), but it is paid **once per tile**, not per pass.
`q` encoding is unchanged: `q = q_base * 2^q_shift`, `q_base` signed 61-bit,
`q_shift` 8-bit multiple of 8. This still covers s=19 (headroom 17): `q < 2^73`,
`lambda = 8*qs + rem`, `rem <= 7` so `q_base = m << rem < 2^60`; `q_shift <= 16`.
For s=40 (headroom 89) `q_shift <= 80`; the 8-bit field supports up to s=54.

Residual `F` is accumulated **before** the residue stage; `q` and tags are
written by P4. Sorted mode adds the sort cost (~150 cycles/row) and uses
contiguous rank tags; the same group tables are filled.

### 2.4 Plane layout, masks, compaction

* A planes: `s` planes x `M x K` bytes, layout `(plane, row, k/4)` 32-bit words
  (4 lanes/word). B planes: `s` x `N x K` bytes (column-major `(plane, col, k)`).
* At s=19 and M=K=128: 304 KB per side (608 KB A+B), vs 512 KB at s=16. At the
  study tile 4x4/K=128: 9.5 KB per side.
* **Masking is applied in the read path**; planes are never regenerated per
  pass. Per pass `(g,h)` the scheduler precomputes:
  * `maskA[i][k] = (tagA[i][k]==g)`: M x K bits (2 KB at 128x128; 64 B at 4x4);
  * `maskB[j][k] = (tagB[k][j]==h)`: N x K bits;
  using M+N*K 8-bit comparators (K lanes/cycle -> M+N cycles per pass).
  A read of 4 lanes/word ANDs with the 4-bit mask word; B weight-load ANDs the
  same way. For K-block the mask is a contiguous k-range (no comparators).
  For baseline the mask is all-ones (bypass).
* No K-compaction: the array is K=128-sliced and a pass always costs one full
  `M x N x K` GEMM. Masking zero lanes is how the group pair is selected. This
  is why *pass count* is the cost metric; it is also why the selector's pruning
  (few passes) matters more than per-pass lane utilisation.
* Double buffering: (i) two plane sets (ping-pong) so the next refinement
  candidate's FTU can run while the current candidate's passes execute (only
  needed across refinement restarts; within a mode the planes are static);
  (ii) two plane-dot buffers so pass p+1's GEMMs overlap pass p's
  merge/CRT. Plane-dot RAM: s planes x M x N x 32b (19x4x4x4 = 1.2 KB at the
  study tile; 19x128x128x4 = 1.25 MB at full tile; double-buffered 2.5 MB).
  Existing dot RAM is 16x128x128x32b = 1 MB.

---

## 3. Pair selection, pass schedule, and the certificate engine

### 3.1 Per-output pair list and pruning threshold

For each output `(i,j)` the selector builds the list of **matching pairs**
`(g,h)` with `n_pair = |{k: tagA[i][k]=g and tagB[k][j]=h}| > 0` by scanning k
(one pair per k, so <=K=128 entries). Per entry:

* `e_sum = e_hiA[i][g] + e_hiB[j][h]` (12-bit signed; sorting key);
* `n_pair` (8b), `sp = mu[i][g] + nu[j][h]` (14b signed; accumulator scale);
* `U_pair = n_pair * 2^(e_sum+2)` (normalised 64b; round-up);
* `lost_group = 2^-mu F_A[i][g] normB[j][h] + 2^-nu F_B[j][h] normA[i][g]
  + 2^-(mu+nu) F_A F_B` (normalised 64b; round-up). For s=19 with Delta<=16 the
  groups are lossless so `lost_group = 0`; for lossy s=16..18 this is the
  hardware lost term. (The exact simulation's per-pair restricted term is
  tighter; see §4.)

The selector sorts the <=128 entries by descending `e_sum` (small per-output
sorter; 128-entry bitonic network = 28 stages x 64 comparators, ~28 cycles per
output with one network, or 16 outputs in parallel). It then scans prefixes:
`tail(m) = sum_{p>=m} U_pair`, `kept_lost(m) = sum_{p<m} lost_group`,
`bound(m) = kept_lost(m) + tail(m) + base`, with
`base = 2u*T_ub + window_err(kept) (+ subnormal)`. It stops at the smallest
prefix with `bound(m) <= tol_lb`; then `theta_ij = e_sum` of the last kept pair,
`tail_ij = tail(m)`, `n_kept_ij = m`. If no prefix qualifies, all pairs are kept
and the output is marked `refine`. Ties in `e_sum` are kept/dropped together
(threshold semantics), so a pass mask is simply
`keep(i,j,p) = matching AND e_sum_ij(p) >= theta_ij`.

The tile pass set is the **union over outputs** of kept pairs. Each pass carries
an `M*N`-bit active-output mask (`keep` bits). Pass count at the study tile
ranges from 1-9 (normal/wide60/cancel/illcond) to 6-42 (hpc) and 15-30
(wide1000) for the recommended configs; the unpruned matching-pair counts are
much larger (wide1000: 256-1541; hpc: 11-112). Per-output active pairs are
always <=K=128.

### 3.2 Tolerance: exponent superaccumulator (no abs GEMM)

`T_ij = sum_k |a_ik b_kj|`. For normalised values
`2^e_a <= |a| < 2^(e_a+1)`, `2^e_b <= |b| < 2^(e_b+1)`, so
`2^(e_a+e_b) <= |a b| < 4*2^(e_a+e_b)`. Hence

    T_lb = sum_k 2^(e_a+e_b)  <=  T  <  4*T_lb = T_ub

for every element, independent of exponent spread. A **64-bit exponent-aligned
superaccumulator per output** sums the 128 terms: each term is a one-hot at bit
`e_a+e_b`; align at the maximum term exponent, keep 64 bits (terms >63 bits
below the top are dropped; that only lowers T_lb, still a valid lower bound) and
round down. `T_ub = 4*T_lb` (2-bit shift). Cost: `M*N*K` term updates (2048 at
4x4, 2M at 128x128), done once during ingest; it can run on K/8=16 terms per
cycle -> 128 cycles per output row, or share the ingest engine. Measured:
`T_lb/T` in [0.55, 1.0] and `T_ub/T` in [1, 4]; bracket holds on all six
canonical cases (log §2).

Why not `GEMM(|A|,|B|)`? A single-scale floor abs GEMM gives `T_hat <= T` but
`T_hat/T = 0` (wide1000, illcond) and 0.11 (hpc_lognormal) because the row-max
`|a|` pairs with a tiny `|b|`; it is unusable as the tolerance. Exact `T` is
obtainable either by (a) abs-value residue planes per kept pass (`+s` planes,
~2x array work, exact for lossless groups / floor-quantised otherwise), or (b)
an unpruned grouped abs pass-set (all matching pairs x s planes: 1541 passes on
wide1000 - not viable). We recommend the exponent bracket for the default
certificate; option (a) is a documented add-on if a tighter tolerance is ever
needed. The task's "Σ|a_ik b_kj| = GEMM of |A|,|B|" is therefore implemented as
an optional exact estimator, replaced in the baseline design by the certified
exponent bracket.

### 3.3 Hardware certificate

Per output:

    bound_hw = lost_kept + tail_U + 2u*T_ub + window_err + subnormal_allow
    tol_lb   = gamma_K * T_lb
    accept   iff bound_hw <= tol_lb and CRT capacity ok

with `gamma_K = K 2^-53 / (1 - K 2^-53)`; for K=128,
`gamma_K^+ = 2^-46 + 2^-92` (round-up, valid since 1/(1-x) <= 1+x for x<=1/2;
the next term is 2^-138). Written as shifts:
`tol_lb = (T_lb >> 46) + (T_lb >> 92) (+1 ulp round-up)`.
`2u*T_ub = 2^-50 * T_lb` -> the base term is **0.0625 * tol_lb** (vs 0.0156 with
exact T), leaving 15/16 of the tolerance for lost bits and the pruning tail.
`subnormal_allow = 2^-1074` if `T_lb < 2^-1022` (T_lb=0 -> exact zero output,
accepted trivially).

`lost_kept` forms (all sound upper bounds on the kept pairs' lost-bit error):
* s=19, Delta<=16 (lossless groups): **0**; the bound is tail + 0.0625*tol.
* factorised (lossless/coarse): `L_A[i]|B_j|_1 + L_B[j]|A_i|_1 + L_A[i]L_B[j]`
  where `L_A[i] = sum_g 2^-mu F_A[i][g]`, `L_B[j] = sum_h 2^-nu F_B[j][h]`,
  independent of the kept set (an upper bound for any subset of pairs).
* per-kept-pair group-level terms (`lost_group` above), accumulated per output
  during the passes: for each pass `(g,h)` and each active output, add
  `2^-mu F_A[i][g] normB[j][h] + ...`; this is the **per-output cumulative bound
  accumulation across passes**. It is tighter than the factorised form for
  lossy groups and is what the model's `group` mode uses.
* The exact simulation's pair-restricted lost term (norms and F restricted to the
  matching k's) is **not** used by hardware: computing it would require
  per-output masked scalar sums over matching k (extra GEMM-like passes).

The window error is computed from the kept set at the end: with `E=min s_p`,
`required = P_bits(s) + ceil(log2 n_eff) + 2`, `d=max(0,required-W)`,
`window_err = n_eff * 2^(d-E)` (each of the `n_eff` contributions loses <1 unit
of `2^(d-E)` in the alignment/truncation). It is included in the selector's
`bound(m)` and the merge-time cumulative bound.

### 3.4 CRT capacity

The existing `2|c_max| < P_s` check stays per pass. Tight scaling makes
`sum_k q^2 <= 2^(Pe-14)` per group row/column, so
`|C_p| <= sqrt(sum qA^2 sum qB^2) <= 2^(Pe-14) < P_s/2`; the bound is a
Cauchy-Schwarz worst case, the runtime check catches any deviation. Any
violation sets `refine` (never silently accepted).

### 3.5 Special values, overflow, underflow, zeros

* Ingest classifies per element: zero, subnormal, normal, Inf, NaN; per output
  the special mask follows the existing tile-core policy (any NaN or Inf*0 ->
  canonical qNaN; otherwise mixed-sign Inf -> qNaN; single-sign Inf -> +/-Inf).
  The full_core/full_top FP64 path currently lacks this policy (RTL log); it must
  be added (the tile core already has it).
* Special outputs bypass the passes/sum: they still get certificates
  (bound=0) and are finalised by the special mux. Finite outputs of a matrix
  containing specials are still computed.
* Overflow: int2fp `ov` flag -> +/-Inf with flag; not a certificate failure, no
  refinement.
* Underflow/subnormal: int2fp subnormal path + 2^-1074 allowance in the bound.
* All-zero row/column/group: no pairs, T_lb=0, output +0 (exact zero); the
  pairing/scheduler skips empty groups.
* NaN/Inf inputs are excluded from exponent statistics (`e_hi`, `T_lb`) exactly
  as the current scaler excludes them from `max_exp`/L.

---

## 4. Wide aligned accumulator: width proof and window simulation

### 4.1 Alignment and width rule

Pass `p` produces integer `C_p` at scale `2^-s_p` (`s_p = mu[i][g]+nu[j][h]`),
value `V_p = C_p 2^-s_p`. Align all pairs at `E = min s_p` over kept pairs (the
largest-exponent pair): `A_p = trunc(C_p * 2^(E-s_p))` (right shift by
`s_p-E`, no left shifts), accumulator `A = sum A_p` in signed W bits, result
`A * 2^-(E+d)` with `d` the extra window cut below.

* `C_p` bit width: `|C_p| < P_s/2`, i.e. `P_bits(s)` bits
  (`P_bits = bit_length(P_s)`: 126 at s=16, 148 at s=19, 292 at s=40, 342 at s=49).
* A sum of at most `n_eff <= K = 128` aligned contributions, each at most
  `P_bits` wide at its own scale, can grow by `ceil(log2 K) = 7` bits and needs
  one sign bit.
* So the **exact** width rule is
  `W_acc >= P_bits(s) + ceil(log2 K) + 3` (we use `+2` in the model's `required`
  and one spare bit): s=16 -> 135 (136), s=17 -> 143 (144), s=18 -> 151 (152),
  s=19 -> 157 (**160**), s=20 -> 165 (168), s=24 -> 189 (192), s=40 -> 295
  (**296/304**), s=49 -> 345 (352).
* Alignment truncation of lower pairs: each contribution loses `< 2^-E`; total
  `< n_eff * 2^-E`. This is the Lead's `#passes * 2^-E` term. It is tiny relative
  to `tol`: `2^-E ~ 2^(e_hiA+e_hiB-104-hA-hB)`; with `T >= 2^(eA+eB-2Delta-2)`
  (matched elements are at most Delta below the group max) and `tol_lb >=
  gamma_K T/4 ~ 2^-48 T`, the ratio `n_eff*2^-E/tol` is bounded by
  `~2^(2Delta - 48 - h + log2(K))`, i.e. `2^-33` for Delta=16, h=17, and still
  small for Delta=64 in the measured cases (see window simulation).
* Window truncation if `W < required`: `d = required - W` low bits of the
  aligned integer are dropped (truncation toward zero), error
  `n_eff * 2^(d-E)`; the selector includes it in the bound. Note this error is
  relative to the *top* of the aligned sum: `2^(d-E) ~ 2^-W * (top value)`, so a
  96-bit window still meets tolerance (`err/tol ~ 2^(47-W)`), it just no longer
  reproduces the exact CRT integer.
* Re-anchoring: because `E = min s_p` is not known until all pairs are selected
  (and implemented with a running minimum), the merge stage keeps per output
  `{E[13:0], acc[W-1:0], sticky, n_eff}`. On a new pair with `s_p < E`, it
  right-shifts `acc` by `E-s_p` (sticky OR) and sets `E=s_p`; otherwise it
  right-shifts `C_p` by `s_p-E`. Both are right shifts only; no overflow path.
  The selector predicts the final `E` from the pair list so the certificate's
  window term is known before execution; the merge-time running value must agree
  (it is re-checked).
* Exponent tag `E` is 14-bit signed (range: `mu` 13b + `nu` 13b -> 14b; e.g.
  +/-1100 per side, sum ~+/-2200); shift amounts `s_p-E` up to ~4000 -> use a
  12-bit unsigned shift with saturation to `W` (all bits -> sticky).

### 4.2 Window simulation results (bit-accurate, 6 canonical cases, M=N=4)

Model: contributions per output, alignment/truncation exactly as above,
RN-even conversion of the retained accumulator; error measured against the
exact rational sum; `bnd/tol` is the hardware certificate. Full table in log §3.
A 220-instance / 3520-output soundness sweep over the 10 canonical+`_rm` cases
found **0 bound violations and 0 accept violations** (log §9): the retained
accumulator's hardware bound is always >= the actual error, and every accepted
output satisfies `err <= gamma_K*T_exact`.
Highlights (`err/tol` | `bnd/tol` at W=96/128/160/192):

| mode | normal | wide60 | wide1000 | cancel | hpc | illcond |
|---|---|---|---|---|---|---|
| baseline s=16 | 0.0047/7.2 | 6e-8/0.062 | fail 1.4e73/1.7e75 | fail 5.6/6.5 | fail 2.5e22/5.2e24 | fail 4e146/2.6e148 |
| baseline s=40 | 0.0047/0.062 all W | 0.062 all W | fail | 0/0.062 all W | W=96: 2.2e13 fail; W=128: 2.5e3 fail; W=160/192: 0.0039/0.091 | fail |
| baseline s=49 | same | same | fail | 0 | W=96/128 fail; W=160/192: 0.0039/0.063 | fail |
| K-block B=1 s=16 | 0.0047/0.062 | 6e-8/0.062 | 0.00024/0.062 | 0/0.062 | 0.0039/0.062 | 0/0.062 |
| K-block B=4 s=16 | 0.0047/0.075 | 6e-8/0.062 | fail | fail | fail | fail |
| grouping global d=16 s=19 | 0.0047/0.073 | 6e-8/0.063 | 0.0076/0.13 | 0/0.062 | 0.0039/0.87 | 0/0.062 |
| grouping global d=16 s=16 | 0.0047/**1.2** | 6e-8/0.063 | 0.0076/0.13 | 0/0.062 | 0.0039/0.87 | 0/0.062 |
| grouping global d=32 s=23 | 0.0047/0.073 | 6e-8/0.062 | 0.0076/0.14 | 0/0.062 | 0.0039/0.52 | 0/0.062 |
| grouping global d=64 s=32 | 0.0047/0.062 | 6e-8/0.062 | 0.00024/0.44 | 0/0.062 | 0.0039/0.60 | 0/0.062 |

Window findings:
* For all s <= 19 modes, **W=160 is exact** (`d=0`); W=96/128 truncate but the
  window error stays >= 10^5x below tolerance on every certifiable output
  (`win/tol <= 2e-5`; usually 1e-15..1e-27). W=160/192 are indistinguishable.
* `W=96` meets tolerance on the certifiable s<=16 modes too (window error
  <=1e-2 of tol for grouping wide1000 at W=96: 8e-6): the *tolerance* window is
  only ~64 bits below the max product exponent, as the Lead noted. But it is
  not bit-exact and does not preserve the lossless-group exactness; we
  recommend W=160 (`P_bits + 10`) because it is the exact-width rule for s<=19
  at negligible cost, and it makes the window term a non-issue.
* For s=40/49 baseline, W=96/128 **fail** even on hpc_lognormal (the 292/342-bit
  CRT integer is cut by 198/134 bits relative to E); W=160 passes hpc
  (0.091/0.063) and W>=296/344 is exact. So high-s baseline is only safe with
  W_acc ~ P_bits(s)+3, not 160. This is a second reason to cap s at 19.
* K-block B=4 fails tolerance on wide1000/cancel/hpc/illcond regardless of W;
  B=1 is exact and certifies all six (bnd/tol=0.062, err/tol <= 0.0039).

### 4.3 Canonical vs random-mantissa (`_rm`) validation and exact-vs-hardware gap

The empirical results above are for the canonical scenarios; the power-of-two
matrices hide mantissa truncation. The same hardware-cheap model was run on the
four `_rm` cases (log §8). Summary of the hardware-cheap certificate:

| config | certified | worst passes | worst cost | fails |
|---|---:|---:|---:|---|
| **sorted d=16 s=18** | **10/10** | 30 (hpc_rm) | **33.75** | - |
| sorted d=16 s=19 | 10/10 | 30 | 35.62 | - |
| global d=16 s=18 | 10/10 | 43 (hpc_rm) | 48.38 | - |
| global d=16 s=19 | 10/10 | 43 | 51.06 | - |
| global d=16 s=17 | 9/10 | 71 | 75.44 | hpc_rm |
| sorted d=64 s=19 | 8/10 | 213 | 252.94 | wide1000_rm, hpc_rm |
| global d=64 s=19 | 8/10 | 256 | 304.00 | wide1000_rm, hpc_rm |
| sorted d=48 s=18 | 8/10 | 345 | 388.12 | wide1000_rm, hpc_rm |
| d=16 s=16 (any variant) | 7/10 | 273-365 | 273-365 | normal, wide1000_rm, hpc_rm |

Per-case best (hardware-cheap, s<=19) on canonical + `_rm`:

| case | best config | passes | cost | bnd/tol | s / Delta used |
|---|---|---:|---:|---:|---|
| normal | baseline s=17 (or global d=64 s=17) | 1 | 1.06 | 0.45 | s=17 |
| wide60 | baseline s=16 | 1 | 1.00 | 0.0625 | s=16 |
| wide1000 | global d=64 s=19 | 15 | 17.81 | 0.56 | coarse Delta, s=19 |
| cancel | baseline s=17 | 1 | 1.06 | 0.46 | s=17 |
| hpc_lognormal | sorted d=48 s=16 | 6 | 6.00 | 0.52 | coarse Delta, s=16 |
| illcond | global d=16 s=16 | 2 | 2.00 | 0.0625 | lossless |
| wide60_rm | global d=64 s=16 | 1 | 1.00 | 0.124 | |
| wide1000_rm | global d=16 s=17 | 29 | 30.81 | 0.39 | **d=16** |
| hpc_rm | sorted d=16 s=18 | 27 | 30.38 | 0.63 | **d=16** |
| illcond_rm | global d=64 s=16 | 2 | 2.00 | 0.0625 | |

Findings for the controller:
* Coarse Delta (48/64) is only certified on the canonical power-of-two cases.
  On `_rm` the group-level lost bound at s=16..18 explodes (e.g. global d=64
  s=18 wide1000_rm: 256 passes, bnd/tol 8e21) and even s=19 at d>=24 fails
  (group-level lost terms for random mantissas); **Delta=16 is the only Delta
  that certifies `_rm`**, with s=17 (wide1000_rm), s=18/19 (hpc_rm). So the
  planner's candidate set must include (d=16, s=17/18/19) and the fallback when
  coarse Delta fails is d=16, not "increase s at d=64".
* Exact-tolerance prototype vs hardware-cheap certificate gap (passes):
  * canonical wide1000 d=16 s=19: exact ~24, hardware-cheap 29 (d=64: both 15);
  * wide1000_rm: exact-tol global d=32 s=19 17 passes, hardware-cheap needs
    global d=16 s=17 29 passes (d=32 does not certify: 630 passes/bnd 7e6);
  * hpc_rm: exact-tol sorted d=24 s=18 15 passes, hardware-cheap sorted d=16
    s=18 27 passes; canonical hpc: hardware-cheap sorted d=48 s=16 6 passes
    (exact-tol needs s=32 at d=64 for 6 passes, so the hardware plan is not
    uniformly worse - it is a different pruning/threshold point).
  The gap is ~1.2-1.8x passes on `_rm`; it is the price of the factorised /
  group-level lost terms (no per-output pair-restricted sums) and of the
  T_lb tolerance (2 bits). The certificate remains sound: all outputs satisfy
  `bound_hw >= actual error` and `accept => err <= tol_exact`.

---

## 5. Controller FSM, pass accounting, latency

### 5.1 Certificate-driven controller

The controller is a **planner + executor**; because the certificate is
predictive, planning runs no array passes.

| state | action | exit / next |
|---|---|---|
| `S_IDLE` | wait for `start`; load config (s_cap, Delta set, tvariant, max_attempts) | -> `S_INGEST` |
| `S_INGEST` | stream raw A/B (AXI4-Stream or host B planes); classify specials; tile `emax`; row/col exponent spans; start `T_lb` superaccumulator after both sides are present | -> `S_PLAN` |
| `S_PLAN` | candidate ladder: baseline s=16,17,18,19; grouping `(global/sorted, Delta=64,48,32,24,16, s=16..19)`; evaluate cert/pass-count from tables only (FTU-G scaling for the candidate when needed). Choose the cheapest candidate with `bound_hw <= tol_lb` and all capacity/special checks ok; tie-break: more lossless (higher s) first, then global. If none certifies: K-block B=1. | -> `S_PREP` |
| `S_PREP` | run FTU-G for the chosen config (tags, group tables, planes, F, norms, L_A/L_B); if the planner already built them, skip | -> `S_SELECT` |
| `S_SELECT` | per-output pair lists, sort by `e_sum`, prefix selection, `theta_ij`, tail, kept masks; build pass list = union + active-output masks; `n_passes`; if `n_passes` exceeds cost guard (e.g. > 128 at the study tile) and K-block B=1 is cheaper, switch candidate | -> `S_PASS` |
| `S_PASS` | for p in pass list: load masked B planes, stream masked A rows, s plane GEMMs, write plane-dot; merge active outputs: CRT -> `C_p`, align/accumulate, update `bound_acc += lost_group + window`; check capacity; count executed passes | last pass -> `S_CERT` |
| `S_CERT` | per output: `bound_acc + tail + 2u*T_ub <= gamma_K*T_lb`, capacity ok, special handled | all ok -> `S_FINALIZE`; else -> `S_REFINE` |
| `S_REFINE` | ladder: raise s (16->17->18->19), decrease Delta (64->48->32->24->16), disable pruning (keep all pairs), finally K-block B=1 (128 passes) / Delta=1 -> 2D element pairs / B=1; zero accumulators; `wasted += executed_passes`; `attempt++`; if attempt > max -> mark uncertified flag and finalize best-effort? (B=1 guarantees certification at s=16: bound=tail(0)+0.0625 tol; so the ladder always terminates certified) | -> `S_PLAN` or `S_PREP` |
| `S_FINALIZE` | RN-even int2fp from `{acc, E, d, sticky}` (shift `d-E`), special mux, ov/un/sub flags, write output (2x32b words) | -> `S_DONE` |
| `S_DONE` | done; status: passes, attempts, cert flags, chosen config | -> `S_IDLE` |

**Conservative-bound ladder (explicit algorithm).** The controller never
accepts an output unless `bound_hw <= tol_lb` with the conservative
`bound_hw = lost_kept + tail_U + 2u*T_ub + window_err (+subnormal)`:

1. Ingest; compute `T_lb` (exponent superaccumulator) -> `tol_lb = gamma_K^+ *
   T_lb`, `T_ub = 4*T_lb`, base `= 2u*T_ub`.
2. For each candidate in order `(baseline s=16,17,18,19)`, then
   `(global/sorted, Delta=64,48,32,24,16, s=16,17,18,19)`:
   build tags/group tables (FTU-G scalar path), build pair lists, sort by
   `e_sum`, compute `tail_U`, `lost_kept` (factorised or per-pair group-level),
   `window_err`; accept the candidate iff `bound_hw <= tol_lb`, CRT capacity is
   ok and the pass-count guard holds; cost = `passes*s/16` + estimate of
   planning; keep the cheapest accepted candidate.
3. If no candidate is accepted, select K-block B=1 s=16 (always certified:
   `lost=0`, `tail=0`, base 0.0625*tol; 128 passes).
4. Execute the chosen candidate's passes in `S_PASS`; re-accumulate
   `bound_acc` and `window`; if the final check fails (should only happen on a
   capacity or model mismatch), mark `wasted += executed_passes`, zero
   accumulators, and move to the next candidate in the refinement order:
   raise s 16->17->18->19 at the same Delta; decrease Delta 64->48->32->24->16;
   disable pruning (keep all pairs); finally K-block B=1.
5. Special outputs are exempt from the bound check (bound=0) and go through the
   special mux. Overflow does not refine.

Refinement triggers: cert fail, CRT capacity fail, window term too large (it is
part of the cert), pass-count guard. Overflow/NaN/Inf do not trigger
refinement. A true element-wise fallback (Delta=1) is available as the last
ladder step instead of B=1; at K=128 either is 128 passes (per-output active
pairs <=128) and B=1 is simpler.

### 5.2 Pass counting and wasted passes

* **Predictive planner**: candidates are evaluated from tables; only the chosen
  candidate's passes execute; **wasted = 0**. At M=N=4 the planner cost is
  ~10 candidates x FTU-G (~4k cycles each, but tags/planes are shared/reused
  where configs coincide) + selector (~5k) ~ 20-50k cycles, comparable to
  ~10-20 passes; the arrays are idle during planning. (For full 128x128 tiles,
  tag/table work is ~125k cycles per candidate; the planner should evaluate
  configs in a likely order and stop at the first certified, or cache tags per
  Delta.)
* **Probe/retry variant** (baseline s=16 first, then predicted s, then
  grouping): extra passes = failed probe(s): normal 1, wide60 0, wide1000 2
  (s=16 and s=19 probes before grouping), cancel 1, hpc 2, illcond 2. Cost
  (main passes x s/16): normal 2.06, wide60 1.0, wide1000 20.0, cancel 2.06,
  hpc 8.19, illcond 4.19 (vs predictive 1.06 / 1.0 / 17.81 / 1.06 / 6.0 / 2.0).
* **Refinement after execution** (only if the plan is wrong, e.g. capacity
  violation or a model/RTL mismatch): wasted = passes executed at the failed
  attempt; the controller records it in `wasted_passes`.
* Candidate set for the planner (s<=19): baseline s=16,17,18,19; global and
  sorted grouping with Delta in {16,24,32,48,64} and s in {16,17,18,19}; plus
  K-block B=1. The canonical cheap configs use coarse Delta (wide1000 d=64 s=19,
  hpc sorted d=48 s=16); if any such config fails the planner falls back to
  **d=16 s=18** for `_rm`-like data (wide1000_rm 29p, hpc_rm 27p), or to K-block
  B=1 (128p). The robust all-case default (if per-input planning is disabled) is
  sorted d=16 s=18: 10/10 certified, worst 30 passes / cost 33.75.
* Per-output active pairs vs tile passes: e.g. wide1000 d=16 s=19 has 1541
  unpruned tile pairs, 128 per-output pairs, but only 29 kept tile passes (kept
  pairs per output 4); hpc d=16 s=19: 112 unpruned / 56 per-output / 42 kept
  (22 kept per output). At d=64 s=19: wide1000 256 unpruned -> 15 kept (7 per
  output); hpc 12 unpruned -> 6 kept. The pruning is what makes wide-dynamic
  data cheap: the *tile union* shrinks from 10^3 to 10^1.

### 5.3 Latency / bandwidth estimate

Cycle model (study tile M=N=4, K=128, s<=19):
* one plane GEMM: `~16*M + N + overhead` ~ 70-80 cycles (existing k-sliced
  array: 8 k-passes + pipeline per row; measured baseline 16 planes x 2 rows
  with preprocess+CRT = 4225 cycles is consistent with ~16 cycles/row/plane);
* pass = `s` plane GEMMs (~s*76) + merge: per active output ~`2s` (plane-dot
  reads) + CRT `s` cycles + align/accumulate ~4 -> ~45 cycles; at 16 active
  outputs ~720 cycles overlapped with the next pass's GEMMs via double buffering;
  pass ~ **1.4-2.2k cycles** at s=16..19;
* baseline s=16: FTU 6 rows x ~500 = 3.0k + 16x76 GEMM 1.2k + merge 0.6k +
  overhead = **~4.2-5k cycles** (matches the 4200-4225-cycle RTL log); s=17
  ~5.3k;
* wide1000 (global d=64 s=19, 15 passes): FTU ~4k + selector ~2k + 15x~2.1k =
  **~38k cycles** (about 9x the s=16 baseline);
* hpc (sorted d=48 s=16, 6 passes): FTU+sort ~5k + selector ~2k + 6x~1.8k =
  **~18k cycles** (~4x baseline);
* K-block B=1 s=16: 128 passes x ~1.8k + FTU ~4k = **~235k cycles** (~55x);
* unpruned grouping wide1000 d=16 s=19: 1541 passes x ~2.1k = **~3.2M cycles**
  (~760x baseline) - the reason pruning is mandatory.
* Full 128x128 tile: one plane GEMM ~2.2k cycles; merge/CRT dominates at
  ~45 cycles x 16,384 active outputs ~ 0.74M cycles per pass, so a pass is
  ~0.78M cycles; baseline s=16 ~0.8M cycles; 15 passes ~11M cycles. The merge
  stage is the full-tile bottleneck; options: parallel CRT lanes (e.g. 16
  outputs/cycle, CRT for s=19 is 19 sequential mod steps - pipeline 4-8
  parallel CRTs), or per-row bands. Estimate only; flagged as an open item.
* Bandwidth: per pass, A+B plane reads = `s*(M+N)*K` bytes (19*(4+4)*128 = 19.5
  KB at study tile; 19*256*128 = 622 KB at full tile). Existing read ports
  deliver K bytes/cycle per side (128 B/cycle) -> ~4.9k cycles/pass at full
  tile, below the 41k-cycle GEMM. Plane writes at ingest: `s*M*K` bytes
  (A) + `s*N*K` (B) = 622 KB at full tile; with parallel plane writes 32 words
  per plane per cycle x s planes -> K/4 = 32 cycles per row per side.

---

## 6. Cost model and area

### 6.1 Normalized cost (main passes x s/16; cert engine is scalar, no array passes)

Canonical cases, M=N=4, s_cap=19, W=160 (log §4-§6):

| method | normal | wide60 | wide1000 | cancel | hpc | illcond |
|---|---|---|---|---|---|---|
| baseline s=16 | bnd 7.2 fail | **1.00** | fail | fail | fail | fail |
| baseline s=17 | **1.06** | 1.06 | fail | **1.06** | fail | fail |
| baseline s=19 | 1.19 | 1.19 | fail | 1.19 | fail | fail |
| baseline s=40 (cap raised) | 2.5 | 2.5 | fail | 2.5 | **2.5** | fail |
| K-block B=1 s=16 | 128 | 128 | 128 | 128 | 128 | 128 |
| K-block B=4 s=16 | fail (actual+bnd) | ok (32) | fail | fail | fail | fail |
| grouping global, all pairs d=16 s=19 | 34.4 | 2.38 | 1541*19/16=1830 | 2.38 | 112*19/16=133 | 2.38 |
| pruned global d=16 s=19 | 9.5 (8p) | 2.38 (2p) | 34.4 (29p) | 2.38 (2p) | 49.9 (42p) | 2.38 (2p) |
| pruned global d=16 s=16 | fail (bnd 1.19) | 2.0 (2p) | 29.0 (29p) | 2.0 (2p) | 42.0 (42p) | **2.0** (2p) |
| pruned global d=32 s=19 | 3.56 (3p) | 2.38 (2p) | 27.3 (23p) | 2.38 | 17.8 (15p) | 2.38 |
| pruned global d=48 s=19 | 1.19 (1p) | 2.38 (2p) | 24.9 (21p) | 1.19 (1p) | 9.5 (8p) | 2.38 |
| pruned global d=64 s=19 | 1.19 (1p) | 1.19 (1p) | **17.8** (15p) | 1.19 (1p) | 7.1 (6p) | 2.38 |
| pruned sorted d=48 s=16 | fail (bnd 7.2) | 2.0 (2p) | 19.0 (16p) | fail (bnd 6.5) | **6.0** (6p) | 2.0 (2p) |
| pruned sorted d=16 s=18 | 8p/9.0 | 2p/2.25 | 30p/33.75 | 2p/2.25 | 27p/30.4 | 2p/2.25 |
| pruned global d=16 s=18 | 8p/9.0 | 2p/2.25 | 29p/32.6 | 2p/2.25 | 43p/48.4 | 2p/2.25 |
| predictive hybrid (best certified) | 1.06 | 1.00 | 17.81 | 1.06 | 6.00 | 2.00 |
| probe/retry hybrid | 2.06 | 1.00 | 20.00 | 2.06 | 8.19 | 4.19 |

`_rm` results (hardware-cheap): wide1000_rm best global d=16 s=17 29p/30.81
(bnd 0.39); hpc_rm best sorted d=16 s=18 27p/30.38 (bnd 0.63); wide60_rm 1p/1.0;
illcond_rm 2p/2.0. Robust all-10 default sorted d=16 s=18: worst 30p/33.75.

Notes: pruned global d=64 s=16 fails wide1000 (bnd 1.04e8) and hpc (1.27e22):
at coarse Delta with s=16 the groups are lossy and the group-level bound is too
large; s=19 fixes both (d=64 s=19: wide1000 15p/17.8, hpc 6p/7.1). Sorted d=48
s=16 gives hpc 6p/6.0 (better than global d=64 s=19 7.1). Normal at s=16 lossy
fails the group-level bound (1.19) -> baseline s=17 or s=19.

### 6.2 s vs width / planes / storage / residue-pipe area

From log §1 (area anchors: INT8 array 3.86 mm2, residue pipe 12-mod/128-lane
0.241 mm2 per side, FP32 prealigner 0.133 mm2, TSMC28 HPC+ logic-only; no SRAM
macros; assumptions flagged):

| s | P bits | headroom(K=128) | CRT/int2fp W | W_acc exact | planes | plane KB A+B (128x128) | residue pipes 2 sides (mm2) | cap note |
|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 16 | 125.38 | 6 | 128-136 | 136 | 16 | 512 | 0.64 | existing |
| 17 | 132.95 | 10 | 136-144 | 144 | 17 | 544 | 0.68 | s<=19: 160-bit CRT/acc |
| 18 | 140.45 | 14 | 144-152 | 152 | 18 | 576 | 0.72 | |
| 19 | 147.94 | 17 | **152-160** | **160** | 19 | 608 | 0.76 | recommended cap |
| 20 | 155.37 | 21 | 160-168 | 168 | 20 | 640 | 0.80 | |
| 24 | 184.64 | 36 | 192-200 | 192-200 | 24 | 768 | 0.96 | s<=24 cap |
| 32 | 240.42 | 64 | 248-256 | 256 | 32 | 1024 | 1.29 | |
| 40 | 291.86 | 89 | 296-304 | 304 | 40 | 1280 | 1.61 | s<=40 cap (hpc baseline) |
| 49 | 341.88 | 114 | 344-352 | 352 | 49 | 1568 | 1.97 | not recommended |

Area deltas vs the existing s=16 FP64 RTL (logic-only estimates; SRAM macros
unmapped):
* residue pipes (A and B): 16 -> 19 moduli = +19% (0.64 -> 0.76 mm2);
  s=40 = 2.5x (1.61 mm2).
* plane banks: 16 -> 19 banks = +19% storage (512 -> 608 KB; s=40: 1.28 MB);
  per-plane BRAM count 16 -> 19.
* CRT: 136 -> 160 bit: one sequential CRT unit, product 160x8 -> ~168-bit and
  mod-P reduction; area roughly +18% for the unit (small vs array); latency per
  output 16 -> 19 cycles. s=40: 292-bit -> ~2.2x width, product 296x8, latency
  40 cycles; still one sequential unit.
* int2fp: 136 -> 160 bit (~+18% of a small block); s=40 304 bit (~2.2x).
* wide accumulator + merge: W=160 x M*N bits (16 -> 2.6 kb at 4x4; 16k -> 320 KB
  at 128x128, in SRAM), one aligner/adder per merge lane, sticky; bound
  accumulators M*N x 80b (160 KB at 128x128), selector (per-output 128-entry
  list ~40 KB at 4x4; streamed at full tile), exponent superaccumulator.
  These are new blocks not present in the current FP64 RTL; rough estimate
  +0.3-0.6 mm2 at the study tile (control-heavy), dominated by SRAM at full
  tile. Assumption: control/accumulator logic is small vs the 4.23 mm2 array.
* area conclusion: s=19 raises the FP64 logic overhead by ~10-20% (residue
  pipes + CRT/int2fp + new cert/accumulator control); s=40 would raise residue
  pipes to 2.5x and plane storage to 2.5x and require W_acc=304/CRT 296-bit;
  only justified if hpc baseline s=40 (cost 2.5 vs 6.0-7.1 via grouping) is
  the chosen hpc path.

### 6.3 Why not s<=24 or s<=40

* s<=24: hpc baseline s=24 still fails (bnd 4.2e15); it does not buy hpc. It
  would only allow lossless grouping for Delta<=32 (s(32)=23) and reduce the
  s=19 d=64 lossy gap; the s=19 grouping numbers already certify (wide1000 15p,
  hpc 6p), so s<=24 is not needed.
* s<=40: the only certified route it enables is baseline hpc s=40 (1 pass,
  cost 2.5; probe+retry 3.5) and baseline normal/cancel/wide60 at s=40 (2.5
  each, worse than s=17/16). It costs 40 planes, 292-bit CRT, W_acc=304,
  ~2.5x residue-pipe area and ~2.1x plane storage. If the adaptive study's
  hybrid chooses baseline s=40 for hpc, take s_cap=40 (W_acc=304, CRT 296-304);
  otherwise s_cap=19 is recommended.
* s=49/54 does not fix wide1000 or illcond even in the exact simulation
  (baseline s=49 wide1000 7/16 over tol, illcond 16/16); it is not a solution.

---

## 7. RTL change list (mapped to existing blocks)

| block | change |
|---|---|
| `ozcore_fp64_prealigner.sv` | keep as single-scale S1-S5 (baseline / s=14..19 via widened `s_sel` 3-bit); add `ozcore_fp64_ftu_group.sv` (FTU-G: tags, phase P1/P2/P3, group tables, q/q_shift). Reuse S1/S2/S4/S5 expressions for per-group stats and per-lane q; new tag arithmetic and sort (optional). |
| `ozcore_fp64_residue_pipe.sv` + `ozcore_fp64_residue_pow.svh` | 16 -> 19 channels (moduli 191,181,179 appended as s=17/18/19); `s_sel` 3-bit; 19 residue generators per lane. q_base/q_shift encoding unchanged (covers s=54). |
| `ozcore_fp64_crt.sv` + weights | 136 -> 160-bit accumulator/weights/product; s=14..19 weight table (5 cases) and moduli; `s_sel` 3-bit; 19 sequential steps; keep `% P` reduction (or shift-subtract). |
| `ozcore_fp64_int2fp.sv` | 136 -> 160-bit acc/mag/round (parameterize W_ACC); LOD 160; shift 12-bit unchanged. |
| `ozcore_fp64_dot_core.sv` / `tile_core.sv` | parameterize s up to 19 and 160-bit; add mode hooks for masks/group tables (tile core is the numeric reference; can remain the unit-test vehicle). |
| `ozcore_fp64_preprocess_engine.sv` | either keep for baseline (16/19 planes) or replace with the FTU-G wrapper; add parallel plane-write ports `wr_plane_vec[18:0]` (or one port per plane), group tables write ports, tag write port. |
| `ozcore_fp64_crt_stage.sv` | extend to s=14..19 (19 plane-dot reads), 160-bit CRT/int2fp; add merge mode: accumulate `C_p` into the wide accumulator with `E` (from group tables), return `C_p` + `s_p` instead of final FP64; add `d/E` state. |
| new `ozcore_fp64_wide_accum.sv` | per-output W-bit align/accumulate + sticky + window bound + bound_acc; SRAM interface. |
| new `ozcore_fp64_selector.sv` | pair list build, sort, prefix/tail, theta/masks; pass list + active masks. |
| new `ozcore_fp64_cert.sv` | T_lb superaccumulator, L1/L_A/L_B accumulators, gamma_K_tol shifts, 64-bit normalised add/compare, special/subnormal terms. |
| new `ozcore_fp64_controller.sv` | FSM §5.1, candidate ladder, pass accounting. |
| `ozcore_full_core_rt.sv` | new `wide_mode`/`mode_sel`, 5-bit plane index (0..18), 160-bit CRT/int2fp path, tag/group-table ports, mask ports, wide-acc/selector/cert ports; keep legacy 10 modes untouched; add special-value policy to the FP64 path. |
| `ozcore_full_top_axi_rt.sv` | `NCH_MAX` 16 -> 19; MODE 13 (baseline s=14..19), MODE 14 (K-block), MODE 15 (grouping) or a WIDE_CFG register; new AXI windows: tags, group scale/directory tables, selector pass list/status, T_lb; output stream unchanged (2x32b per FP64 output, flags optional). B on-chip or host-precomputed B planes/tables as today. |
| AXI/register map | WIDE_CFG {mode, s_sel, Delta, variant, prune_en, s_cap}, WIDE_STATUS {passes, attempts, wasted_passes, cert_fail_mask, cap_fail, special_mask}, CFG/table load windows; legacy mode map unchanged. |

Legacy isolation: all new datapath is behind `fp64_mode`/`wide_mode`; legacy
10-mode regression must be rerun (existing rtmux regression log).

---

## 8. Verification plan

**Unit level (bit-exact vs Python model)**
1. FTU-G tags: global `g=(emax-e)//Delta` and sorted clusters; boundary cases
   `e = emax - m*Delta`, `e_hi-e = Delta-1/Delta`, zeros/subnormals/specials,
   empty groups, single-element groups, `G=1` and `G=K`; compare tags, `e_hi`,
   `n`, `mu`, `F`, `norm`, `L_A`, `L_B`, `L1` with `group_scan`.
2. q/residues: existing residue pipe vectors extended to s=17/18/19 and to
   lossy λ<0 (s=16 with Delta>6); `q_base/q_shift` at s=19 headroom 17.
3. CRT/int2fp: vectors for s=14..19, 160-bit; compare `C_p` and final bits/flags.
4. Windowed accumulator: vectors covering `E` re-anchoring, multi-contribution
   alignment, `d=0` (exact) and `d>0` truncation, negative contributions,
   cancellation, sticky; compare `{acc,E,d}` and RN-even bits with
   `windowed_accumulate`.
5. Selector: pair list, sort ties, prefix/theta, tail, kept masks, pass union;
   compare pass counts and bounds with `select_and_certify`; check
   `theta`-based mask equals the kept set.
6. Certificate engine: T_lb superaccumulator vs exact `T_lb`; `T_ub=4*T_lb`;
   gamma_K shifts; normalised add/compare round directions (bound up, T_lb
   down); subnormal allowance; special masking; compare `accept` bits.
7. Controller: ladder transitions, pass accounting (executed/wasted), refine
   on capacity/large window, termination at B=1, attempt limit; inject forced
   cert failures and verify zero silent accepts.

**System / vector coverage**
* 6 canonical scenarios + 4 `_rm` scenarios (random mantissas) + random
  exponent/mantissa matrices with M,N in {2,4}, K in {8,128}; cancellation,
  ill-conditioned, anti-correlated exponents (guaranteed abs-GEMM failure),
  huge/tiny products, subnormal inputs/outputs, overflow boundary, zeros,
  all-zero rows/cols, single-element rows, NaN/Inf/Inf*0/mixed Inf.
* Pass-count checks: tile passes = |union of kept pairs|; per-output kept <=K;
  full-pair pass count; print/compare with model for every vector.
* Certificate soundness: for every output assert `bound_hw >= |result - exact|`
  and `accept => err <= tol_exact`; adversarial search (fuzz) for violations;
  verify `T_lb <= T <= T_ub`; verify lossless s=19 Delta<=16 gives
  `lost=0`; verify window term equals model. **Already run in the model**:
  `python3 sw/fp64/fp64_wide_dyn_hw_model.py --soundness` -> 220 instances
  (10 cases x 22 configs), 3520 outputs, 2705 accepted, **0 bound violations,
  0 accept violations** (log §9). The full sweep
  (`--soundness-full`: 10 cases x all 46 configs, 460 instances, 7360 outputs,
  6025 accepted) also gives **0 bound violations, 0 accept violations**
  (log §10).
* Bit-exact RTL vs model: outputs, special/ov/un/sub flags, cert flags, pass
  counts, chosen config, `E/d/acc` traces on small tiles.
* Regression: existing 10-mode `tb_full_core_rtmux` and FP64 s=14/15/16 vectors
  must remain bit-exact; area/timing reports (DC A/B) for 160-bit CRT/int2fp and
  19-plane variants.
* End-to-end model checks already in the log: tolerance bracket on all cases;
  window error vs tolerance; K-block B=1 certification; pruning pass counts.

**Acceptance mapping** (from `docs/fp64_design.md` §4): criteria 1/3/4/5/7/8 get
new evidence from this design; criteria 2/6 require the RTL implementation and
regression; 9 = this doc + log + model.

---

## 9. Assumptions, open risks, and what is *not* done

* RTL is **not** implemented; all area/cycle numbers are estimates from the
  existing synthesis anchors and the measured 4225-cycle baseline, not from a
  new synthesis or simulation. SRAM macros are unmapped, as in the existing
  area document.
* The exact simulation certificate (pair-restricted lost terms + exact `T`)
  certifies some configs that the hardware-conservative bound does not: s=16
  lossy normal (exact bnd/tol 0.137; hardware group-level 1.19 -> use s=17 or
  19), and coarse-Delta s=16 configs. The chosen s<=19 configs and the `_rm`
  validation in the log show the hardware bound still certifies all cases with
  modest extra passes (e.g. wide1000 d=16: 29 hardware vs ~24 exact).
* The hardware certificate's `T_lb` is up to 4x below exact `T`; the RN
  allowance uses `T_ub = 4*T_lb`, making the lossless base 0.0625*tol. This is
  the price of avoiding the abs GEMM; if a tighter tolerance is needed, add
  abs-value planes to the kept passes (+s planes per pass, ~2x array work).
* Sorted grouping needs a per-row sort; it is optional. Global bins are the
  default and need no sort.
* Full-tile (128x128) merge/CRT and selector costs are estimated and dominated
  by output-side work; a production 128x128 wide-dyn tile likely needs
  parallel CRT lanes and/or row bands. The study tile is M=N=4; M=N=2 is in the
  log for comparability.
* `_rm` data needs Delta=16 (s=17..19) under the hardware-cheap certificate;
  coarse Delta=64/48 is only valid for the canonical power-of-two cases. The
  planner must therefore always include d=16 s=17/18/19 and fall back to
  d=16 s=18 (10/10 cases, worst 30 passes / cost 33.75) before K-block B=1.
* Special-value handling is missing from the current full_core/full_top FP64
  path and must be added; the wide-dyn design assumes the tile-core policy.
* The predictive planner's table-building cost (FTU-G per candidate) is
  estimated; caching tags per Delta or evaluating candidates in a likely order
  keeps it below the pass cost at the study tile.

---

## 10. Reproduce

```bash
# round-2 simulator (Lead)
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4
# hardware model (this doc; full run ~90 s)
python3 sw/fp64/fp64_wide_dyn_hw_model.py > docs/fp64_results/round2_hw_model.log
# certificate soundness sweep (appended as SECTION 9; ~25 s)
python3 sw/fp64/fp64_wide_dyn_hw_model.py --soundness >> docs/fp64_results/round2_hw_model.log
# full sweep over all 46 configs (~5 min); result recorded as SECTION 10
python3 sw/fp64/fp64_wide_dyn_hw_model.py --soundness-full >> docs/fp64_results/round2_hw_model.log
# note: *.log is in .gitignore - force-add the log if it must be committed:
git add -f docs/fp64_results/round2_hw_model.log
```
