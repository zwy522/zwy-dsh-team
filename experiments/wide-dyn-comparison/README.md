# 宽动态 FP64 Ozaki-II：第二轮系统对比模拟与硬件映射（自包含镜像）

本目录是 **ozcore-gemmini PR #23** 的完整自包含镜像（模型 + 结果 + 报告 + 硬件映射），
便于在本仓库直接审阅与复现。主分支/评审在：
<https://github.com/zwy522/ozcore-gemmini/pull/23>（head `agent/wide-dyn-fp64-7ca5ca468077`，
基于 `agent/ozcore-fp64-rtl`，即 FP64 扩展 PR #22 的分支；本目录不含 RTL 改动）。

## 一句话结论

在 K=128、M=N=4、6 个规范用例 + 4 个随机尾数（`*_rm`）用例上系统对比了单尺度 + 更多模数 s
（14…49）、K 分块（B=4…64）、行/列指数区间分组（全局区间与行内排序，Δ=4/5/8/12/16 与
s(Δ)=16/16/17/18/19）与证书驱动的自适应细化/成对裁剪。推荐方法：
**证书驱动的预测式规划（predictive planner）+ 逐输出成对裁剪的指数区间分组 + 自适应 s +
K-block B=1 兜底**。canonical 10 用例总 cost（passes×s/16）：cap19 52.19 / cap32 31.38 /
cap40 29.63，对比均匀最优固定配置 global Δ=96 s=32 的 48、K-block B=1 的 1280；5 个 seed 上
cap19 47.8–58.0、cap32 28.8–42.6、cap40 27.9–34.1（无 B=1 触发）。硬件默认 s_cap=19
（19 planes、160-bit CRT/累加器、W_acc=160 精确），s=32（256-bit）是面积/性能膝点，
s=40（292–304-bit、residue pipe 2.5×）是一般尾数宽数据/hpc 的稳健档。阈值容限用 64-bit
指数超级累加器 `T_lb`（`T_lb ≤ T < 4T_lb`，无需 `|A||B|` GEMM）；宽对齐累加器宽度
`W_acc = P_bits(s)+ceil(log2 K)+guard`（160 bit，不是 2000 bit）。

## 目录

| 路径 | 内容 |
|---|---|
| `sw/fp64/fp64_wide_dyn_round2.py` | 统一引擎：场景、模数扩展（s 至 49）、基线/K 分块/全局区间/行内排序、pair 受限证书、tile/per-output pass 计数、cost；`--extended` 加 `_rm` 用例 |
| `sw/fp64/fp64_wide_dyn_adaptive.py` | 自适应 s、逐输出成对裁剪（前缀 + `U_elem` 尾界）、粗→细 Δ、预测式 vs probe 混合、对抗/种子套件 |
| `sw/fp64/fp64_wide_dyn_hw_model.py` | 位精确硬件模型：CRT/累加器位宽表、`T_lb` 容限、窗口对齐累加器（W∈{96,128,160,192}）、硬件可实现证书、预测式规划、soundness |
| `sw/fp64/wide_dyn_verify.py` | 独立验证（从零 Fraction 参考）：精确重算、证书健全性、pass 计数、容量、Δ=1/B=1、种子、K=16/256、对抗、hw/adaptive 审计 |
| `sw/fp64/fp64_wide_dynamic_study.py`、`ozcore_fp64_ref.py`、`scripts/ozcore_fp64_proto.py` | 初步研究脚本与所依赖的参考模型/原型（为可运行性一并复制；源在 ozcore-gemmini PR #22 与 #23） |
| `docs/fp64_wide_dynamic_round2_report.md` | **主报告**：统一定义、全量对比、自适应/裁剪、两种证书、硬件摘要、验证、局限 |
| `docs/fp64_wide_dynamic_hw_mapping.md` | **硬件映射**：统一 pass 引擎、FTU-G/组尺度表、成对裁剪调度、`T_lb` 容限、宽对齐累加器证明、证书/重算 FSM、RTL 改动清单、验证计划 |
| `docs/fp64_wide_dyn_adaptive_section.md`、`docs/fp64_wide_dyn_verify_section.md` | 报告分节源稿（自适应、独立验证） |
| `docs/fp64_wide_dynamic_solutions.md` | 上一轮初步研究（背景） |
| `docs/fp64_results/round2_*` | 扫描/自适应/硬件模型/验证的 CSV 与日志 |

## 复现（在本目录下）

```bash
cd experiments/wide-dyn-comparison
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4                 # 234 行规范扫描（~9 s）
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 4 --extended      # +4 个 _rm 用例（390 行）
python3 sw/fp64/fp64_wide_dyn_adaptive.py                         # 自适应/裁剪/混合（约数分钟）
python3 sw/fp64/fp64_wide_dyn_hw_model.py > /tmp/round2_hw_model.log   # 硬件模型（~90 s）
python3 sw/fp64/wide_dyn_verify.py --round2 --extra --out /tmp/round2_verify.log
# M=N=2 与初步日志对齐：
python3 sw/fp64/fp64_wide_dyn_round2.py --tile 2 --outdir /tmp/round2_tile2
```

`round2_sweep.csv` / `round2_outputs.csv` 可用默认命令逐字节复现（CSV 为 LF）。
完整验证命令与 PASS/FAIL 表见主报告 §6 与 `docs/fp64_wide_dyn_verify_section.md`。最终验证计数（`round2_verify.log`）：round-2 **87 PASS / 1 FAIL**（唯一 FAIL 为 7 个已拒绝输出的严格 bound≥actual 差 ≤7.2e-17，见上“已知限制”）；extra（hw 模型 T_lb/U_pair/W=160 窗口 + 自适应模块函数）**13 PASS / 0 FAIL**；自适应 CSV 审计 **10 PASS / 0 FAIL**。

