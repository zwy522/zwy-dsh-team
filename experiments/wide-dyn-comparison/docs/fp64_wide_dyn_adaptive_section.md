# 自适应细化与混合选型（section draft，替换报告 `<!-- ADAPTIVE_SECTION -->` / `<!-- HYBRID_SECTION -->`）

实现：`sw/fp64/fp64_wide_dyn_adaptive.py`（只 import、不修改 round-2 引擎；整数/Fraction 运算）。
结果：`docs/fp64_results/round2_adaptive.csv`、`round2_adaptive_outputs.csv`、`round2_adaptive_coarse_sweep.csv`、`round2_adaptive_seeds.csv`、`round2_adaptive.log`。
口径：`tol = γ_K·Σ|a_ik b_kj|`（K=128，M=N=4，seed 20261230，10 用例 = 6 规范 + 4 `*_rm`）；cost = 所有**已执行** pass 的 `s/16` 之和；`bound<=tol` 才 accept；每个输出都断言 `bound>=实际误差`、每个 pair 断言 `U>=|pair 实际和|`。

## A. 自适应 s 基线（`run_adaptive_s`）

`cap=19/24/32/40/49`：s=16 probe（1 pass）→ 用 `h_need=headroom(K,s)+ceil(log2(max bound/tol))` 查 headroom 表跳到最小满足的 s → 重跑，若仍不过再估再跳；超过 cap 则中止。**probe/失败层都计入 cost**。cap 19/24/32 的 s 轨迹在本 10 用例上相同（hpc 需 40、hpc_rm 需 33，均超 19/24/32）；cap 40 与 49 相同。

| 用例 | s 轨迹 | passes | cost | 结果 | bound/tol |
|---|---|---:|---:|---|---:|
| normal | 16→17 | 2 | 2.06 | accept | 0.228 |
| wide60 | 16 | 1 | 1.00 | accept | 0.0156 |
| wide1000 | 16（abort） | 1 | 1.00 | 不通过 | 1.7e75 |
| cancel | 16→17 | 2 | 2.06 | accept | 0.362 |
| hpc_lognormal | 16→40（仅 cap≥40） | 1/2 | 1.00/3.50 | cap19 中止；cap40 accept | 5.2e24 / 0.0441 |
| illcond | 16（abort） | 1 | 1.00 | 不通过 | 2.6e148 |
| wide60_rm | 16 | 1 | 1.00 | accept | 0.0705 |
| wide1000_rm | 16（abort） | 1 | 1.00 | 不通过 | 2.8e65 |
| hpc_rm | 16→33（仅 cap≥40） | 1/2 | 1.00/3.06 | cap19 中止；cap40 accept | 4.5e17 / 0.0994 |
| illcond_rm | 16（abort） | 1 | 1.00 | 不通过 | 4.2e148 |

结论：自适应 s 单独只覆盖 normal/wide60/cancel/hpc/hpc_rm；wide1000(_rm)/illcond(_rm) 在任何 s≤49 都不通过（headroom 上限 114 bit 覆盖不了 ~1000 bit 跨度），必须分组/回退。probe 使 normal/cancel 比直接选 s=17（1.06）多花 1 pass。

## B. 逐输出成对裁剪（`eval_grouping` / `select_kept`）

对每个输出：按 `(eA_hi+eB_hi)` 降序（或按 `U` 降序）排列 group pair；对前缀 m 计算
`L_p = 2^-μ F_A,p‖B_p‖₁ + 2^-ν F_B,p‖A_p‖₁ + 2^-(μ+ν) F_A,p F_B,p`，
`U_p = Σ_{k∈p} 2^(eA_k+eB_k+2)`（更紧；`U_max=n_p·2^(eA_hi+eB_hi+2)` 为对照），
`bound(m)=Σ_kept(L_p+2u·ab_p)+Σ_tail U_p+2u|AB|+2uΣ_kept L_p+subnormal`。取最小 m 使 `bound<=tol`；执行集 = 各输出 kept pair 的并集（tile 级 pass 数）。可证明（`output=RN_even(Σ_kept T_p)`）：`|out-exact| ≤ lost_kept + tail + u(|AB|_kept+lost_kept)+subnormal`，上式各项分别覆盖；`U_p` 用 `|a|<2^(e+1)` 证明 `U_p≥|pair 和|`。扫描 m=0..n，因此 **m=n 都不过时“多保留对”无效**，只能升 s、降 Δ 或回退。全零点积 `|A||B|=0` 特判 `exact=output=0,bound=0`（否则参考证书的 subnormal 项使 bound>tol=0）。

