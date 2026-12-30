# OzCore × Gemmini × FireSim/U250：新仓库与 RTL 复现规划

> 状态：规划稿（v0.1）。本阶段只做规划，不实现 RTL、不新建远端仓库、不跑新实验。
> 日期：2026-11-30
> 依据：OzCore（MICRO 2026）论文与 artifact；前期 OzCore RTL 原型；本机 Chipyard/FireSim/U250 与 IC_EDA VM 现状。
> 关联材料：`docs/single-format-executor-area-energy-plan.md`、`docs/analysis-report-single-format-executor.md`、`experiments/`；OzCore artifact 与前期 RTL 位于 `executor-efficiency-study` 工单工作区。

---

## 0. 一页结论

**要做的东西**：新建一个独立代码仓库，按 OzCore 论文/artifact 复现其“全整数”GEMM 数据通路——prealigner、shift-based modulo、CRT 重构、int→FP32、可重构控制；INT8 矩阵乘单元不手写，改用 Chipyard 的 Gemmini 参数化 systolic array；在 IC_EDA VM 做 RTL 仿真与 TSMC 28nm 面积/功耗综合；最后把同一套 RTL 装进 Chipyard SoC，用 FireSim 在 Alveo U250 上以 CPU+协处理器方式跑通测试与应用。

**关键判断**：

1. OzCore artifact **没有 OzCore RTL**，只有 Catapult HLS C++、综合脚本和 Ten-four 基线 RTL。复现 OzCore 必须是“按论文 + HLS 语义重写 RTL”，不是“把现成 RTL 拿来编译”。
2. 单个 OzCore 的面积/功耗基准是论文的 **6.03 mm² / 0.47 W @ 300 MHz, 28nm**（一个 128×128 INT8 阵列 + 前后处理）。`artifact/data/hw/hardware.json` 里的 72.3 mm² 对应 **12 个单核规模的全配置**（约 6.03×12），不是单核；两者不能混用。
3. U250 上 128×128（约 16K MAC）不现实：U250 只有 12,288 个 DSP，即使 2 MAC/DSP 也要占用约 2/3 的 DSP，再叠加 SoC/存储/布线，时序与资源风险极高。FPGA 原型用 **32×32 为目标、16×16 为回退**，128×128 只做 ASIC 综合与 RTL 仿真；所有结果明确标注“缩比”。
4. Gemmini 与 OzCore 的耦合分两级：**I1 松耦合**（CPU 驱动 preprocess → Gemmini 的 s 次模数 GEMM → CRT，三者共享 DRAM）先打通功能与系统；**I2 紧耦合**（硬件 sequencer 直接驱动 Gemmini command queue/scratchpad）只在 I1 测量证明 CPU/DMA 开销不可接受时再做。
5. 现有环境已具备大半：Chipyard 1.12.3 / FireSim 1.20.1 / Gemmini、Vivado 2021.1 + U250、FireSim Linux 启动、IC_EDA VM 的 DC/VCS/TSMC28。真正缺的是：新仓库、Golden model、OzCore 多模数 RTL、Gemmini 集成、面积/功耗与 U250 新 bitstream。

**周期**：按 1 名全职 RTL/系统工程师 + agent 估算，约 **26 周**（含 4 周缓冲）；如果按博士生 50% 投入，约 **9–12 个月**。

**需要人先做的三件事**：在 `zwy522` 下建空仓库并授权 `zwy-agent` 写权限；启动 IC_EDA VM 并确认 DC/VCS/TSMC28 license；确认“主机”是否指 SoC 内的 RISC-V 主机核（本规划默认如此，见 §2.4）。

---

## 1. 背景与现状

### 1.1 OzCore 论文的硬件结构

OzCore 的核心是把 Ozaki Scheme II 的浮点 GEMM 完全改写成整数流水线：浮点输入先做 2 的幂缩放，再按 s 个近 2^8 的互素模数分解成 signed INT8 剩余，送进 INT8 阵列做 s 次模数 GEMM，最后用整数 CRT 重构并转回 FP32。论文的硬件单元如下（§V）：

| 单元 | 作用 | 论文实现要点 | 复现优先级 |
|---|---|---|---|
| Prealigner | 逐行/逐列求缩放指数 µ/ν | 定点整数：指数提取、对齐、平方和、LOD、borrow、移位；全系统共享 | P0 |
| Modulo Unit | 把缩放后的整数分解为 INT8 剩余 | shift-based modulo；Crandall reduction (CRed4) + IMR-20/8、IMR-16/8；LUT 存 `2^λ mod p_i` | P0 |
| INT8 MAC Array | 计算 s 个模数 GEMM | 128×128、K=128、INT32 累加、300 MHz、6-stage、II=1 | 用 Gemmini 替代 |
| CRT Reconstruction | 由 s 个模数积重构整数结果 | 12 个 CRT slot；IMR-32/8、8×8 乘、IMR-16/8、88×8 乘、96-bit 加法树；按 s 重构 | P0 |
| INT2FP | 96-bit 整数转 FP32 | LOD、barrel shift、round-half-away、指数加 `−d+127`、4 类特殊值 | P0 |
| Reconfigurable tree | 支持 s∈{2,3,4,6,12} 的并行 CRT | 12 slot 循环分组；Level-0 固定两两相加，Level-1/2 由 MUX 旁路/继续；输出 MUX 到 6 个 int2fp | P0 |
| Control / top | 流水、模式、slot 分配 | `top_parallel`、path chooser、output selector/aligner；1 个 preprocess + N 个 engine + N 个 postprocess | P1 |

论文的关键数字（用于验收口径）：

- 1 个 OzCore：128×128 INT8 阵列 + 前后处理，**6.03 mm² @ 28nm, 300 MHz**；阵列占 72.1%，前后处理+控制占 27.9%；**0.47 W**；INT8 峰值约 **9.83 TOPS**，**21.0 TOPS/W**。
- s 个 OzCore 并行完成一次浮点 GEMM：s=2 时 2 个核 12.06 mm²；s=3 时 3 个核 18.08 mm²；s=3 可匹配 BF16 困惑度。
- 支持 s∈{2,3,4,6,12}；16-bit 输入模式（BF16/FP16）和 32-bit 输入模式（FP32）；FP32 模式的每元素宽度翻倍，有效吞吐相对 16-bit 模式减半。
- 面积数据来自 28nm FDSOI + Catapult HLS + DC；artifact 只提供 sanitized 面积，不能重跑。Fig 10 的单核面积拆分：INT8 阵列 72.1%、postprocess 19.1%、control 6.9%、preprocess 2.0%。

> 重要口径：论文把 **单个 OzCore** 定义为 1 个 128×128 INT8 阵列 + 专属前后处理（6.03 mm²），系统级用 s 个这样的核并行完成一次浮点 GEMM。我们不假设论文内部“哪个核负责哪个模数”的映射；RTL 复现单元就是这套完整数据通路（prealigner 全系统共享，modulo/CRT/int2fp 与阵列配套）。FPGA 上只有一个 Gemmini 阵列，s 次 pass 时间复用，因此面积只算一份、吞吐按 1/s 折算；ASIC 面积按单核报告，s 并行时乘以 s。

### 1.2 已有 OzCore artifact 与前期 RTL

