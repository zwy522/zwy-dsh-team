# Independent verification: wide-dynamic-range FP64 round-2 study

Verification artifact: `sw/fp64/wide_dyn_verify.py` (~3,200 lines) and its full log
`docs/fp64_results/round2_verify.log`. Verification was performed by an independent
teammate from the locked specification, without editing the round-2 simulator. Only
this section, the verifier and the log are in the verifier's write scope.

Reproduction commands:

```bash
cd /home/oem/src/ozcore-gemmini-wide-dyn
python3 sw/fp64/fp64_wide_dynamic_study.py > /tmp/prelim.log   # 2.0 s, diff vs committed log
python3 sw/fp64/wide_dyn_verify.py --round2 --extra \
        --out docs/fp64_results/round2_verify.log
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4 --outdir /tmp/<clean_t4>            # clean rerun
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4 --extended --outdir /tmp/<clean_t4_ext>
```

## 1. Method

The verifier contains its own, from-scratch reference implementation:

* FP64 decode (normal/subnormal/zero/sign), exact `Fraction` value, correct RN-even
  encoding (random values, exact ties, subnormal ties);
* separate implemention of the HLS-faithful tight scaler (8-bit visible mantissa,
  `lz`/`frac_M`/`borrow`/ceil-magnitude shift) and of the CRT reconstruction/capacity
  test with the 49-modulus extended plan;
* the scenario generator re-implemented from the preliminary study's loops;
* all four method families (baseline, K-block, global-interval grouping,
  within-row/column sorted grouping), pair-restricted lost-bit certificate, pass
  counting, group/span statistics;
* own `U_pair`, `T_lb` and windowed-accumulator checks for the hardware/adaptive
  follow-ups.

The reference primitives are cross-checked against `ozcore_fp64_ref.py` /
`ozcore_fp64_proto.py` (decode 399 patterns, RNE 1,000 values, scaler 80 random
vectors up to K=128 and s=49, CRT 40 random dots, gamma). The Lead simulator is
only imported by the comparison driver; its own `exact_and_absprod` is passed to it
and independently re-derived (tolerance `γ_K·Σ|a b|` checked as an exact Fraction).

For the six canonical scenarios the matrices are taken from the simulator's
`load_cases`; the verifier's independent generator reproduces them bit-for-bit
(including the one shared RNG across `GEN_CASES`, so `_rm` draws do not depend on
case selection). For every method/configuration and every output, the verifier
compares **exactly as Fractions**: actual error `|RN-even(T) − exact|`, tolerance,
certificate bound, CRT `cap_ok`, per-output pairs, tile passes, cost, group counts
and spans. Adversarial matrices, seeds and K values are generated independently.

## 2. Preliminary study reproduction

* `python3 sw/fp64/fp64_wide_dynamic_study.py` (2.0 s, 69 lines) is **byte-identical**
  to the committed `docs/fp64_results/wide_dynamic_study.log` (`diff` empty).
* Independent re-derivation (own scaler/CRT/RNE/certificate, not the script's
  results): all 75 preliminary checks pass — baseline max err/tol and over-tol for
  the 6 cases; all 42 K-block rows (`B=64..1`, passes, over-tol, max err/tol);
  all 24 strata rows (`W=4,8,16,32` pairs, err/tol, bound/tol); the baseline-failure
  claim; the block thresholds (wide1000 needs B≤4, cancel and hpc_lognormal need
  B=1 at the 4-output tile); the strata W=32 claims (pairs 4/2/116/2/22/2 and
  bound/tol ≤0.023). Baseline output bits also equal `ref.gemm_fp64_bits(s=16)`.

## 3. Round-2 simulator verification

### 3.1 Full sweeps reproduce exactly

* Default 6 cases, M=N=4, K=128, seed 20261230: **234 method rows / 3,744 outputs**
  (39 configs/case; the s=16 duplicate rows for Δ=4,5 are correctly deduplicated
  because s(Δ)=16 there). Every err/tol/bound/cap_ok/pairs/passes/cost and every
  group/span statistic matches the independent reference **exactly**.
* Extended 10 cases (`+ wide60_rm, wide1000_rm, hpc_rm, illcond_rm`): **390 rows /
  6,240 outputs**, likewise exact. (Note: `CASES+EXTRA_CASES` is 6+4 = 10 cases, not
  9; the on-disk extended files accordingly have 390 rows, not 351.)