**表 B-1（passes / bound/tol；“F”=不接受）**

| 用例 | D16 g s16 | D16 s s16 | D24 s s18 | D64 g s17 | D64 s s17 | D64 g s28 | D96 g s32 | D96 s s28 |
|---|---|---|---|---|---|---|---|---|
| normal | 8/0.983 | 8/0.748 | 4/0.529 | 1/0.244 | 1/0.244 | 1/0.031 | 1/0.031 | 1/0.031 |
| wide60 | 1/0.042 | 1/0.042 | 1/0.042 | 1/0.031 | 1/0.031 | 1/0.031 | 1/0.031 | 1/0.031 |
| wide1000 | 20/0.531 | 19/0.531 | 17/0.531 | 9/0.531 | 8/0.531 | 9/0.531 | 5/0.531 | 4/0.531 |
| cancel | 2/0.031 | 2/0.031 | 1/0.052 | 1/0.378 | 1/0.378 | 1/0.031 | 1/0.031 | 1/0.031 |
| hpc_lognormal | 38/0.910 | 26/0.819 | 15/0.818 | 6/0.157 | 4/0.281 | 6/0.157 | 3/0.640 | 3/0.474 |
| illcond | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 |
| wide60_rm | 1/0.050 | 1/0.050 | 1/0.050 | 1/0.038 | 1/0.038 | 1/0.031 | 1/0.031 | 1/0.031 |
| wide1000_rm | 20/0.091 | 20/0.878 | 19/0.791 | 256/F | 213/F | 8/0.044 | 5/0.185 | 95/F |
| hpc_rm | 38/0.484 | 20/0.640 | 12/0.677 | 11/F | 9/F | 4/0.119 | 3/0.079 | 4/F |
| illcond_rm | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 | 2/0.031 |

要点：
- **D16/s16 在 10 用例全部通过**（global 132 pass，sorted 101 pass；bound/tol ≤0.983/0.878）；`*_rm` 的 bound 明显变大（0.48–0.88），仍有 ~10% 余量。
- **D64/s17 只在 2 的幂尾数上成立**：wide1000_rm/hpc_rm 失败（s=18/19 也救不了；D64 需 s=28 才过）。原因：2 的幂元素只要 `e≥-μ` 就精确（本数据 μ≈62，d=63 的对抗对才丢位）；一般尾数在 `d>headroom`（~6–10）就开始丢位，丢位项被 `‖B‖₁` 放大。
- **canonical seed 上一般尾数宽数据的最佳档位是 Δ=96 + s=32**：global D96/s32 在 canonical 的 **10/10** 全部通过，24 passes、cost 48、bound/tol ≤0.64（wide1000_rm 5p/0.185、hpc_rm 3p/0.079、wide1000 5p、hpc 3p）；sorted D96/s32 在 canonical wide1000_rm 上失败（87p）——**global bins 对 `_rm` 更稳**。s=32 是膝点：D96/s24 对 canonical wide1000_rm 已不够；D96/s28 仅 canonical 可用。**seeds 1/2/3/20261231 上 `_rm` 的 D96/s32 在 3/4 个 seed 上失败（8–10/10）、D64/s17 全失败（8/10），需 D16/s16–19、D64/s32 或 D96/s40/44（见种子段）**；因此 D96/s32 是 canonical/2 的幂优化档，D96/s40（sorted，10/10 all seeds，cost 50–55）或 D64/s32 sorted（10/10，58–62）是跨 seed 稳健 coarse 档。
- 均匀可认证最优（canonical 10 用例）：K-block B=1 cost 1280；sorted D16/s16 cost 2713；本裁剪的 global D96/s32 cost 48（24 passes），D64/s28 cost 61.25（35 passes）。**canonical 单配置 10/10 最优是 global Δ=96、s=32**（cost 48），但它不是跨 seed 鲁棒（`_rm` 失败，8–10/10）；**跨 seed 10/10 的固定配置**：sorted **Δ=96、s=40**（canonical cost 55，seeds 50–55）、sorted **Δ=64、s=32**（canonical 62，seeds 58–62）、global Δ=96、s=40（60–65），或 s≤19 的 sorted Δ=16 s=16/17/19（10/10 all seeds，cost 101–118）。因此 **canonical 的 D96/s32 结论不跨 seed 成立；跨 seed 用 D96/s40 或 D64/s32（或 D16/s17–19 若 cap<32）**。
- 对照变体（Δ16 s16）：`U_max`+e_hi 排序（Lead 原型规则）passes 与 `U_elem`+U 排序在 canonical 上略多（如 wide1000 24 vs 20，hpc 42 vs 38），故采用 `U_elem`；`eps`-tail 规则在 10 用例也全部通过，但 kept 不是最小前缀，passes 不低于 prefix 规则（见 CSV）。
- 均匀分组（D16/s16）在 `*_rm` 上的 bound/tol 远高于 2 的幂（0.48–0.88 vs 0.016–0.13），这是 `_rm` 存在的意义。