**Artifact（`reproduction/ozcore/ozcore-artifact`，MICRO 2026 v1.2）**：

- 已做 CPU-only 复现：Table 2/4/5/6、Fig 2/3/5/10–16 脚本跑通；Table 2 与论文差 ≤0.003，Table 5/6 一致。
- 硬件部分：`src/hw/synth/hls/` 是 Catapult HLS C++（preprocess / simd_engine / postprocess / top，约 5.9k 非 TB 行），`ten-four/rtl/` 是开源基线 RTL；**OzCore 本身没有 RTL**。
- 面积口径：`data/hw/hardware.json` 的 72.3 mm² / 5.617 W 对应 12 个单核规模的全配置（约 6.03×12）；单核 6.03 mm² / 0.47 W 来自论文。

**前期 RTL 原型（`executor-efficiency-study` 工作区，未提交到 main）**：

| 原型 | 内容 | 实测/估算 | 局限 |
|---|---|---|---|
| `simd_int8` | K=8、S_MAX=12、96 个 INT8 乘法器 | 19,301 µm² | 单 engine，无权重/psum/握手 |
| `simd_int8_k128` | K=128、1536 MAC | 334,190 µm² | 纯组合，无时钟约束 |
| `top_int8_n2` | 2 列 × 12 lane × K=128 全路径 | 735,954 µm² | 无 CRT/浮点前后处理，未流水 |
| `top_int8_n128` | 128 列 × 12 lane 功能级 | 仅 VCS 5/5 通过 | 196,608 乘法器，无法整体综合 |
| `core_s1` / `stages_s1` | 单模数 pre/post/MAC/psum/aligner 分块 | 单模数 128×128 预算 4.37 mm²（pre-layout） | 无 CTS/布线，不能当 6.03 实测 |
| `slot12_s1` | 12 次 pass 复用 1 个 K=128 列 + 顺序 CRT | 54,145 µm²/slot，×128 ≈ 6.93–7.29 mm² | 顺序 CRT，非论文 12-slot 并行结构 |

**已有的两份接口规范**（同工作区 `docs/ozcore-rtl/`）：

- `preprocess-spec.md`：preprocess 的模块层次、packet 格式、位宽、HLS quirk、参考模型。
- `postprocess-control-spec.md`：postprocess / CRT / top / control 的接口、模数表、slot 规则、int2fp 语义。

这两份规范是后续 RTL 的直接输入；新仓库应原样导入（保留出处），不要重新从 HLS 猜。

**已发现的 artifact HLS 功能问题**（新 RTL 默认按“修正语义”实现，另设 `BITEXACT` 参数做 bug-for-bug 对比）：

1. postprocess 的 denormalization shift 取 `shift[2*si+1]`，但 preprocess 在 lane `i*s..i*s+s-1` 复制 chunk 的 shift；s=3/4/6 时会取错指数。
2. int2fp 的 24-bit normal rounding 加法丢 carry；23-bit subnormal 加法丢 carry；无 sticky。
3. `s` 在 preprocess 是 3 bit（s=12 截断为 4），postprocess 是 4 bit。
4. 随附 TB 基本不检查：postprocess 用独立随机 lane、active_outputs 错；top TB 是 print-only 且 s=12 实际跑成 s=4。SCVerify 只能证明 RTL==HLS，不能证明 HLS 正确。

### 1.3 现有系统与 EDA 环境（本机实测）

**Chipyard / FireSim / U250**（本机已验证环境）：

| 项 | 现状 |
|---|---|
| Chipyard | `dbc082e2`（1.12.3-80，2024-09-20），工作树有少量本地 config 修改 |
| FireSim | `141bff73`（1.20.1-51），conda 环境可用 |
| Gemmini | `25809f78`（v0.1a-457） |
| U250 | PCIe 已枚举，XDMA v2020.2.2，PCIe 8.0 GT/s **x8**，JTAG 可见 |
| 自定义 bitstream | Rocket 单核、60.006 MHz；LUT 8.73%、FF 3.52%、BRAM 5.58%、DSP 0.15% |
| 系统验证 | FireSim `enumeratefpgas`/`infrasetup`/`runworkload` 已跑通；Linux 6.6/Buildroot 启动，`*** PASSED ***` 5.73G cycles |
| 公开 bitstream | `alveo_u250_firesim_gemmini_rocket_singlecore_no_nic`（16×16 LeanGemmini）已列入 hwdb，M0 实测，作为 Gemmini 系统基线 |
| 已知坑 | 宿主需 `screen`；XDMA 每次重载；PCIe x8；FireMarshal br-base 构建需绕过旧镜像 |

**IC_EDA VM**（前期使用记录）：

- CentOS 7.9，VMware NAT；当前未开机。
- Design Compiler O-2018.06-SP1；VCS O-2018.09-SP2；TSMC 28nm HPC+ FF `tcbn28hpcplusbwp40p140ffg0p99v0c_ccs`；无 Catapult。
- 已能做 RTL 综合与 VCS 仿真；面积与论文 FDSOI 不可直接比，需归一化/标注。

### 1.4 差距清单

| 缺口 | 现状 | 本规划对应工作 |
|---|---|---|
| 新仓库 | 未建 | M0 |
| Golden model | 只有 artifact Python 仿真与前期零散向量 | M1 |
| 多模数 preprocess RTL | 只有单模数/缩减原型 | M2 |
| 论文式 12-slot CRT + 可重构树 | 只有顺序共享 CRT 原型 | M2 |
| Gemmini 作为 OzCore INT8 引擎 | 未接 | M2–M3 |
| Chipyard SoC + 驱动 | 未接 | M3 |
| 面积/功耗综合 | 只有零散 block 面积，无功耗 | M4 |
| U250 上的 OzCore bitstream | 只有 Rocket 基线 | M5 |
| 端到端应用与数值验收 | 未做 | M5–M6 |

---

## 2. 目标、范围与口径

### 2.1 目标

1. **结构复现**：用可综合 RTL 实现 OzCore 的 prealigner、shift-based modulo、12-slot CRT、int2fp、可重构树与控制，位精确地复现论文/artifact 的整数语义（修正已知 HLS bug，另设 `BITEXACT` 模式）。
2. **阵列替换**：INT8 矩阵乘用 Chipyard Gemmini 的参数化 systolic array（16×16 / 32×32 / 128×128 配置），不手写 128×128 MAC 阵列。
3. **VM 验证**：在 IC_EDA VM 用 VCS 跑单元/集成仿真，用 DC + TSMC 28nm HPC+ 做面积、时序、功耗（SAIF）评估；全 SoC 的 Verilator/FireSim 在主机/U250 上跑。
4. **系统原型**：在 Chipyard 里组成 Rocket + Gemmini + OzCore 的 SoC；用 FireSim 在 U250 上跑 CPU+协处理器的 GEMM 微基准与一个真实应用层（如 LLaMA 单层/小 GEMM 序列），给出端到端数字。
5. **可复现交付**：新仓库包含 RTL、Golden model、测试、综合脚本、FireSim 配方、文档与结果；所有结论标注口径与局限。

### 2.2 必须 / 应当 / 不做

**必须（M0–M6）**：