* M=N=2 default sweep: 234 rows; baseline s=16 and K-block B=64..1 reproduce the
  preliminary log's over-tol and max err/tol for all 6 cases (192 values).
* Key wide1000 M=N=4 numbers independently confirmed: baseline s=49 fails 7/16
  (max err/tol 4.373e40, bnd/tol 4.744e42); K-block B=4 fails **9/16** (2.338e49,
  2.571e62); grouping sorted Δ=16 s=16 = 1,251 tile passes, mean per-output pairs
  124.6875, max err/tol 2.441e-4, bound/tol 0.015625, over 0/16. (An earlier Lead
  message quoted 10/16, 4.68e49 and ~125.6 pairs; those were from a scratch
  prototype and are not what the committed simulator/CSV produce.)

### 3.2 Certificate soundness — one specification-level finding

* **Certified outputs are sound**: for every output with `bound ≤ tol` (accepted /
  "certified safe") across all 38,768 audited cap-ok outputs, `bound ≥ actual
  error`. No output is ever certified safe while its actual error exceeds its
  bound (0 false-safe cases).
* **Strict `bound ≥ actual` fails by ~1e-16 on 7 outputs of one extended-sweep
  configuration**: `illcond_rm`, K-block **B=2**, s=16, outputs
  (0,0),(0,1),(0,3),(2,2),(3,0),(3,2),(3,3). For these, `T` (the simulated
  pre-rounding result) is far from exact (T≈2.5e285 vs exact≈2.6e153), so the
  final RN-even conversion of `T` contributes up to `u·|T|`, while the specified
  bound only carries `2u·|AB|` per block. Observed relative shortfall ≤7.2e-17
  (e.g. out(0,1): err − bound ≈ 7.2e-17·err). All 7 rows are already rejected:
  over-tol 16/16, bound-over 16/16, bound/tol≈7.2e145. The same shortfall does not
  occur in the default sweep, grouping, baseline, Δ=1, adversarial, seed or
  alternate-K runs.
* Triage: this is not an implementation bug — the simulator computes the specified
  formula exactly. It is a limitation of the specified final-output allowance when
  the pre-rounding result diverges catastrophically from the exact value.
  Recommended amendment if strict `bound ≥ actual` is required: add a final
  output allowance `u·|T|` (or `2u·|T|`; `T` is available before rounding) to the
  bound. Otherwise document it, noting that only already-rejected outputs are
  affected and no certificate decision changes.
* Capacity: `cap_ok` from the simulator equals the independent `2|C|<P` check for
  every output; **0 cap_bad** in default+extended+Δ=1 sweeps (644 method results,
  10,304 outputs), adversarial cases (including K=256 near-2 stress), seed runs and
  K=16/256 runs. Lossless configurations (grouping s(Δ), Δ=1, B=1, baseline s=49)
  never have cap_bad.

### 3.3 Lossless configurations give the RN-even exact sum

* Grouping with s(Δ): all 160 results / 2,560 outputs are RN-even exact for both
  variants, Δ=4,5,8,12,16, all 10 cases (default + `_rm`), 0 mismatches; `min λ` in
  groups is consistent with the headroom analysis (s(Δ)=16,16,17,18,19 for Δ=4,5,8,12,16;
  headroom table reproduced exactly: -1,2,6,10,14,17,21,… for s=14..20).
* K-block B=1 (K passes): all outputs RN-even exact and cap-safe, all 10 cases.
* Baseline: s=49 is RN-even exact for normal, wide60, cancel, hpc_lognormal,
  wide60_rm, hpc_rm (16/16 each); it fails wide1000 (9/16 exact, 7/16 over-tol),
  wide1000_rm (12/16 exact, 3/16 over), illcond and illcond_rm (0/16 exact, 16/16
  over). The first s in the 14..49 sweep with all 16 outputs RN-even exact is:
  normal 28, wide60 16, cancel 19, wide60_rm 32; none for wide1000, illcond,
  wide1000_rm, illcond_rm (and hpc_lognormal/hpc_rm reach all-exact output only at
  s=49 — their T retains a tiny residual, bound/tol=0.01563, but every output
  rounds identically to the exact sum). The global exactness implication
  (`all pair/block residuals zero && cap_ok ⇒ RN-even exact`) holds for all
  audited outputs; K-block B=2 is exact for only 138/256 outputs.