## C. 粗→细 Δ（`run_coarse_to_fine`，s=16 固定，Δ=64→32→16→8→4，B=1 回退）

每层 pass 都计入；执行下一层前先用标量预评估其 kept pass 数，若累计+下一层 >K=128 则回退 K-block B=1（128 pass）。结果（passes=cost，s=16）：

| 用例 | levels（Δ:passes:结果） | 总 passes | 备注 |
|---|---|---:|---|
| normal | 64:1F → 32:4F → 16:8OK | 13 | 触发细化 |
| wide60 | 64:1OK | 1 | 不触发 |
| wide1000 | 64:9OK | 9 | 不触发（2 的幂） |
| cancel | 64:1F → 32:2OK | 3 | 触发 |
| hpc_lognormal | 64:11F → 32:15OK | 26 | 触发 |
| illcond | 64:2OK | 2 | 不触发 |
| wide60_rm | 64:1OK | 1 | 不触发 |
| wide1000_rm | 64:256F → **B=1**:128OK | 384 | **回退触发**（累计>128） |
| hpc_rm | 64:11F → 32:34F → 16:38OK | 83 | 触发 |
| illcond_rm | 64:2OK | 2 | 不触发 |

结论：6 规范用例中 normal/cancel/hpc 触发细化；wide1000/wide60/illcond 不触发；`*_rm` 中 wide1000_rm 触发 B=1 回退、hpc_rm 到 Δ=16。D64/s16 的“2 的幂免费”让粗层看似便宜，但 `_rm` 与对抗输入必须靠细化/升 s/回退；固定 s=16 的粗→细总 cost（10 用例 595）远差于自适应 s/Δ。