- 单 OzCore 数据通路（prealigner + modulo + CRT + int2fp + control）的 RTL 与位精确验证。
- Gemmini INT8 引擎接入：s 次模数 GEMM 的结果与 Golden model 一致。
- Chipyard SoC + bare-metal 驱动；FireSim/U250 上跑通至少一个 GEMM 与一个应用层。
- TSMC 28nm 面积、时序、功耗报告（分块 + 缩放，明确非全芯片）。
- 单核 6.03 mm² / 0.47 W 的对比表（归一化口径）。

**应当**：

- s∈{2,3,4,6,12} 全部支持；16-bit（BF16）与 32-bit（FP32）输入模式；INT8 旁路。
- Linux 驱动与用户态 runtime（可在 bare-metal 之后）。
- 与 Gemmini-only、CPU-only、以及论文数据的对比。
- 一份可复现的 artifact（结果、脚本、日志）。

**不做（本仓库第一版）**：

- 完整复现论文的 fused multi-format 基线（Ten-four/FP16/BF16/FP8 融合阵列）；只在对比表引用论文数字。
- 128×128 阵列的 U250 实机部署（资源不允许）；只做 RTL 仿真与 ASIC 综合。
- x86 主机通过 PCIe 直接驱动 FPGA 的自定义 BAR/DMA（见 §2.4；这是独立可行性线）。
- 生产级 Linux 驱动、虚拟内存/IOMMU、抢占、多进程。
- Catapult HLS 流程复跑（VM 无 Catapult；不把 HLS 面积当验收）。
- LLaMA 全模型 PPL 复现（用合成矩阵 + 单层/小模型做数值与系统验收；全模型 PPL 引用 artifact 已有结果）。

### 2.3 保真度定义

| 维度 | 目标 | 验收 |
|---|---|---|
| 整数数据通路 | 与独立 Golden model **位精确** | 所有测试向量逐位一致；中间 residue/accumulator/CRT 项也比对 |
| FP32 输出 | 与 Golden model 的 int2fp 语义一致 | 逐位一致；与 FP64 参考的误差符合论文趋势 |
| HLS 语义 | 默认“修正语义”；`BITEXACT=1` 时复现 HLS bug | 两种模式各有对照报告 |
| 结构 | 保留 prealigner/modulo/CRT/int2fp/可重构树；阵列换 Gemmini | 结构图与 RTL 模块一一对应 |
| 面积/功耗 | 同工艺、同频率、同边界下可比 | TSMC28 HPC+、300 MHz、分块 + 缩放；标注非 FDSOI |
| 系统 | CPU+协处理器可运行应用 | FireSim/U250 上跑通并记录 cycles/吞吐 |

### 2.4 “主机 / 协处理器”的口径

FireSim 的标准模型是：**U250 上运行的是被模拟的 SoC**，SoC 内有 RISC-V 主机核（Rocket/BOOM）、Gemmini、OzCore、存储层次；应用和驱动跑在这个 RISC-V 主机核上，x86 服务器只负责 FireSim 管理、PCIe 传输和 UART。这个模型下“协同主机跑应用”= RISC-V 主机核通过 RoCC/MMIO/DMA 驱动 OzCore 协处理器。

如果“主机”指 **x86 服务器直接通过 PCIe 驱动 FPGA 上的 OzCore**，那不是 FireSim 的标准用法：需要自定义 PCIe BAR/XDMA 用户队列、地址映射、中断与缓存一致性，绕过 FireSim 的 target 模型。它可作为 Phase 7 的独立可行性研究，**不纳入本规划的关键路径**。

> 本规划默认采用 RISC-V 主机核模型。若需要 x86 主机直连，请在评审时明确指出；这会改变 M3–M5 的接口与验收。

---

## 3. 总体架构

### 3.1 架构图

```
          Chipyard SoC (FireSim target, U250 60 MHz / ASIC 300 MHz)
 ┌─────────────────────────────────────────────────────────────────────────────┐
 │  Rocket/BOOM CPU ── AXI/TL ── L2 / DRAM ── DMA ──┐                          │
 │       │                                          │                          │
 │       │ MMIO / IRQ                               ▼                          │
 │       ▼                                  ┌──────────────────┐                │
 │  OzCore control / driver ───────────────▶│  OzCore front-end │                │
 │       │                                  │  Prealigner       │                │
 │       │                                  │  Modulo / residue │                │
 │       │                                  │  generator        │                │
 │       │                                  └────────┬─────────┘                │
 │       │                                           │ INT8 residues A_i/B_i     │
 │       │                                  ┌────────▼─────────┐                │
 │       └──────────── RoCC / MMIO ────────▶│  Gemmini         │                │
 │                                          │  16×16/32×32     │                │
 │                                          │  INT8 systolic   │                │
 │                                          │  INT32 accum.    │                │
 │                                          └────────┬─────────┘                │
 │                                                   │ INT32 C_i (s passes)      │
 │                                          ┌────────▼─────────┐                │
 │                                          │  CRT + INT2FP     │                │
 │                                          │  12 slots, tree   │                │
 │                                          └────────┬─────────┘                │
 │                                                   │ FP32 C                   │
 │                                          ┌────────▼─────────┐                │
 │                                          │ AXI/DMA + IRQ    │                │
 │                                          └──────────────────┘                │
 └─────────────────────────────────────────────────────────────────────────────┘
```

### 3.2 一次 GEMM 的数据流（I1 松耦合）

以 `C[M,N] = A[M,K] × B[K,N]`、s 个模数、Gemmini 32×32 为例：

1. **Prealigner（共享，一次）**：读 A/B 的指数/尾数，按行/列求 µ/ν；输出 `mu[M]`、`nu[N]`；同时产生每个元素的 λ 或按需重算。
2. **Residue generation（每个 tile）**：对 A/B tile 做 `mh · 2^λ mod p_i`，输出 s 组 signed INT8 `A_i[M,K]`、`B_i[K,N]`；写入 DRAM 的 residue buffer（或共享 scratchpad）。
3. **Gemmini s 次 pass**：CPU 驱动对每个 i 发 Gemmini `mvin A_i/B_i → execute → mvout C_i`；C_i 是 INT32 accumulator。可按 tile 流水，避免同时存 s 份 C。
4. **CRT（每个输出 tile）**：读 s 个 C_i，做 `C_i mod p_i`、`× y_i`、`× P_i`、可重构加法树、mod P；输出 96-bit 整数。
5. **INT2FP**：`f = LOD`、24-bit 舍入、指数 `f − d + 127`（d=µ+ν），写 FP32 C。

I1 的控制流是“CPU 驱动 + 三个硬件端点”，实现简单、易于调试；代价是每个 tile 有多次 kernel launch 和 DRAM 往返。I2 把这些步骤收进一个 OzCore command queue + 硬件 sequencer，CPU 只发一次 descriptor，pre/post 与 Gemmini 之间用 scratchpad/流式接口，减少 DRAM 与 CPU 开销。

### 3.3 Gemmini 的角色与两种耦合

**Gemmini 配置（建议）**：

| 参数 | FPGA 基线 | FPGA 目标 | ASIC 目标 |
|---|---:|---:|---:|
| meshRows × meshColumns | 16×16 | 32×32 | 128×128 |
| inputType | SInt(8) | SInt(8) | SInt(8) |
| accType | SInt(32) | SInt(32) | SInt(32) |
| dataflow | WS | WS/BOTH | WS |
| sp_capacity | 256 KB | 256–512 KB | 按 tile 定 |
| acc_capacity | 64 KB | 64–128 KB | 按 tile 定 |
| tileRows/Columns | 1 | 1 | 1 |
| 频率 | 60 MHz | 60 MHz | 300 MHz |