* Δ=1: the two variants are exact per-element (= per-exponent group) sums for all
  10 cases (320 outputs); also verified against brute-force exact per-element sums
  for K=8/K=16 (384 outputs). Note: for wide data the Δ=1 **tile pass count can
  exceed K** (per-output pairs can reach K; tile passes are the union over 16
  outputs), so Δ=1 is an exactness fallback, not a K-pass fallback; K-block B=1
  (128 passes, per-block exact) is the K-pass exact fallback. Tile passes
  (global/sorted) at Δ=1 s=16: normal 1159/1107, wide1000 2038/1918,
  hpc_lognormal 1828/1684, wide1000_rm 2047/1919, hpc_rm 1811/1631, while wide60
  4/4, cancel 2/2, illcond 2/2; max per-output pairs is 128.

### 3.4 `s=16` "lossy" variants and `_rm` lost-bit cases

* The preliminary scenarios wide60/wide1000/hpc_lognormal/illcond and cancel are
  powers of two (or single-element groups): right shifts are exact, so their s=16
  grouping rows show bound/tol = 2/128 = 0.015625 and are RN-even exact — the
  "lossy" label is a capacity/headroom guarantee label, not a per-draw fact.
* Real lost bits at s=16 appear on normal at Δ=12/16 (bound/tol 0.0291/0.1331;
  err/tol still 0.0047) and, more strongly, on `_rm`: wide1000_rm sorted Δ=16
  bound/tol 0.8497 (err/tol 0.8302), global Δ=16 0.0750, sorted Δ=12 0.0279;
  hpc_rm sorted Δ=16 0.4722, global Δ=16 0.1405, sorted Δ=12 0.0291; wide60_rm
  and the other Δ≤8 rows only lose tiny bits (bound/tol≈0.0156).
  **On these draws the s=16 variants still certify** (over-tol 0, bound-over 0) and
  `bound ≥ actual` holds for every output, but the margin reaches 0.85, so s=16 is
  not a guarantee; s(Δ)=19 is required for the lossless guarantee and gives
  bound/tol=0.0156. The certificate does catch the lost bits (bound grows from
  0.0156 to 0.85), as intended.

### 3.5 Pass counting, groups and cost

* Baseline: 1 pass, 1 pair/output. K-block: ceil(K/B) passes, per-output pairs =
  passes. Grouping: tile passes = |union over outputs of nonempty (g,h) pair keys|
  = simulator `passes`; per-output pairs = number of that output's pair keys.
  Verified for all 1,956 grouping results (and baseline 564 / K-block 386 results); cost = passes·s/16. Examples: wide1000
  sorted Δ=16 s=16 → 1,251 tile passes, per-output pairs 128/124.7/… (min/mean/max
  in log); wide1000 Δ=1 sorted → tile passes > K (see log); adversarial 4×4 K=32
  case has tile passes strictly greater than the max per-output pair count.
* Global bins are emax-anchored on unbiased exponents (`(emax−e)//Δ`), sorted
  groups are descending-exponent greedy clusters with span ≤Δ−1 (ties by k).
  Boundary/tie adversarial tests (`bin_boundary_K8`: A=4 groups, B=3 groups for both
  variants; 4 pairs) and group/span statistics match the reference.

### 3.6 Seeds, alternate K, and adversarial matrices

* 5 seeds (1, 2, 3, 20261229, 20261231), 10 cases, M=N=4 K=128: grouping s(Δ) stays
  RN-even exact (8,000 outputs) and cert-tight (max bound/tol 0.01562), Δ=1 and B=1
  exact; baseline s=16 fails wide1000(_rm) (15-16/16) and illcond(_rm) (16/16);
  baseline s=49 fails wide1000 3-9/16 and wide1000_rm 3-10/16 (and illcond(_rm)
  16/16) and reports bound-over on those cases for every seed; K-block B=4 fails
  wide1000 7-13/16, wide1000_rm 8-13/16, illcond(_rm) 16/16, hpc_rm 5-9/16 for
  every seed. s=16 lossy rows still certify on all 5 seeds (over=0, bound_over=0,
  worst bound/tol 0.798 on hpc_rm); the per-seed table is in the log.