**对抗用例（构造，K=128，M=N=4；`adv_*` 见脚本；所有输出 `bound>=实际误差`、`U>=|pair 和|`，over_tol=0）**
- 2 的幂反相关（A 最大/B 最大错位）d=63：D64/s17、D64/s16 失败（bnd 5.5e11 / 2.8e14，s16 时 kept=0）；**D96/s32 1p 通过**（0.031）、D32/s17 2p、D16/s16 2p 精确、adaptive-s cap40 s31 2p（2.94）。
- 一般尾数反相关 d=95：**D96/s32 1p 失败**（bnd 2e8）；Δ64/s17（2.12）、Δ32/s17、Δ16/s16（2.0）均 2p 精确。
- d=31：D96/s32 1p 通过；D64/s17、D32/s17 失败（bnd 2.15e5）；**D24/s18 sorted 2p 通过**（2.25）、D16/s16 2p；adaptive-s cap40 s22 2p（2.38）。
- d=15：D96/s32 1p 通过；D64/s17（bnd 2.36）、D64/s16、D32/s17、**D16/s16 仍失败**（bnd 52.9）；**D24/s18 sorted 1p 通过**（0.0315）；adaptive-s s18 2p（2.12）。这是“Δ16/s16 也不够”的真实对抗例，靠 1 次更细/更高 s 或 baseline 修复。
- d=7：所有档（含 D64/s17、D16/s16、base s16）1p 通过。
- 跨 bin 消去（`adv_rm_crossbin`，1.3·2^-20×(-2^20) 抵消 1）：D64/s16 失败（10.3）；D64/s17 1p 通过（0.742）；D32/s17、D16/s16 2p 精确；adaptive-s s17 2p。
- 精确 tie / 全等 / 零行零列：1–2p 通过，零输出由 bound=0 特判；`adv_zeros` D96/s32 1p（0.031）、D16/s16 8p（0.997）。
- `adv_multiscale`（hpc-like 随机 + d=7 反相关对）：D64/s17 8p 失败；**D96/s32 1p 通过**（0.037）；D24/s18 sorted 10p（0.962）；D16/s16 19p（0.973）；adaptive-s s27 2p（2.69）。
- C 的 s=16 粗→细在对抗例上收敛：adv_anticorr64 2p、adv_rm_anticorr95 2p、d=31 4p、d=15 5p、adv_rm_crossbin 3p、adv_multiscale 51p；路径见 log“coarse_to_fine”。
## D. 混合选型（`run_hybrid_pre` 预测式 / `run_hybrid_probe` 在线 probe）

**D-1 预测式（推荐，零浪费）**：对候选计划（baseline s∈{16,17,18,19,20,24,28,32,36,40,44,49}≤cap；裁剪分组 D96 s24/28/32/36/40/44、D64 s16/17/19/24/28/32、D48 s18/19/24/28/32、D32 s18/19/24、D24 s18/19、D16 s16/17/19（按需 global/sorted；含 seed 安全无损档）；K-block B=1）在**不执行数据 GEMM** 的前提下由组尺度表/尾界算出证书与 kept pass 数，选 cost 最小的可认证计划，只执行该计划的 kept passes。`passes=cost`（无丢弃）。硬件对应：FTU/组表预计算 bound 与 pass 数（hw §5 的 predictive planner）。

**D-2 在线 probe**：baseline s=16 probe（1 pass，失败丢弃）→ 若 s_est≤cap 跳基线 → 否则按预分析路由到粗分组并逐层重试（失败层 pass 计入）→ B=1。路由（`precheck`/`route_plan`）：`OR(low52)==0`（2 的幂）；指数跨度；`unique_exp_frac>0.4`（wide_like）；n_exp≤4（illcond）；span≤64（normal/wide60）。**seed 安全路由**：pow2 wide→D96/s36（再 s40、D64/s32、D32/s24、D16/s17/19）；general wide→D96/s40（再 D64/s32、D32/s24、D16/s17/19）；hpc-like→先 adaptive-s 基线跳档（s_est≤cap），否则 D64/s32 或 D32/s24；illcond→D16/s16；narrow→baseline probe。

**表 D-1 canonical 10 用例总 cost（predictive / probe）**

| s_cap | predictive | probe/retry | 说明 |
|---:|---:|---:|---|
| 19 | **52.19** | 85.19 | 无 s≥24 档：wide1000_rm D32/s19 17.81、hpc_rm D24/s18 13.50；probe 走 D16/s17 等 |
| 24 | **42.38** | 90.00 | wide1000_rm D48/s24 16.50、hpc_rm D64/s24 6.00、wide1000 D96/s24 7.50；probe 的 cap24 路由反而比 cap19 贵 |
| 32 | **31.38** | 64.50 | wide1000 D96/s28/sorted 7.00、wide1000_rm D96/s32 10.00、hpc_rm base s32 2.00；probe 用 seed-safe 粗档 |
| 40 | **29.63** | 44.44 | 仅 hpc_lognormal 改走 base s40 2.50（相对 cap32 省 1.75）；probe 粗档 D96/s40 |