**I1 松耦合（先做）**：

- Gemmini 保持标准 RoCC 加速器；OzCore 的 pre/post/CRT 作为独立 MMIO+DMA 设备。
- CPU 驱动按 tile 发命令；Gemmini 的 C 库/低层接口负责 `mvin/execute/mvout`（`gemmini_mvin` / `gemmini_loop_ws` 或 `sp_tiled_matmul_ws` / `gemmini_mvout`）。
- 优点：不改 Gemmini 内部，功能风险低；能快速得到端到端数字。
- 缺点：CPU launch、DMA、DRAM 往返；s 次 pass 的中间结果要落 DRAM。

**U250 资源初步预算（待 M0/M3 实测）**：

| 配置 | INT8 MAC | DSP（1 MAC/DSP） | DSP（2 MAC/DSP） | 判断 |
|---|---:|---:|---:|---|
| 当前 Rocket 基线 | 0 | 19（0.15%） | — | 已验证 |
| 16×16 Gemmini | 256 | 256（2.1%） | 128（1.0%） | 余量充足 |
| 32×32 Gemmini | 1,024 | 1,024（8.3%） | 512（4.2%） | 目标；加 SoC/前后处理仍应 <20% |
| 128×128 Gemmini | 16,384 | 16,384（133%） | 8,192（66.7%） | 不现实；只做 ASIC/仿真 |

> Gemmini 配置注意：公开 U250 bitstream 的 LeanGemmini 是 16×16 裁剪配置（`ex_read_from_acc=false`、`ex_write_to_spad=false`、`acc_read_full_width=false`）。如果它不能直接暴露 raw INT32 accumulator / 需要的 `mvin` 路径，M0 的基线仍可用它跑通系统，但 M3 必须换自定义 Gemmini config 并重建 bitstream。

**I2 紧耦合（后做，条件触发）**：

- 自定义 OzCore sequencer 直接产生 Gemmini command queue 的指令，或把 pre/post 接到 Gemmini 的 scratchpad/accumulator 端口。
- 优点：接近论文的“紧流水”，减少 DRAM/CPU 开销。
- 缺点：需要改 Gemmini 或复制其控制逻辑；风险和工期显著增加。
- 触发条件：I1 测量显示 CPU/DMA 开销 > 总周期 30%，或 s=12 时 DRAM 带宽成为瓶颈；否则不做。

### 3.4 参数化

RTL 顶层参数（建议）：

```
parameter int LANES       = 128;   // pre/post 并行 lane 数；FPGA 可 16/32
parameter int K           = 128;   // dot-product 深度
parameter int S_MAX       = 12;    // CRT slot 数
parameter int MOD_UNITS   = 12;    // 并行模数单元数；FPGA 可 4/12
parameter int ACC_BW      = 32;
parameter int OUT_BW      = 32;    // FP32
parameter bit BITEXACT    = 0;     // 0=修正语义, 1=HLS bug-for-bug
```

- FPGA 32×32：`LANES=32`、`MOD_UNITS=4/12`、Gemmini 32×32；pre/post 可以按 32 lane 流式处理，s 次 pass 时间复用。
- ASIC 128×128：`LANES=128`、`MOD_UNITS=12`、Gemmini 128×128；按论文的单核边界综合。
- s 是运行时配置（2/3/4/6/12），不是编译期常量；CRT 树按 S_MAX=12 生成，运行时 MUX。
- 32-bit（FP32）输入模式的具体分解/吞吐实现要在 M1 从 HLS `top` 配置确认；若语义比预期复杂，首版先交付 16-bit（BF16）+ INT8，FP32 顺延到 M3，不影响 M2 的 16-bit 验收。

### 3.5 加速器 ABI（I1）

**MMIO 寄存器（每个端点一份）**：

| 偏移 | 名称 | 说明 |
|---:|---|---|
| 0x00 | `CTRL` | start / reset / irq_en |
| 0x04 | `STATUS` | busy / done / error code |
| 0x08 | `CFG` | s、fmt（BF16/FP32/INT8）、M/N/K、mode |
| 0x10 | `DESC_ADDR` | descriptor 物理地址（64B 对齐） |
| 0x18 | `PERF_CYCLES` | 周期计数 |
| 0x20 | `PERF_STALL` | 等待 DMA/Gemmini 的周期 |
| 0x30 | `IRQ_STATUS` | W1C |

**Descriptor（64B，little-endian）**：

```
u32 op;        // PREPROCESS / GEMM_PASS / CRT / FULL
u32 fmt;       // 0=BF16, 1=FP32, 2=INT8
u32 s;         // 2/3/4/6/12
u32 m, n, k;
u64 a_addr, b_addr, c_addr;
u64 scale_a_addr, scale_b_addr;
u64 residue_a_addr, residue_b_addr;
u64 acc_addr;
u32 flags;     // bypass / bitexact / irq
u32 status;
```

**数据布局**：

- A: `M×K` 行主序；B: `K×N` 行主序；C: `M×N` 行主序。
- Residue: `A_res[i][M][K]`、`B_res[i][K][N]`，INT8；按 i 连续存放，便于 Gemmini `mvin`。
- Accumulator: `C_acc[i][M][N]`，INT32；I1 可只保留当前 tile 的 s 份，CRT 立即消费。
- Scale: `mu[M]`、`nu[N]`，int16；λ 可按需重算，避免存 `M×K` 的 λ。
- 所有地址为**物理地址**；Linux 驱动用 reserved-memory/CMA，不走 IOMMU；bare-metal 直接分配。

**中断/轮询**：I1 用轮询即可；Linux 驱动可加 IRQ。完成顺序：preprocess done → 每个 GEMM pass done → CRT done；用 fence/缓存维护保证可见性。

### 3.6 主机软件栈

| 层 | 内容 | 优先级 |
|---|---|---|
| Bare-metal driver | `ozcore_preprocess()`, `gemmini_pass()`, `ozcore_crt()`, `ozcore_gemm()`；轮询 | P0 |
| Linux driver | char device `/dev/ozcore`；ioctl 提交 descriptor；reserved-memory；`mmap` buffer | P1 |
| Runtime | tile 调度、双缓冲、s 选择、性能计数、数值校验 | P1 |
| 测试 | 单元向量、随机 GEMM、边界/特殊值、端到端 GEMM/LLaMA 层 | P0 |
| 应用 | `gemm_bench`、`llama_layer`（单层/小模型）、结果 CSV | P2 |

**与 Gemmini 的软件接口**：优先用 Gemmini 的低层接口（`gemmini_mvin` / `gemmini_loop_ws` 或 `sp_tiled_matmul_ws` / `gemmini_mvout`）保证 INT8×INT8、无 activation、raw INT32 输出；如果低层 API 不可用，再用 `tiled_matmul` 的 `NO_ACTIVATION` + `output_t` 配置。M1 做一个“Gemmini 接口 spike”，把这条路径和周期开销测清楚。

---

## 4. 新仓库设计

### 4.1 名称、归属、许可