## 关键结果（M=N=4，K=128；tol=γ_K·Σ|a_k b_k|；cost=tile passes × s/16）

- **基线 + 更多 s**：normal s=17（1.06）、wide60 s=16（1.00）、cancel s=17（1.06）、
  hpc_lognormal s=40（2.50）；wide1000 在 s=49 仍 7/16 超差（err/tol 4.4e40），illcond 16/16。
  8-bit 互素模数池上限 54 个、P≤2^341.88、headroom ~114 bit，结构上无法覆盖 ~1000 bit 跨度。
- **K 分块**：仅 B=1（128 passes，bound/tol 0.0156）可靠；B=4…64 在 wide1000（9/16）、
  hpc（9/16）、cancel（16/16）上实际误差失败，证书可松到 1e62×tol；初步“B≤4”是 M=N=2 单次抽样。
- **均匀分组**：证书在全部 Δ 上紧（s=16 有损 ≤0.16、s(Δ) 0.0156；0 超差、0 cap_bad），但
  tile 级 passes 在 wide1000 上 Δ=16 达 1251（sorted）/1541（global），hpc 88/112；
  per-output 仅 ~125–128（初步 116 为单输出、M=N=2、raw-bin W=32 口径）。
- **自适应/裁剪（精确证书）**：D16/s16 裁剪 10/10 通过（101 sorted / 132 global passes）；
  D64/s17 仅 2 的幂便宜；D96/s32 global 在 canonical 10/10（24 passes，cost 48）；预测式混合
  canonical 10 用例总 cost cap19 52.19 / cap24 42.38 / cap32 31.38 / cap40 29.63，probe 版
  cap32 46.00；5 个 seed 上 cap19 47.8–58.0、cap32 28.8–42.6、cap40 27.9–34.1，**无 B=1**。
  真实 seed 敏感项只有一般尾数 `_rm` 的粗 Δ：D96/s32 在 seed1 的 wide1000_rm 有 3 输出超差
  （118p）；需 D16/s16–17（20–25p）或 D96/s40（5–7p）；组内无损档
  `(Δ,s)=(16,19),(32,24),(48,28),(64,32),(96,42–44)` 对任意 seed 必过。
- **硬件廉价证书**（`T_lb` + 因式化丢失位 + 窗口，s≤19，canonical seed）：逐例最优 =
  normal/cancel 基线 s=17（1p，1.06）、wide60 s=16（1p，1.00）、wide1000 global Δ=64 s=19
  （15p，17.81）、hpc sorted Δ=48 s=16（6p，6.00）、illcond Δ=16 s=16（2p，2.00）；
  `wide1000_rm` 29p/30.81（global Δ=16 s=17）、`hpc_rm` 27p/30.38（sorted Δ=16 s=18）；
  固定 sorted Δ=16 s=18 在 10/10 通过（最坏 30 passes/33.75）。要保留 D96/s32 的 5-pass
  需把证书做紧（pair 受限丢失位 + 精确 T）。
- **硬件映射**：统一 pass 引擎（baseline/K-block/全局区间/行内排序共用 FTU-G、planes、掩码读、
  CRT/int2fp、宽累加器、证书引擎）；组尺度表（μ/e_hi/n/F/norm）；每输出 kept-pair 前缀 +
  尾部 U；`W_acc` 规则（s≤19→160 bit 精确、s=32→256、s=40→304）；`T_lb` 容限；
  预测式规划（0 丢弃 pass）+ 事后校验 + refine FSM（s↑/Δ↓/无损档/B=1 兜底）；面积/时延估计与
  RTL 改动清单见硬件映射文档。

## 验证与已知边界

- 独立验证：初步日志逐字节复现；默认 234 行/3744 输出、扩展 390 行/6240 输出与从零 Fraction
  参考逐值一致；已认证输出 `bound ≥ 实际误差`（0 false-safe）；Δ=1、K-block B=1 精确；
  5 seed、K=16/256、18 对抗矩阵通过；`T_lb` 夹逼、`U_pair`（58,169 对）、W=160 窗口累加验证；
  hw 模型全量 460 实例/7360 输出/6025 accepted → 0 `bound<err`、0 accepted-over；
  自适应 CSV（main 1090 行/855 accepted、outputs 17,440 行 = Σn_out、seeds 900 行/857 accepted）
  经 verifier 审计 10 PASS/0 FAIL（修复 seed cache bug 后；修复前 seeds 表 252/450 行
  `bound_sound=False`、98+8 行 accepted-over 假安全，相关“seeds 失效→B=1”结论已撤回）。
- 已知限制：K-block B=2 在 `illcond_rm` 有 7/16 个**已拒绝**输出严格 `bound ≥ actual` 差 ≤0.65u
  （RN 余量 `2u|AB|` 在 `|T|≫|AB|` 时不足；不影响任何判定；加 `2u(|AB|+lost)` 可严格）；
  K=16 时 s=16 有损分组在部分 `_rm` 抽样上不认证（s(Δ)/B=1 仍无损）；硬件证书较保守
  （`T_lb` 最多偏小 4× + 因式化丢失位）；全 128×128 tile 的 merge/CRT 与规划器开销为估计；
  **未改 RTL、未综合**；样本为 6+4 场景、K=128、4×4 tile、5 个种子，不是任意输入的形式化证明。