**表 D-2 predictive, cap=32（canonical seed 的 6 规范 + 4 `_rm`；cap=40 仅 hpc 改 base s40）**

| 用例 | 选中 | passes | cost | bound/tol | err/tol |
|---|---|---:|---:|---:|---:|
| normal | baseline s=17 | 1 | 1.06 | 0.228 | 0.0047 |
| wide60 | baseline s=16 | 1 | 1.00 | 0.0156 | 6e-8 |
| wide1000 | D96/s28/sorted | 4 | 7.00 | 0.531 | 0.125 |
| cancel | baseline s=17 | 1 | 1.06 | 0.362 | 0.346 |
| hpc_lognormal | D64/s17/sorted（cap40：base s40） | 4 | 4.25（2.50） | 0.281（0.044） | 0.062（0.004） |
| illcond | D16/s16/global | 2 | 2.00 | 0.031 | 0 |
| wide60_rm | baseline s=16 | 1 | 1.00 | 0.0705 | 0.00031 |
| wide1000_rm | D96/s32/global | 5 | 10.00 | 0.185 | 0.150 |
| hpc_rm | baseline s=32 | 1 | 2.00 | 0.915 | 0.0061 |
| illcond_rm | D16/s16/global | 2 | 2.00 | 0.031 | 0.0048 |
| **合计** | | **22** | **31.38** | ≤0.915 | 0 over/tol |

cap=19 时 wide1000 改 D64/s17/sorted 8p/8.50、wide1000_rm 改 D32/s19/global 15p/17.81、hpc_rm 改 D24/s18/sorted 12p/13.50、hpc 仍 D64/s17/sorted 4p/4.25，合计 52.19。
probe 的额外代价：每个非 s=16 用例多 1.0 probe（normal/cancel、wide1000、hpc、wide1000_rm、hpc_rm、illcond…），且 seed 安全路由的粗档起步（D96/s36–40）在 canonical 上比 planner 的最便宜档贵：cap40 44.44 vs 29.63、cap32 64.50 vs 31.38、cap24 90.00、cap19 85.19（cap24 的 probe 反而比 cap19 贵，因为其路由被 cap 过滤后落到 pass 更多的档）。probe 仍全认证、无 over_tol。

**与 uniform 对比（10 用例总 cost）**：K-block B=1 = 1280（全认证）；round2 均匀分组最优 sorted D16/s16 = 2713（全认证）；global D16/s16 = 3318；本报告裁剪 global D96/s32 = 48（全认证，无 planner 时的最佳固定配置）；global D64/s28 = 61.25；predictive hybrid cap32 = **31.38**（约为 B=1 的 1/41、sorted D16/s16 的 1/86）；cap40 = 29.63。规范 6 用例：predictive cap32 = 16.38（cap40 = 14.63），B=1 = 768，sorted D16/s16 = 1355。