- 建议仓库名：`ozcore-gemmini`（备选 `ozcore-gemmini-u250`）。
- 归属：`zwy522`，先 **private**；把 `zwy-agent` 加为 collaborator（write）。
- 说明：这是独立复现，不是 OzCore 作者官方仓库；README 首段明确“unofficial reproduction”，引用论文 DOI，不冒充作者。
- 许可：本项目代码 **MIT**；第三方（Chipyard/FireSim/Gemmini BSD-3、OzCore artifact MIT、Ten-four Apache-2.0、GEMMul8 MIT）在 `NOTICE`/`third_party/` 保留原许可与版权。
- 不提交：OzCore artifact zip、论文 PDF、NDA 单元库、LLaMA 权重、大 bitstream；用下载脚本 + SHA256 + `.gitignore`。

### 4.2 目录结构

```
ozcore-gemmini/
├─ README.md                 # 一页 quickstart + 状态 + 口径
├─ LICENSE                   # MIT
├─ NOTICE                    # 第三方许可
├─ docs/
│  ├─ plan/                  # 本规划 + 决策记录
│  ├─ architecture/          # OzCore 结构、Gemmini 集成、数据流
│  ├─ interfaces/            # ABI、descriptor、寄存器、tile 格式
│  ├─ verification/          # golden model、测试计划、覆盖率
│  ├─ synthesis/             # DC 流程、面积/功耗口径
│  ├─ firesim/               # U250 构建/运行、workload
│  └─ adr/                   # 架构决策记录
├─ rtl/
│  ├─ ozcore/                # prealigner, modulo, crt, int2fp, control
│  ├─ top/                   # AXI/DMA/IRQ/寄存器
│  └─ legacy/                # 前期 SV 原型（参考，不参与最终构建）
├─ generators/ozcore/        # Chisel glue / Chipyard wrapper（如采用）
├─ configs/                  # Chipyard configs + FireSim target configs
├─ patches/                  # 对 Chipyard/FireSim 的最小 patch
├─ sw/
│  ├─ baremetal/
│  ├─ linux/
│  └─ runtime/
├─ sim/
│  ├─ verilator/             # 主机侧全 SoC 仿真
│  ├─ vcs/                   # VM 侧 block/integration 仿真
│  └─ vectors/               # 生成器 + 小样本
├─ synth/
│  ├─ dc/                    # tcl、lib 路径、run 脚本
│  ├─ power/                 # SAIF、report_power
│  └─ reports/               # 小文本结果（大报告不入库）
├─ fpga/
│  ├─ u250/                  # build recipe、hwdb、bitstream 指针
│  └─ workloads/             # FireMarshal JSON、应用
├─ scripts/                  # bootstrap、fetch-artifact、regen、CI
├─ third_party/              # git submodules（Chipyard 等）
└─ .github/workflows/        # lint/unit/docs CI；重型任务自托管
```

### 4.3 依赖与版本锁定

| 依赖 | 版本/commit | 说明 |
|---|---|---|
| Chipyard | `dbc082e2`（1.12.3-80） | 与已验证环境一致 |
| FireSim | `141bff73`（1.20.1-51） | Chipyard 子模块 |
| Gemmini | `25809f78`（v0.1a-457） | Chipyard 子模块 |
| Vivado | 2021.1 | U250 文档固定版本 |
| Vivado Lab | 2023.1 | JTAG 烧写/调试 |
| Verilator | 5.022 | 主机侧仿真 |
| RISC-V GCC | 13.2.0 | Chipyard conda |
| DC | O-2018.06-SP1 | EDA VM |
| VCS | O-2018.09-SP2 | EDA VM |
| TSMC28 | HPC+ FF `tcbn28hpcplusbwp40p140ffg0p99v0c_ccs` | EDA VM；不入库 |
| Python | 3.10+ | Golden model/脚本 |

**仓库集成方式**：推荐 **submodule + patch**，而不是 fork 整个 Chipyard：

- `third_party/chipyard` 固定到 `dbc082e2`，`git submodule update --init --recursive`。
- `patches/chipyard/*.patch` 只改：`build.sbt` 加入 `generators/ozcore`、Chipyard config、FireSim target config、U250 build recipe。
- `scripts/bootstrap.sh`：幂等应用 patch、把 `generators/ozcore` 链到 Chipyard、检查版本、生成 `env.sh`。
- 如果 patch 冲突频繁，再升级为 fork；但第一版保持上游可追踪。

### 4.4 仓库引导（bootstrap）

建议步骤（M0 执行）：

```bash
# 1. 空仓库（由人创建）
git clone git@github.com:zwy522/ozcore-gemmini.git
cd ozcore-gemmini
git checkout -b main

# 2. 子模块
git submodule add https://github.com/ucb-bar/chipyard.git third_party/chipyard
git -C third_party/chipyard checkout dbc082e2
git -C third_party/chipyard submodule update --init --recursive

# 3. 导入规划/规范/参考 RTL
#    docs/plan, docs/architecture, docs/interfaces, rtl/legacy
# 4. 打 patch，验证 Chipyard 能 elaborate
bash scripts/bootstrap.sh
cd third_party/chipyard && source env.sh && cd sims/verilator
make CONFIG=GemminiRocketConfig -j$(nproc)

# 5. 基线
#    - 公开 U250 Gemmini bitstream 跑 Gemmini test
#    - EDA VM 复跑一个已有 block 的 DC 面积
```

> 网络慢时，可用本机已验证的 Chipyard 工作树做 submodule 的本地 seed（`git submodule add <local-path>` 后把 URL 改回上游），避免重下 39GB；但提交前必须切回固定上游 commit + patch，保证他人可复现。

### 4.5 CI、分支、发布

- **CI（GitHub-hosted，轻量）**：Markdown/link check、Python 单测、`verilator --lint-only`、Scala 编译（缓存依赖）。重型 VCS/DC/FireSim 置为手动或 self-hosted，日志/报告入库。
- **分支**：`main` 保护；功能分支 `feat/...`；agent 分支 `agent/<ticket>`；PR 必须描述口径、测试、风险。
- **发布**：`v0.1-plan`（本规划）、`v0.2-baseline`（环境/黄金模型/Gemmini 基线）、`v0.3-rtl`（单核 RTL）、`v1.0-prototype`（U250 端到端）；bitstream 用 Release asset/local 指针，不入 git。
- **当前 DSH 工单体系**只 watch `zwy522/zwy-dsh-team`；新仓库的 PR 不会自动绑定工单。第一阶段在 `zwy-dsh-team` 交付规划与协调文档；新仓库的代码 PR 需要人工在 GitHub review，或后续把新仓库加入 Source。

### 4.6 数据与合规

- 不提交 NDA 库/报告/工艺文件；DC 脚本用环境变量 `TSMC28_LIB`。
- 不提交论文 PDF、LLaMA 权重、私有 Feishu 内容；只提交合成矩阵与小样本。
- 结果表标注：工艺、库、频率、边界、是否综合/缩放、是否 FPGA。
- 对外发布前检查第三方许可与 export control。

---

## 5. 技术路线与里程碑

### 5.1 两条并行线

- **A 线（RTL/ASIC）**：Golden model → prealigner/modulo/CRT/int2fp → 单核集成 → DC 面积/功耗。
- **B 线（SoC/FPGA）**：Chipyard 基线 → Gemmini 接口 spike → SoC+驱动 → FireSim Verilator → U250 bitstream → 应用。