* K=16: grouping with the K=128-derived s(Δ) is still lossless and cap-safe (1,600
  outputs exact; bound/tol ≤0.125 = 2/K, the RN-allowance floor) and certifies;
  Δ=1 and B=1 exact; baseline s=16/s=49 and B=4 still fail on
  wide1000(_rm)/illcond(_rm). **At K=16 the s=16 lossy variants do NOT certify** on
  some `_rm` draws: 2 rows over-tol, 3 bound-over, worst bound/tol 3.692; the
  certificate flags every over-tol row (0 false-safe), so s(Δ)=17/18/19 is
  required at K=16 too (s=16 is not a free lunch at smaller K). K=256 behaves like
  K=128 (see log). The s(Δ) mapping is K=128-specific but conservative: own
  headroom-derived minimal s for K=16 is {15,16,16,18,19} and for K=256 equals
  the K=128 mapping {16,16,17,18,19}.
* 18 hand-built adversarial matrices (M=N=2, K=128/256, plus 4×4 K=32 and 2×2
  K=8): anti-correlated exponents (all products +1; wide mantissas/signs), exact
  cancellation across bins and within a bin, cancellation of 2^1000 terms, extreme
  anti-correlation (2^-249 result; the 2^500/2^-1000 variant makes the simulator's
  float(err/tol) overflow at ratio 2^1483 — see limitations), K=128 exponent extremes, near-2 ties with
  stress on the tight scaler/CRT, all-zero/zero-row/zero-column outputs (tol=0
  handling), subnormal/underflow products, bin-boundary, tile-pass union, K=256
  near-2 capacity stress, K=256 lossy group. For all: exact recompute matches,
  `bound ≥ actual` holds, grouping s(Δ) and Δ=1 are RN-even exact, B=1 exact,
  no cap_bad, and the designed baseline failures occur (anti-correlated ×2,
  cross-bin cancellation, extreme anti-correlation, exponent extremes). The
  exact-cancellation constructions (`cancel_same_bin`, `cancel_wide_mant`,
  `extreme_cancel`) are computed exactly (err=0) even by baseline s=16, and
  `lossy_group`'s baseline s=16 is within tol (err/tol=0.00334) even though its
  grouping s=16 loses bits. `lossy_group` (127 near-2 + 1.3·2^-7) loses real bits
  at Δ=16 s=16 but still certifies; s=19 is exact. (One exception category is the
  illcond_rm/K-block B=2 finding of §3.2 — B=2 is not in the adversarial config
  set.)

### 3.7 CSV/log consistency

* The committed `docs/fp64_results/round2_sweep.csv`, `round2_outputs.csv`,
  `round2_sweep.log` and the `_extended` trio are **byte-identical** to a clean
  rerun of the current simulator (hash `9892fdda…`, git HEAD `ab593ae`).
* Every sweep-CSV row's aggregates (over_tol, bound_over, max ratios, pairs,
  groups/spans, cap_bad, cost, passes) and every outputs-CSV row's
  pairs/err_tol/bound_tol/cap_ok equal the independent recomputation; using the
  independent Fraction bound/error, all 3,744 + 6,240 output rows are checked for
  soundness (only the 7 rejected rows of §3.2 are strict under-bounds; no certified
  row is).
* History note: an earlier snapshot of the committed CSVs (18:14) was stale
  (234 rows while a pre-dedupe simulator produced 258, missing Δ=4/5 s=16
  duplicates); the Lead deduplicated `sweep_config` and regenerated at 18:17; the
  current files are consistent.

## 4. Hardware-model and adaptive follow-up checks

Performed independently in the same verifier (`--extra`); hashes of the modules
checked are printed in the log.

* **T_lb tolerance bracket**: `T_lb = Σ 2^(eA+eB)` (normalized subnormal exponents)
  satisfies `T_lb ≤ T < 4·T_lb` on all 160 non-zero outputs of the 10 round-2
  cases (min T/T_lb = 1, max 2.042) and on 20 random matrices containing 998
  subnormal and 411 zero inputs (80 non-zero outputs); zero products give
  `T_lb = T = 0`. The hw model's `tol_lower_from_exponents` equals the independent
  `T_lb` exactly in every case.