**种子敏感性与“组内无损”保底档（cache bug 修复后的结论）**：先说明：本节早期版本曾报告 seeds 1/2/3 上所有分组档失效、planner 退化到 B=1（269–520 cost）；该结论是 `_PAIR_CACHE` 仅按 case 名字（不含 seed）缓存、种子循环复用 canonical pairing 造成的假象（独立验证发现）。现已改为按 case uid 缓存并每 seed `clear_cache()`；hybrid 结果也改为由实际 outputs 重新校验 `bound`/`accepted`（校验失败即抛错），不再盲信。修复后的完整重算结果（`round2_adaptive_seeds.csv`、log 末尾 seed totals；**所有 seed 行 `bound_sound=True`、accepted⇒over_tol=0**）：
- **2 的幂 wide/hpc**：seeds 1/2/3/20261231 与 canonical 同量级，没有反相关灾难。seed 1 实测：wide1000 global/sorted D96/s32 = 4p/8.0、3p/6.0（bnd 0.0332）；D64/s17 = 8p/8.5、6p/6.38；D16/s16 = 30p/21p；hpc D64/s17 sorted 3p/3.19、D96/s32 3p/6.0、base s40 2.5。
- **一般尾数 `_rm`**：coarse 档在部分 seed 上失败（这是真实 seed 敏感性，不是 cache 假象）：D96/s32 全局在 canonical/seed3 为 10/10，seed1 为 8/10（wide1000_rm、hpc_rm 失败，bnd ~1e6），seed2/20261231 为 9/10；失败时该 config 仍会先算 100+ pass（cost 256–276）。D64/s17 在**每个** seed 都只有 8/10（两个 `_rm` 失败，cost ~305–308）。**D16/s16 global 在全部 5 个 seed 10/10**（cost 126–138）；sorted D16/s17 全部 10/10（cost 107–118）；D16/s19 sorted 全部 10/10（120–132）。cap≥32 的稳健 coarse 档：**sorted D64/s32 全部 10/10**（cost 58–62）、global D64/s32 全部 10/10（66–72）、sorted D32/s24 全部 10/10（84–88.5）；cap≥40：**global D96/s40 全部 10/10**（cost 60–65）、sorted D96/s40 全部 10/10（50–55）。
- **保底档**：满足 `headroom(K,s)≥Δ−1` 的 `(Δ,s)={(16,19),(32,24),(48,28),(64,32),(96,42–44)}` 组内满 53 bit、pair lost=0，选 m=n 时 `bound≈2u|AB|`，对任意 seed 必过（正常范围数据）；实测 D16/s19、D32/s24、D64/s32 全部 seed 10/10，D96/s40 实测也 10/10（无损档为 s=44）。
- **修正后的 seed 总 cost（10 用例）**：hybrid_pre **cap40 = canonical 29.63 / seed1 30.62 / 其余 seed 27.88–34.12**；**cap19 = canonical 52.19 / seed1 52.56 / 其余 47.81–58.00**；**cap32 = canonical 31.38 / seeds 42.56、38.06、28.81、37.81（28.81–42.56）**（cap32 的 seed 值由 `run_hybrid_pre(cap=32, quick=True)` 单独补算，与 cap40 的 seed 表同候选集；cap19/40 见 seeds CSV）。**D96/s32 单配置** = canonical 10/10、seeds 8–10/10（失败的都是 `_rm`）；**D64/s17** = 所有 seed 8/10。**没有任何 seed 触发 B=1**（10 用例上）；planner 用 D16/s16–19、D64/s32、D96/s40 等替代即可保持认证，seed 总 cost 与 canonical 仅差 ±4。B=1 仅作为对抗/极端输入兜底。
- 结论：**2 的幂 wide/hpc 用 D96/s32（cap≥32）；一般尾数 `_rm` 用 D16/s16–19（s≤19 可）或 D96/s40/44、D64/s32（cap≥32/40）；无损档 D16/s19 / D32/s24 / D64/s32 / D96/s44 保证任意 seed 通过。** 此前“seed 上 D96/s32 全失效、planner 退 B=1”的说法作废。
## 推荐（最有效方法）与硬件要求