两条线在 M2/M3 汇合（OzCore RTL 进 SoC），M4/M5 分别产出 ASIC 与 FPGA 结果。

### 5.2 里程碑

> 周数按 T0（仓库创建）起算，1 FTE + agent；可并行处已标。

| 里程碑 | 周 | 交付 | 退出标准 |
|---|---:|---|---|
| **M0 仓库与环境** | T0–T2 | 新仓库、submodule+patch、CI、环境文档；公开 U250 Gemmini bitstream 跑通；EDA VM 复跑一个 block 面积 | Chipyard 能构建 Rocket+Gemmini 基线；U250 Gemmini 测试通过；DC 面积可复现 |
| **M1 黄金模型与规范** | T1–T6 | Python Golden model（整数位精确 + int2fp）；ABI/descriptor/寄存器规范；Gemmini 接口 spike；性能模型 | Golden model 通过 artifact 对照；Gemmini raw INT8 GEMM 与 C 参考一致；tile 周期模型可解释 |
| **M2 RTL 数据通路** | T4–T10 | prealigner、residue generator、CRT（12 slot + 可重构树）、int2fp、control；单元/集成 TB；VCS/Verilator 回归 | s=3/12 位精确；s=2/4/6 至少配置通过；随机/边界/特殊值全过；面积/时序初报 |
| **M3 SoC 与驱动** | T8–T14 | Chipyard config、AXI/DMA wrapper、bare-metal 驱动、Gemmini s-pass 调度；Verilator 全系统 GEMM | 端到端 GEMM 与 Golden 一致；周期/吞吐可测；无 hang |
| **M4 ASIC 综合/功耗** | T10–T16 | DC 分块 + 16×16/32×32 tile + 128×128 缩放；SAIF 功耗；对比表 | 300 MHz 时序/面积/功耗报告；与论文归一化对比；局限写清 |
| **M5 U250 原型** | T14–T22 | 32×32（回退 16×16）bitstream；FireSim workload；应用层；资源/时序/cycles | U250 上 Linux/裸机跑通；应用结果与数值校验；WNS≥0 |
| **M6 评估与交付** | T20–T26 | 评估报告、复现实验、Release、README/artifact | 所有结果可复现；文档完整；已知问题列表 |

**缓冲**：表中已留约 4 周缓冲（M6 的 T20–T26 含收尾与缓冲），合计约 26 周 ≈ 6 个月。若只有 50% 投入，按 9–12 个月估。

### 5.3 关键路径

```
M0 仓库/环境
  └─ M1 Golden/ABI ── M2 RTL 数据通路 ── M3 SoC/驱动 ── M5 U250 ── M6
        │                                   │
        └─ Gemmini spike ───────────────────┘
                          └─ M4 ASIC（可与 M3 并行）
```

关键风险点：M1 的 Gemmini 接口、M2 的 CRT 面积/时序、M5 的 32×32 资源/时序。每个点都设回退（见 §7）。

### 5.4 Go/No-Go

| 门 | 判据 | 不通过的动作 |
|---|---|---|
| G0（M0） | 公开 U250 Gemmini bitstream 能跑；Chipyard 能 elaborate；DC 可用 | 先修环境；不带病进入 RTL |
| G1（M1） | Golden model 与 artifact 对照通过；Gemmini raw INT8 结果正确 | 继续查接口/数据布局；不写上层 RTL |
| G2（M2） | s=3/12 位精确；16×16 tile 面积/时序可接受 | 缩到 16×16/减少 MOD_UNITS；或先做单模数 |
| G3（M3） | 端到端 GEMM 正确，CPU/DMA 开销可量化 | 若开销 >30%，启动 I2 评估；否则继续 |
| G4（M4） | 128×128 缩放面积在论文 2× 内（同工艺归一化） | 如实报告差距；不做“精确复现”声明 |
| G5（M5） | 32×32 资源/时序收敛；否则 16×16 | 缩比；系统结论标注规模 |

---

## 6. 验证与评估方法

### 6.1 Golden model

**目标**：独立于 RTL/HLS 的 Python 参考，覆盖整数与 FP32 语义，用于逐位比对。

**内容**：

1. **算法层**：按论文 Eq. (6)(9)(11)(13)(14) 与 §IV-D 实现：µ/ν、λ、残差、CRT、模 P、int2fp。
2. **位精确整数**：Python `int` 任意精度；显式 mask 到 8/32/96 bit；signed 对称模；Crandall/IMR 的中间值可选复现。
3. **int2fp**：LOD、24-bit round-half-away、指数 `f−d+127`、normal/subnormal/overflow/underflow；与 RTL 相同的分类逻辑。
4. **对照**：
   - 对 artifact 的 `src/emulation` 与 Table/Fig 数据做趋势对照；
   - 对 HLS C++ 的 stage 输出做 bug-for-bug 对照（`BITEXACT`）；
   - 对 FP64 参考算相对 L2 误差，复现 Fig 5/12 的趋势。
5. **测试矩阵**：
   - s ∈ {2,3,4,6,12}；
   - 输入模式：BF16、FP32、INT8；
   - 形状：K=128、M/N=16/32/128；tile 边界；
   - 数据：随机 φ∈{0.1,0.5,1,2,3,4}、全零、±max、次正规、溢出/下溢、NaN/Inf（明确行为）、对抗向量；
   - 每类至少 1k 随机 + 边界集；大样本用固定种子。

**交付**：`sw/golden/`（Python 包）、`tests/vectors/`（生成器 + 小样本）、`docs/verification/golden-model.md`。

### 6.2 测试层级

| 层级 | 对象 | 工具 | 通过标准 |
|---|---|---|---|
| L0 单元 | prealigner、modulo lane、CRT slot、int2fp、tree | VCS/Verilator + Python 向量 | 逐位一致；断言/覆盖率 |
| L1 加速器 | pre→Gemmini→CRT 单 tile | VCS/Verilator + Golden | 逐位一致；s 全档；周期可解释 |
| L2 SoC | Rocket+Gemmini+OzCore | Chipyard Verilator（主机） | bare-metal GEMM 通过；无死锁 |
| L3 FPGA | U250 FireSim | FireSim/UART | Linux/裸机跑通；数值一致；cycles 记录 |
| L4 应用 | GEMM 序列/LLaMA 层 | 驱动 + 应用 | 数值/性能达标；与 CPU/Gemmini-only 对比 |

**断言/覆盖率**：AXI 握手、FIFO 溢出、模数范围、CRT 溢出、int2fp 特殊值、s 配置合法性；功能覆盖率按 s/format/shape/edge 统计。

### 6.3 面积、时序、功耗

**综合口径**：

- 工艺：TSMC 28nm HPC+ FF；频率：300 MHz（3.333 ns）；工具：DC O-2018.06-SP1；`compile_ultra`（最终），早期可用 `compile -map_effort medium`。
- 边界：**单 OzCore**（prealigner + modulo + Gemmini 阵列 + CRT + int2fp + control），不含 SoC/L2/DRAM PHY。
- 分层：leaf（PE、modulo lane、CRT slot、int2fp）→ 16×16/32×32 tile → 128×128 缩放。**不做** 16K MAC 的 monolithic DC（前期已证明不可行）。
- 报告：area、cells、critical path、slack、dynamic/leakage power、能量/MAC。
- 归一化：与论文 6.03 mm² / 0.47 W 对比时，注明 TSMC28 vs FDSOI、缩放 vs 实测、是否含 control；不把 72.3 mm²（12 核）与 6.03（单核）混用。