* **U_pair soundness**: `U_max = n·2^(eA_hi+eB_hi+2)` and
  `U_elem = Σ 2^(eA+eB+2)` are both ≥ |pair sum| for all 58,169 pairs (10 round-2
  cases + 10 random matrices, Δ=4/8/16, global+sorted; min |sum|/U_elem = 0,
  achieved by exact cancellation pairs).
* **Windowed aligned accumulator**: `hw_model.windowed_accumulate` with
  W_acc=160 and `crt_bits_s = P_bits(s)` gives d=0 (bit-exact, bits == RN-even
  exact T) for s=16 and s=19 grouping configurations (1,920 accumulations across
  D=4/16, global/sorted, 10 cases); for W=96/128 the truncation error obeys
  |value−T| ≤ window_err + u·(T+window_err) in all 1,920 cases. (This verifies the
  model's arithmetic and error bound; the full hardware log/report is the
  hw-mapping owner's deliverable and was not line-by-line re-derived here.)
* **Adaptive pruned grouping — module functions** (module hash printed in the
  log; it changed several times during verification): for 40 configs on 10 cases,
  all 23,159 pair records (C, μ, ν, lost, ab, actual, U_elem, U_max) were
  recomputed from A/B and matched exactly; U_pair sound; the bound formula
  `kept lost + 2u·ab + Σ_dropped U_elem + 2u|A||B| + 2u·kept_lost (+subnormal)`
  reproduces the adaptive bound, matches `eval_grouping`, and `bound ≥ actual`
  for all 640 outputs; tile passes = |union of kept pair keys| and cost =
  passes·s/16; accepted configs have no over-tol output. Coarse-to-fine
  (Δ0=64, s=16, global) on 14 adversarial cases accepted every case (with
  K-block-B=1 fallback where needed), final `bound ≥ actual`, final passes =
  union of kept pairs and level pass sums correct.
* **Adaptive CSV audit — final 18:36 regenerated tables** (`docs/fp64_results/round2_adaptive*.csv` 18:37 regeneration,
  module hash `2f826979`; last block of the log, **10 PASS / 0 FAIL**):
  main CSV 1,090 rows / 855 accepted is consistent (U_sound True, including all
  14 `kblock_fallback` rows now with `bound_sound=True`, cap_bad=0, accepted ⇒
  over_tol=bound_over=0 and max ratios ≤1); outputs CSV 17,440 rows = Σ n_out
  (complete), all bound_tol ≥ err_tol with True sound/cap flags, 105 zero-product
  rows err_tol=bound_tol=0; seeds CSV 900 rows (180/seed), 857 accepted, 0
  `bound_sound=False`, 0 `U_sound=False`, 0 cap_bad, 0 accepted rows with
  over_tol>0/bound_over>0, 0 `kblock_fallback` rows (no B=1 fallback triggered);
  coarse_sweep 430 rows (254 accepted) consistent. Independent
  recomputes: 24/24 coarse-to-fine rows, 25/848 pruned rows, 7/68 hybrid_pre
  rows, 17/750 seed-pruned rows and 7/100 seed-hybrid rows (fresh cache per
  seed), all with 0 mismatches.
  History / audit trail: the 18:29 snapshot had two defects, both fixed in the
  18:36 regeneration. (a) **Seeds pairing-cache bug**: `_PAIR_CACHE` was keyed by
  `(case['name'], Δ, variant, s)` only, so in the seeds loop (which reloads the
  same case names for each seed) seeds ≠ 20261230 reused the 20261230 pairing
  while comparing against the new seed's exact/tolerance. In the old
  `round2_adaptive_seeds.csv` (600 rows), 252/450 pruned rows had
  `bound_sound=False` and 98 pruned + 8 hybrid rows were `accepted=True` with
  `over_tol>0` (false-safe), e.g. `1:illcond_rm` pruned global D=16 s=16:
  accepted, over_tol=16, err/tol=2.414e12, bound/tol=0.0318; with a fresh cache
  the same call is accepted with err/tol=0.00504, bound/tol=0.03125. Root cause
  and repro were sent to the Lead/adaptive; the fix keys the cache by
  `case['uid']` and calls `clear_cache()` per seed. The old seeds table is
  superseded; the 18:36 and 18:37 regenerated tables were both audited (10 PASS /
  0 FAIL each; the 18:37 regeneration reflects a further candidate-list edit, same
  row counts and same corrected seed totals). (b) **Outputs
  completeness**: `run_study` appended the 14 adversarial `kblock_fallback` rows
  to the main table but not their 224 per-output rows (17,216 vs 17,440) and
  left their `bound_sound` blank; the regenerated outputs CSV is complete and
  flags are filled.
  Corrected seed sensitivity (from the regenerated seeds CSV): baseline s=49
  fails wide1000 3-9/16 and wide1000_rm 3-10/16 (and illcond(_rm) 16/16) for
  every seed; K-block B=4 fails wide1000 7-13/16, wide1000_rm 8-13/16,
  illcond(_rm) 16/16 and hpc_rm 5-9/16; baseline s=16 fails wide1000(_rm) 15-16/16
  and illcond(_rm) 16/16; grouping s(Δ) is exact and certifies on all seeds;
  s=16 lossy rows still certify on all 5 seeds (worst bnd/tol 0.798), and no B=1
  fallback occurs. The Lead-quoted corrected totals were independently
  reproduced from the regenerated seeds CSV: hybrid_pre cost sums (cap=19 /
  cap=40) = 52.19/29.62 (canonical), 52.56/30.62 (seed 1), 58.00/34.12 (seed 2),
  47.81/27.88 (seed 3), 52.44/30.88 (seed 20261231); all 20/20 hybrid rows
  accepted per seed; D=96 s=32 accepted = 10/10 canonical, 8/10, 9/10, 10/10,
  9/10 for seeds 1/2/3/20261231; no B=1 fallback.

## 5. Limitations and not-verified items

* Strict `bound ≥ actual` holds except the 7 rejected illcond_rm/B=2 outputs of
  §3.2; the specified formula's final-RN allowance is not sufficient when
  |T| ≫ |AB|. No certified-safe decision is affected.
* Robustness (not hit by the study's fixed scenarios): `run_baseline` (and the
  group/K-block output dicts) compute `float(err/tol)`; with an adversarial
  A=2^500 / B=2^-1000 anti-correlated pair the ratio is ~2^1483 and the simulator
  raises `OverflowError` instead of reporting an over-tol output. Max ratio in the
  study sweeps is ~1e150, so the fixed runs are unaffected; clamping the ratio
  (e.g. `err/tol` only compared as Fraction, or report >1e308 as inf) would make
  the tool robust to such inputs. The verifier's extreme_anti case was softened
  to 2^250/2^-500 to stay below float range.
* `s=16` lossy variants still certified on all tested K=128 draws; this is
  empirical (worst margin 0.85 on wide1000_rm D=16), not a guarantee — the
  guarantee comes from s(Δ) (bound/tol 0.0156) or K-block B=1. At K=16 the s=16
  variants do NOT certify on some `_rm` draws (2 over-tol / 3 bound-over rows,
  worst bound/tol 3.692; 0 false-safe), so s(Δ) is required there too.
* Capacity checks are exhaustive for the tested matrices/configs, not a proof for
  arbitrary inputs; the K=128-derived s(Δ) mapping was validated at K=8/16/32/256
  for the tested cases only (headroom method predicts K=16 minimal s is smaller).
* hw-model: T_lb/U_pair/window arithmetic verified as above; the full hw log and
  area/bandwidth/width-model claims were not independently re-derived.
* Adaptive: the module was edited repeatedly during verification (hashes
  `7530f6e2` → `5d761f7b` → `50d4e959` → `c7bd7742` → `2f826979`); every adaptive
  result in this section is for the final audited hash `2f826979` (log prints
  it); the 18:37 tables and the 10 PASS audit were re-run against that hash. Main,
  coarse, adversarial, seed tables were checked for internal consistency on all
  rows and spot-recomputed on samples; hybrid selectors were sampled (7/68 main,
  7/100 seeds), not exhaustively re-planned. The adaptive seeds table was
  regenerated after the cache fix and re-audited; its numbers supersede the
  18:29 snapshot. If the module changes again, the `--adaptive-csv` audit must
  be rerun.
* The `_rm` "harder draw" observation is seed-dependent: with seed 20261230
  wide1000 baseline s=49 fails 7/16 and wide1000_rm 3/16, whereas other seeds
  give 3-10/16; both are far from certified and the certificate always reports
  bound-over. No seed produced a cert-safe baseline for wide1000/illcond.
* The preliminary study's own `strata` used raw-exponent `er//W` bins, whereas
  round-2 global grouping uses emax-anchored unbiased-exponent bins; hence W=32
  pairs differ from the preliminary table (e.g. wide1000 116 vs round-2 Δ=32
  equivalent). Both are internally consistent; this is a definition change, not
  an error.

## 6. PASS/FAIL summary

| Area | Result |
|---|---|
| Preliminary study rerun == committed log | PASS (byte-identical) |
| Preliminary claims re-derived independently (75 checks) | PASS |
| Default sweep 234 rows / 3,744 outputs exact recompute | PASS |
| Extended sweep 390 rows / 6,240 outputs exact recompute | PASS |
| Tile-2 comparability with preliminary log | PASS |
| Certificate formula (bound == independent Fraction recompute) | PASS |
| Certificate soundness for certified outputs (bound≤tol) | PASS (0 false-safe) |
| Strict bound ≥ actual for every cap-ok output | **FAIL in 7 rejected outputs** (illcond_rm kblock B=2 s=16; ≤7.2e-17 relative; formula limitation, §3.2) |
| CRT capacity (no cap_bad; lossless configs clean) | PASS |
| Grouping s(Δ) RN-even exact (incl. `_rm`) | PASS |
| Baseline s=49 exact where lossless; fails wide1000/illcond(_rm) | PASS |
| K-block B=1 exact | PASS |
| Δ=1 exact (K=128, 10 cases; K=8/16 brute force) | PASS |
| s=16 lossy certifies on tested K=128/256 draws; lost bits on normal/`_rm` | PASS (empirical; worst margin 0.85 at K=128; at K=16 s=16 rows can exceed tol and are flagged bound-over, no false-safe) |
| Pass counting (tile union, per-output pairs, kblock/baseline) | PASS |
| CSV/log == clean rerun and == independent recompute | PASS |
| Seed sensitivity (5 seeds) | PASS (every seed: grouping s(Δ) exact/cert-tight, s=16 lossy certifies, baseline s=16/s=49 and B=4 fail wide1000/illcond) |
| Alternate K (16/256) | PASS (s(Δ)/Δ=1/B=1 exact; at K=16 s=16 lossy fails 2 rows but is flagged, no false-safe) |
| Adversarial matrices (18 cases) | PASS (exact recompute, sound, s(Δ)/Δ=1/B=1 exact, designed baseline failures) |
| hw-model T_lb bracket / U_pair / W_acc=160 (hw hash e9509b0c) | PASS (extra checks; 13 extra PASS total) |
| Adaptive pruned grouping + coarse-to-fine (module functions) | PASS (extra checks at final hash; 40 configs, 23,159 pairs, 640 outputs, 14 adversarial coarse-to-fine) |
| Adaptive main/coarse/adversarial/seed CSVs (18:37 regenerated, hash 2f826979) | PASS (10 audit checks; 0 false-safe; seeds 900 rows/857 accepted, 0 bound_sound False; samples recomputed with fresh cache) |
| Adaptive seeds cache bug / outputs completeness (18:29 snapshot) | **FAIL in old snapshot; FIXED and re-audited PASS** (see §4; superseded 18:36 tables) |

Verifier final counters (from `docs/fp64_results/round2_verify.log`, 37.4 KB,
written 18:43; simulator hash `9892fdda`, git HEAD `ab593ae`; run 4m54s):

```
=== round-2 verification summary: 87 PASS / 1 FAIL ===
audited outputs: 38768; datasets: sweep-default, sweep-extended, Delta=1 t4 extended,
  adversarial, sweep-default t2, seed=1/2/3/20261229/20261231, K=16, K=256
=== extra verification summary: 13 PASS / 0 FAIL ===   (hw model e9509b0c + adaptive 2f826979)
=== adaptive CSV audit summary: 10 PASS / 0 FAIL ===   (appended; adaptive 2f826979, 18:37 tables)
```

The single FAIL in the main run is the strict `bound ≥ actual` check on the 7
already-rejected illcond_rm / K-block B=2 / s=16 outputs of §3.2 (≤7.2e-17
relative, bound/tol≈7e145; 0 certified-safe violations). Everything else in the
main run, the 13 hw/adaptive function checks and the 10 adaptive CSV-audit checks
passes. The log is reproducible with the two commands above (`--round2 --extra`
then `--adaptive-csv >>`).