**推荐：预测式证书驱动混合（predictive planner）：**
1. 标量预分析（不执行 GEMM）：`emax`、指数直方图/2 的幂检测（`OR` 低 52 bit）、`unique_exp_frac`、`n_exp`；由组尺度表算每个候选 (Δ,s) 的 `F_A/F_B`、范数、`|A||B|`、pair `L_p`/`U_p`、最小前缀 m 与 kept pass 数。
2. 在候选集中选 **cost 最小且 10/10 可认证** 的计划（候选集含 seed 安全无损档）：narrow/medium→baseline s=16/17（1 pass）；illcond-like→D16/s16（2 pass）；2 的幂 wide→D96/s32（cap≥32，canonical wide1000 3–4 pass、seed 同量级）或 D96/s24（canonical 4–5 pass）；一般尾数 wide/hpc→canonical D96/s32（3–5 pass）/D96/s28 sorted；**非 canonical seed 的 `_rm`→D16/s16–19（s≤19 可）或 D96/s40（cap≥40）或 D64/s32（cap≥32）**；hpc→base s40（cap≥40）或 D64/s17 sorted（4 pass，2 的幂数据）。
3. 执行选中计划的 kept pairs（tile 级并集），合并宽对齐累加器，RN-even，证书复检；失败则按 `s↑` / `Δ↓` / 更细 Δ 层（候选预评估已给出下一档）→ 最终 K-block B=1（128 pass 精确）回退。
4. **s 上限取舍**（canonical 10 用例；括号内为 seeds 1/2/3/20261231 的 hybrid_pre 总 cost）：cap19（19 planes、P=159 bit、CRT/宽累加 ~160 bit）canonical 52.19，seeds 47.81–58.00；cap24 42.38；**cap32（32 planes、P=240 bit、hw ~256 bit）canonical 31.38，seeds 28.81–42.56（seed1 42.56；`_rm` 用 D64/s32 或 D16/s16–17）**；cap40（40 planes、P=291 bit、hw ~304 bit）canonical 29.63、seeds 27.88–34.12（cap40 相对 cap32 的额外收益：canonical 仅 hpc 省 1.75；seeds 上 D96/s40 使 `_rm` 保持少 pass）。**建议 cap32 作为面积/性能膝点（canonical）**；跨 seed 时 cap32 的 `_rm` 仍可用 D64/s32（10/10 all seeds）或 D16/s16–17；若只能 s≤19，用 **sorted D16/s16–19（10/10 all seeds，cost 101–118）**，canonical 的 D24/s18 sorted（74 pass，83.25）不保证非 canonical seed 的 `_rm`。
5. 若硬件无法做证书预评估（只能 probe/retry）：使用在线 probe + seed 安全路由（粗档起步用 D96/s36–40，失败依次 D64/s32、D32/s24、D16/s17/19），canonical cap40 总 44.44（含 probe 与失败重试；predictive 为 29.63）；最坏情况由 B=1 兜底（128 pass）。probe 比 predictive 贵 1 pass/用例 + 粗档回退；若面积允许，优先做证书预评估。
6. **固定配置后备（无 planner）**：**canonical** 用 global **Δ=96、s=32**（10/10、24 pass、cost 48、bound/tol ≤0.64）；**跨 seed 鲁棒** 用 sorted **Δ=96、s=40**（10/10 all seeds，canonical cost 55、seeds 50–55）或 sorted **Δ=64、s=32**（10/10 all seeds，58–62）；s≤19 时用 sorted **Δ=16、s=16/17/19**（10/10 all seeds，101–118）；D64/s17 只在 2 的幂数据可用（`_rm`/多 seed 8/10）。
7. **硬件要点（供 hw-mapping）**：global bin `g=(emax-e)//Δ`（tile 级 emax 一次归约；Δ=96 时 1000-bit 跨度 ≤11 bins、全 FP64 范围 ≤22 bins，8-bit 标签足够；Δ=64 ≤16/33 bins）；每行/列每 bin 的 `μ/ν`、`F`、`e_hi`、`n` 组表；每输出 `G_A×G_B` kept 位图（Δ=96 时 ≤~121 bit，Δ=64 ≤289 bit，Δ=16 ≤~4 kbit）或稀疏 kept 列表（≤K）；按 `(eA_hi+eB_hi)`/`U` 排序或阈值扫描 + 尾界求和；分组 pass 调度（掩码/压缩 A/B residues，复用 INT8 阵列/CRT）；宽对齐累加器宽度按 hw 模型（s≤32 约 240–256 bit；s≤19 约 160 bit）；证书引擎（`F_A/F_B`、L1、`|A||B|` 的绝对值和 pass、尾界、`γ_K` 比较；**cost 未计 `|A||B|` 的额外绝对值和 GEMM**，需在硬件预算中单列）；重算 FSM（probe/预评估 → 选计划 → 细化档 → B=1）；`|A||B|` 为 0 的输出旁路（bound=0）。
8. **精确证书 vs 硬件廉价证书（关键风险）**：本节所有结论用**逐对**精确 Fraction 证书（`L_p` 的 `F_A/F_B`、`‖B_p‖₁`、`‖A_p‖₁` 都限制在 pair 的 k 上，且 tol 精确）。hw §4.3 的硬件廉价证书用组级/因子化 lost 项与 2-bit 保守 tol，结果完全不同：**只有 Δ=16 能认证 `_rm`**（sorted Δ=16 s=18 为 10/10，最坏 30 pass / cost 33.75；wide1000_rm s=17 29 pass 30.81、hpc_rm s=18 27 pass 30.38；Δ≥24 的 coarse 档在 `_rm` 上 s≤19 不认证；canonical hybrid 为 1.06/1.00/17.81/1.06/6.00/2.00，其中 hpc 用 sorted Δ=48 s=16 6 pass 6.00，wide1000 用 global Δ=64 s=19 15 pass 17.81）。即：**D96/s32 的 5 pass 级结果依赖逐对精确证书**；若证书引擎只能做组级廉价上界，联合 10 用例的混合总 cost 约 93（canonical 28.93 + _rm 64.19），升级路径是 sorted Δ=16 s=18 固定配置（10/10，最坏 30 pass、单 tile cost 33.75）或逐对证书引擎。硬件映射应按所选证书实现二选一，不能把本节的 exact 结果与组级廉价实现混用。