**功耗**：

- 在 IC_EDA VM 用 VCS 跑代表性 GEMM（s=3、128×128×128 或 16×16 tile）生成 SAIF；DC `report_power`；若 VM 有 PrimeTime/PrimePower，再用其复核。
- 活动率：真实 GEMM 数据 + 默认活动率两套；报告动态/静态；用前期 P0b 的 0.366 pJ/MAC 做 sanity check。
- 明确：post-synthesis estimate，不是布局布线/硅后；不含 DRAM/板级。

### 6.4 FPGA 测量

- **资源/时序**：Vivado utilization + WNS/TNS；目标 60 MHz，WNS≥0；记录 LUT/FF/BRAM/DSP。
- **性能**：FireSim 的 target cycles、wallclock、effective frequency；GEMM 的 cycles/吞吐/利用率；CPU 驱动开销单独计数。
- **数值**：UART 输出结果与 Golden/CPU 对比；误差统计。
- **功耗**：ASIC 功耗为主；U250 板级功耗如能读（外部功率计/传感器）则报告，不能读就明确不报。
- **可复现**：bitstream 的 commit、Vivado 版本、build recipe、workload JSON、UART log 全部记录。

### 6.5 与论文对比口径

| 指标 | 论文（单 OzCore） | 本工作（ASIC 估算） | 本工作（U250 32×32） |
|---|---|---|---|
| 工艺/频率 | 28nm FDSOI / 300 MHz | TSMC28 HPC+ / 300 MHz | 16nm FPGA / 60 MHz |
| 阵列 | 128×128 INT8 | 128×128 Gemmini（缩放） | 32×32 Gemmini |
| 面积 | 6.03 mm² | 分块 + 缩放，标注 | 资源利用率 |
| 功耗 | 0.47 W | SAIF + DC，标注 | 板级（可选） |
| 峰值 | 9.83 TOPS | 9.83 TOPS（名义） | 122.9 GOPS |
| s=3 有效 | 3.28 TOPS | 3.28 TOPS（名义） | 41.0 GOPS |
| 能效 | 21.0 TOPS/W INT8；s=3 7.0 TOPS/W | 估算 | 不直接比 |

> 结论必须区分“同工艺归一化对比”“缩放估算”“FPGA 缩比原型”；不要用 U250 的绝对吞吐去否定/证明论文的 ASIC 结论。

---

## 7. 风险与应对

| # | 风险 | 概率 | 影响 | 应对/触发 |
|---:|---|---|---|---|
| R1 | Gemmini 的 tiling/dataflow 与 OzCore 的 K=128 dot-product 不匹配，数据搬运吃掉收益 | 高 | 高 | I1 先做；M1 建性能模型；若 tile 利用率 <30%，改 tile/数据布局或启动 I2 |
| R2 | U250 32×32 资源/时序不收敛 | 中 | 高 | 16×16 回退；60 MHz；寄存器切片；DSP 打包；G5 判据 |
| R3 | FireSim/Vivado 环境漂移或 bitstream 构建失败 | 中 | 中 | 固定版本；保留已验证 bitstream；先跑公开 Gemmini bitstream；构建失败 >2 天即回退 |
| R4 | EDA VM 未启动/无 license/工具缺失 | 中 | 中 | M0 检查；DC/VCS/TSMC28；缺失则用开源 PDK 做相对比较并标注 |
| R5 | RTL 数值语义与 HLS/论文不一致 | 高 | 高 | 独立 Golden model；位精确回归；`BITEXACT` 对照；边界/特殊值 |
| R6 | CRT 面积/时序超预算 | 中 | 高 | 顺序/共享 CRT 作为 v0；论文式 12-slot 作为 v1；分块综合 |
| R7 | 功耗估算不准 | 高 | 中 | SAIF + 真实 GEMM；pJ/MAC 校准；标注 post-synth；不宣称硅后 |
| R8 | 范围蔓延（全格式/全模型/全芯片） | 高 | 中 | 先 BF16 s=3 + FP32 s=12 + INT8；FP16/FP8 后置；M2 滑动 >2 周即砍 |
| R9 | 新仓库不被工单系统 watch，PR 无法自动绑定 | 中 | 低 | 规划/协调放 `zwy-dsh-team`；新仓库人工 review；后续加 Source |
| R10 | 许可/NDA/隐私 | 低 | 高 | 不入库 NDA 库/权重/论文；NOTICE；发布前检查 |
| R11 | 人力/板卡/VM 不可用 | 中 | 高 | 提前锁定；M0  checklist；关键路径留缓冲 |

---

## 8. 资源、工期与前置条件

### 8.1 人力与技能

- **最小配置（本规划工期按此估算）**：1 名全职 RTL/架构工程师（SV/Chisel、Chipyard/Gemmini、DC/VCS）+ agent。
- **理想配置**：再加 0.5 名系统/FPGA（FireSim、Vivado、Linux 驱动）和 0.5 名软件/数值（Python Golden model、应用），可压缩到 16–20 周。
- Agent 可承担：仓库脚手架、脚本、文档、回归、部分 RTL/测试生成；关键架构决策仍需人确认。

### 8.2 机器与工具

| 资源 | 现状 | 需求 |
|---|---|---|
| 主机 | 64 线程 / 125 GB / 1.4T 可用 | Chipyard 构建、Verilator、FireSim |
| U250 | 已上机，XDMA/JTAG 正常 | M5 独占；注意 x8/散热 |
| Vivado | 2021.1 + license；Lab 2023.1 | bitstream 构建 |
| EDA VM | 未开机；DC/VCS/TSMC28 | M0 启动并验证 |
| 磁盘 | Chipyard 30G + 构建/运行 | 预留 ≥500G；bitstream/报告归档 |
| 网络 | GitHub 偶发超时 | 代理/镜像；固定 commit |

### 8.3 需要人完成的事

1. **建仓库**：在 `zwy522` 下创建空仓库（建议 private `ozcore-gemmini`），并把 `zwy-agent` 加为 collaborator（write）。Agent 无权限在 `zwy522` 下建仓。
2. **启动 EDA VM**：IC_EDA（VMware NAT），确认 DC/VCS/TSMC28 license 可用；或指定替代 VM。
3. **确认“主机”口径**：默认 RISC-V 主机核；若需 x86 主机直连 PCIe，请明确（会改变 M3–M5）。
4. **确认范围**：默认 BF16 s=3 + FP32 s=12 + INT8 先做；FP16/FP8 后置。
5. **（可选）** 把新仓库加入 DSH Source，以便后续工单绑定 PR。

### 8.4 工期估算

| 场景 | 工期 | 说明 |
|---|---:|---|
| 1 FTE + agent，全职 | 22–26 周 | 含 4 周缓冲 |
| 1 FTE，50% 投入 | 9–12 个月 | 博士课题常见节奏 |
| 2 FTE 并行（RTL + 系统） | 16–20 周 | A/B 线真正并行 |