## 局限

- 2 的幂尾数盲区：`wide60/wide1000/hpc/illcond` 的 q 在 `e≥-μ` 时精确，Δ=64/s=17 的“便宜”只对这类数据成立；一般尾数 `_rm` 在 canonical 可用 D96/s32，但在其他 seed 需要 D16/s16–19 或 D96/s40–44；报告以 canonical 10 用例 + 4 个 seed 都通过为准。
- 证书是**逐实例**的（依赖实际 F_A/F_B、L1、|A||B|），不是最坏输入先验界；`U_p` 为指数上界，对同窗大值错位/强消去仍可能触发细化；最坏回退 B=1 128 pass。
- 成本只计阵列 pass×s/16；未计 `|A||B|` 绝对值和 GEMM、组标签/组表、排序、证书逻辑、宽累加器面积与重算控制；这些在 hw 文档量化。pass 数在 seed 间有波动（如 wide1000_rm D16/s16 22–25p），表中为 canonical 值、seed 范围在 seeds CSV。
- 未覆盖：K≠128、M×N>4、NaN/Inf、subnormal/underflow 结果（当 `γ_K|A||B|` 小于 subnormal ulp 时 bound>tol 无法认证，参考证书的 subnormal 项即如此）、溢出；B=1 仅对 10 用例与对抗用例认证通过。
- 种子敏感性（重要）：canonical 的 D96/s32 是优化档、不跨 seed 鲁棒（`_rm` 在 3/4 个 seed 上失败）；随机 seed 的 `_rm` 需要 D16/s16–19、D64/s32 或 D96/s40–44。候选集必须含这些档；`round2_adaptive_seeds.csv` 给出每 seed 的逐配置与 planner 结果（修复 cache 后：所有行 sound，无人为 B=1 退化）。
- 硬件证书实现决定最终推荐：逐对精确证书 → cap32/40 predictive（canonical 31.4/29.6；seeds cap40 27.9–34.1、cap19 47.8–58.0）；组级廉价证书（hw §4.3）→ sorted Δ=16 s=18 固定配置 10/10，canonical hybrid 28.93、10 用例约 93，或投入逐对证书引擎以取回 D96/s32 的低 pass 数。
- 排序/预评估的硬件延迟未建模；probe 方案比 predictive 多 ~1 pass/用例与失败重试；predictive 需要证书引擎在 GEMM 前可用（预评估）。

复现：`python3 sw/fp64/fp64_wide_dyn_adaptive.py`（约数分钟；`--quick` 更快；`--no-seeds` 跳过种子）。