关键路径：M1 Golden/接口 → M2 CRT/preprocess RTL → M3 SoC → M5 U250。ASIC 综合（M4）可与 M3 并行，但依赖 M2 的 RTL 稳定。

---

## 9. 立即执行（Week 1 checklist）

- [ ] 人在 `zwy522` 下建空仓库 `ozcore-gemmini`，加 `zwy-agent` write；或确认其他归属。
- [ ] 启动 IC_EDA VM，确认 DC/VCS/TSMC28；跑一个已有 block 的 DC 面积复现。
- [ ] 用 `scripts/bootstrap.sh` 建仓：submodule（Chipyard/FireSim/Gemmini）、patch、`env.sh`、CI。
- [ ] 导入 `preprocess-spec.md`、`postprocess-control-spec.md`、前期 RTL 原型到 `docs/`/`rtl/legacy/`，标注来源。
- [ ] 跑公开 U250 Gemmini bitstream（16×16 LeanGemmini），记录 Linux 启动与 Gemmini test 结果。
- [ ] 写 Golden model 骨架 + ABI 草案；跑通一个 s=3 的 128×128 参考。
- [ ] 建 issue：M0–M6 的 epic 与验收；把本规划拆成可领取任务。
- [ ] 确认“主机”口径与范围（§8.3）。

---

## 10. 待确认决策（默认值可先执行）

| ID | 决策 | 默认 | 影响 |
|---|---|---|---|
| D1 | 仓库归属/名称/可见性 | `zwy522/ozcore-gemmini`，private | 建仓/权限；不影响技术 |
| D2 | “主机”含义 | SoC 内 RISC-V 主机核 | 改变 M3–M5 接口；x86 直连另立 |
| D3 | 首版格式范围 | BF16 s=3 + FP32 s=12 + INT8 | FP16/FP8 后置 |
| D4 | FPGA 阵列 | 32×32 目标，16×16 回退 | 资源/时序/性能 |
| D5 | 仓库集成 | submodule + patch | 可复现性/维护成本 |
| D6 | RTL 语言 | SV 数据通路 + Chisel glue | 团队技能/集成速度 |
| D7 | 工艺 | TSMC28 HPC+ | 面积/功耗绝对值；不可比 FDSOI |

> 若没有反对，M0 按默认值执行；D2/D3 建议在评审时明确，因为它们影响验收。

---

## 11. 参考

**论文与 artifact**

> 下文的 `reproduction/...`、`docs/ozcore-*`、`experiments/ozcore-rtl/...` 位于 `executor-efficiency-study` 工单工作区，不在本仓库 main。

- J. Park et al., “OzCore: An Ozaki-Scheme-II-Based GEMM Architecture for Unified Integer and Floating-Point Computation,” MICRO 2026. 本地论文库中的 `OzCore_MICRO2026.pdf`；关键节：§IV（算法）、§V（微架构）、§VI（方法）、§VII（评估）。
- OzCore artifact v1.2：`reproduction/ozcore/ozcore-artifact`（`src/hw/synth/hls/`、`data/hw/`、`src/emulation/`）。
- 前期复现报告：`reproduction/ozcore/README.md`、`docs/ozcore-reproduction.md`、`docs/ozcore-tsmc28-substitute.md`。

**前期 RTL 与规范**

- `docs/ozcore-rtl-port-plan.md`：HLS→RTL 评估与分阶段计划（Stage 0–5、已有面积、HLS bug 列表）。
- `docs/ozcore-rtl/preprocess-spec.md`：preprocess 接口/位宽/参考模型。
- `docs/ozcore-rtl/postprocess-control-spec.md`：postprocess/CRT/top/control 规范。
- `experiments/ozcore-rtl/`：simd/top/slot/core 原型与 DC/VCS 结果。

**系统环境**

- FireSim/U250 bring-up 文档：`FPGA-U250-SETUP.md`、`logs/u250-bringup-20261130.md`、`logs/validation-report.md`（位于本机实验目录）。
- FireSim U250 docs：`sims/firesim/docs/Getting-Started-Guides/On-Premises-FPGA-Getting-Started/`。
- Gemmini：`generators/gemmini/`，`GemminiConfigs.scala`（default/lean/32×32 config）。

**既有研究计划**

- `docs/proposal/开题报告-Ozaki-OGE-v1.2.md`：INT8-only / 小矩阵主线。
- `docs/proposal/实验计划-Ozaki-OGE-v1.3.md`（工作区）：双模架构与 FireSim/U250 系统验证；本规划与其 §4.8 对齐，但范围更窄、以 OzCore 复现为先。

---

## 附录 A：仓库骨架命令（M0 参考）

```bash
# 由人执行：建空仓库并授权
# GitHub UI: New repository -> zwy522/ozcore-gemmini (private)
# Settings -> Collaborators -> add zwy-agent (write)

git clone git@github.com:zwy522/ozcore-gemmini.git
cd ozcore-gemmini
git checkout -b main

git submodule add https://github.com/ucb-bar/chipyard.git third_party/chipyard
git -C third_party/chipyard checkout dbc082e2
git -C third_party/chipyard submodule update --init --recursive

mkdir -p docs/{plan,architecture,interfaces,verification,synthesis,firesim,adr} \
         rtl/{ozcore,top,legacy} generators/ozcore configs patches \
         sw/{baremetal,linux,runtime} sim/{verilator,vcs,vectors} \
         synth/{dc,power,reports} fpga/{u250,workloads} scripts
# 导入规范/规划/原型；写 LICENSE/NOTICE/README/.gitignore
git add . && git commit -m "Bootstrap OzCore-Gemmini reproduction repo"
```

## 附录 B：任务 backlog（epic 级）

| Epic | 任务 | 里程碑 |
|---|---|---|
| E1 仓库/环境 | submodule+patch、CI、导入规范、U250 基线、VM 验证 | M0 |
| E2 Golden/模型 | Python 位精确模型、ABI、Gemmini spike、性能模型 | M1 |
| E3 Preprocess RTL | prealigner、modulo lane、LUT、IMR、packet 握手 | M2 |
| E4 CRT/INT2FP RTL | 12 slot、reconfigurable tree、int2fp、mod P | M2 |
| E5 SoC/驱动 | Chipyard config、AXI/DMA、bare-metal/Linux 驱动 | M3 |
| E6 ASIC | DC 分块/tile、SAIF 功耗、对比报告 | M4 |
| E7 FPGA | 32×32 bitstream、FireSim workload、应用 | M5 |
| E8 评估/交付 | 结果表、复现脚本、Release、文档 | M6 |

## 附录 C：验收清单（v1.0）

- [ ] `make CONFIG=OzCoreGemminiRocketConfig` 可复现构建。
- [ ] s∈{2,3,4,6,12} 的 L1/L2 测试位精确通过。
- [ ] BF16 s=3、FP32 s=12、INT8 三条路径的端到端数值报告。
- [ ] TSMC28 面积/时序/功耗报告（分块 + 128×128 缩放，口径清楚）。
- [ ] U250 32×32（或 16×16）bitstream 资源/时序/cycles 报告。
- [ ] 至少一个应用层（LLaMA 单层/小 GEMM 序列）的端到端结果。
- [ ] README 一页可复现；所有脚本/版本/种子固定；已知限制列表。
