# SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC

> **一句话**：`top` 里的 `%Cpu 95% us` 只证明核心未进入 `idle` 线程，却掩盖了流水线近七成槽位卡在后端、其中四成多空等 DRAM 访存（`IPC < 0.80`）、`64 B` 缓存行伪共享让加核反降吞吐（本文 USL 算例在 `44` 核触顶）、深睡眠 `C6` 唤醒与 `AVX-512` 降频制造的百微秒抖动，以及固件 `SMI` 全核劫持带来的毫秒级监控盲区；看懂硬件性能计数器（PMU）与机器检查架构（MCA/EDAC），才能把玄学毛刺还原成确定性的物理瓶颈。
>
> 🎯 **这篇文档解决什么问题**：线上排障常撞见三类反直觉现场——「CPU 升到 `95%`，吞吐却不足压测基线四分之一」、「从 `16` 核扩到 `64` 核大机型后并发 QPS 不升反降」、「监控面板 CPU 与网络水位平缓，核心 RPC 却规律性爆出 `3–10 ms` 尾延迟尖刺或偶发数据校验失败」。内核运行在硅片微架构之上，当瓶颈下沉到超标量乱序流水线、MESI 一致性总线、电源状态机或内存 ECC 纠错回路时，纯软件视角的 `/proc/stat` 与线程栈采样会失效。本篇从单核时钟周期出发，打通从指令退休效率、多级缓存乒乓、超线程与频率毛刺直到硬件亚健康自愈的观测与处置链路。
>
> 使用方式：第 1 章拆解超标量乱序流水线、`IPC/CPI` 算术与 Top-Down 微架构分析法（TMAM）；第 2 章剖析 `L1d` 至跨路 `DRAM` 延迟阶梯、`64 B` 伪共享一致性风暴、通用扩展律（USL）倒退拐点与 `perf c2c` 实战；第 3 章分析 SMT 超线程争抢、`AVX-512` 降频与 `P-State/C-State` 唤醒延迟；第 4 章穿透 DRAM 可纠错错误（CE）触发的 BIOS `SMI` 全核冻结、不可纠错错误（UCE）`hwpoison` 页隔离与静默数据损坏（SDC）；第 5 章复盘三起故障。正在线上排障可直接翻至第 6 章执行 12 项量化 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **`%Cpu` 统计的是「非空闲时间占比」而非「有效指令产出」，高负载必先核对 `IPC` 与 Top-Down 槽位分布**。Linux 内核统计的是非 `idle` 时间，`%usr`/`%sys` 高只说明核心没在跑 `idle` 线程 [[4]](https://www.brendangregg.com/blog/2017-05-09/cpu-utilization-is-wrong.html)；在 `3.2 GHz`、`5-wide` 超标量核心上，健康负载 `IPC=1.25` 可产出 `4.00 GIPS` 吞吐，而指针追逐型服务一旦因末级缓存（LLC）未命中卡在 `80 ns` 主存加载，`%Cpu` 虽达 `95%`，真实退休槽位（`Retiring`）却可跌至 `16%`（`IPC=0.80` 甚至 `< 0.40`）[[2]](https://doi.org/10.1109/ISPASS.2014.6844459)。
- **跨核并发写同一条 `64 B` 缓存行内的独立字段会触发 MESI 乒乓失效，令多核扩展出现「加核反降速」拐点**。缓存一致性以 `64 B` Cache Line 为最小作废粒度 [[6]](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)；按 Gunther 通用扩展律（USL），即便串行争用仅 $`\sigma = 0.02`$、一致性惩罚仅 $`\kappa = 0.0005`$，吞吐也会在 `N_max=44` 核（`15.68x`）见顶，扩至 `64` 核与 `128` 核时反跌回 `14.97x` 与 `10.97x` [[7]](https://doi.org/10.1007/978-3-540-31010-5)。生产定位首选 `perf c2c` 抓远程 `HITM` 并以 `alignas(64)` 隔离写热区 [[8]](https://joemario.github.io/blog/2016/09/01/c2c-blog/)。
- **低延迟服务须防范同物理核 SMT 端口争抢、`AVX-512` 跨档降频与深睡眠 `C6` 的百微秒级唤醒惩罚**。开启超线程时，`50%` 逻辑核利用率已代表物理核趋于满载；偶发执行重型 `512` 位向量指令可迫使核心每档降频数百 MHz（Xeon W-2104 实测每档 `400 MHz`） [[10]](https://travisdowns.github.io/blog/2020/01/17/avxfreq1.html) [[11]](https://blog.cloudflare.com/on-the-dangers-of-intels-frequency-scaling/)；空闲核掉入 `C6` 断电态（`0 V`）后不仅清空私有 `L1/L2` 缓存，单次唤醒还需上百微秒（Linux `intel_idle` 驱动给 Skylake-SP 的 `C6` 退出延迟为 `133 μs`、Sapphire Rapids 为 `290 μs`）[[12]](https://docs.kernel.org/admin-guide/pm/cpuidle.html) [[21]](https://github.com/torvalds/linux/blob/master/drivers/idle/intel_idle.c)。
- **DRAM 单比特纠错（CE）风暴在「固件优先」模式下会拉起 `SMI` 中断，劫持全核进入毫秒级 OS 盲区**。系统管理中断（SMI）直接切入 Ring `-2`（SMM 模式），同步挂起整机所有逻辑核并屏蔽内核时钟与 PMU，令 `top` 与调度追踪完全失明 [[1]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[17]](https://docs.kernel.org/trace/hwlat_detector.html)；无软件诱因的毫秒毛刺必须查 `MSR 0x34`（`MSR_SMI_COUNT`）并联动 `rasdaemon` 定位隐患内存条 [[16]](https://github.com/mchehab/rasdaemon)。
- **并非所有硬件损坏都报 MCE/EDAC，超大规模集群要把「水银核心」（Mercurial Core）静默损坏纳入护栏**。Google 报告每数千台机器约有几颗、Meta 在数十万台机器中检出数百颗会偶发算错指令却零报错的缺陷核心，错误随频率、电压与温度变化，老化可能是成因之一 [[18]](https://doi.org/10.1145/3458336.3465297) [[19]](https://arxiv.org/abs/2102.11245)；关键状态存储须叠加端到端校验（CRC32C / AEAD）与离群节点微架构自检。

本篇将全书四个核心维度锚定到硅片与内核交界处：执行与调度拆解超标量流水线每周期的微操作派发、SMT 双线程端口共享与 `P/C-State` 切换耗时；地址与容量量化 `L1d`（`48 KiB`）、`L2`（`2 MiB`）、`L3`（`64 MiB`）至本地/远端 `DRAM` 的容量边界与 `64 B` 缓存行空间布局；持久化与吞吐揭示重型加密校验指令降频与静默比特翻转对落盘数据完整性的威胁；隔离与护栏建立从物理核绑核、睡眠态锁限到 `EDAC` 预警、`hwpoison` 坏页隔离及缺陷核心下线的纵深防线。

![CPU 利用率只统计非空闲周期，掩盖流水线停顿与固件冻结](assets/01-cpu-cache-hw/fig-01.svg)

| 章节 | 回答的线上问题 | 核心微架构与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 流水线与 Top-Down | 为何 `%Cpu 95% us` 时真实吞吐不到峰值两成？ | 乱序执行、ROB、`IPC/CPI`、TMAM 四子树 | `perf stat -d`、`perf stat --topdown` |
| 第 2 章 · 缓存一致性与伪共享 | 多核扩容为何在 `44` 核后吞吐反降？谁在抢缓存行？ | `L1/L2/L3` 阶梯、MESI、RFO、`HITM`、USL | `perf c2c record / report` |
| 第 3 章 · SMT、降频与睡眠态 | 低负载为何频发百微秒毛刺？混跑为何拖垮主频？ | SMT 姊妹核、`AVX-512` 降频、`intel_pstate`、`C6` | `turbostat`、`cpupower idle-info` |
| 第 4 章 · MCE/EDAC 与静默损坏 | 谁制造了 OS 看不见的毫秒冻结？坏页如何自愈？ | CE/UCE、`SMI`、MCA、`hwpoison`、SDC | `ras-mc-ctl`、`rdmsr 0x34`、`hwlat` |
| 第 5–6 章 · 故障复盘与 Runbook | 疑似微架构退化或硬件毛刺怎样十分钟内定界？ | 四象限分流矩阵 + 12 项量化排障清单 | `mpstat` + `perf` + `rasdaemon` |

## 第 1 章 · 超标量乱序流水线与 Top-Down 微架构瓶颈定界

现代服务器 CPU 核心远非「每周期顺序执行一条指令」的简单状态机。以主频 `3.2 GHz` 的 x86-64 服务器核心（如 Intel Xeon Sapphire Rapids / Emerald Rapids 或 AMD EPYC Genoa）为例，单时钟周期仅 `0.3125 ns`，而一次本地主存（DRAM）随机读取耗时约 `80 ns`——折算成核心时钟足足要空等 `256` 个周期 [[3]](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)。为填平处理器频率与访存延迟间百倍以上的鸿沟，硅片内部构建了庞大的超标量乱序执行（Superscalar Out-of-Order Execution）流水线。

### 1.1 从取指到按序退休：5-wide 超标量乱序执行流水线解剖

把一颗典型的 `5-wide`（每周期最多重命名并分配 `5` 个微操作槽位，新一代微架构可达 `6-wide` 至 `8-wide`）核心切开，一条指令从进入前端到写回架构状态需依次跨越五站：

![超标量乱序流水线经五站推进，后端访存停顿直接拖垮 IPC](assets/01-cpu-cache-hw/fig-02.svg)

1. **取指与译码（Frontend Fetch & Decode）**：分支预测器（BPU）猜测跳转方向，从 `32 KiB`（部分架构 `64 KiB`）的一级指令缓存（`L1i`）拉取指令字节流，经译码器切分为定长微操作（`μop`）。热循环代码可直接命中已译码微操作缓存（DSB / `μop` 缓存，容量 `4K`–`8K` 条），绕开变长 x86 译码瓶颈向后端供货。
2. **寄存器重命名与槽位分配（Rename & Allocate）**：x86-64 虽只暴露 `16` 个通用整数寄存器，但物理寄存器堆（PRF）内藏有两百余个物理寄存器。重命名单元（RAT）在每周期 `5 wide` 窗口内将逻辑寄存器动态映射到空闲物理寄存器，消除「读后写（WAR）」与「写后写（WAW）」假数据依赖，并在重排序缓冲（ROB）及加载/存储缓冲（Load/Store Buffer）中占用槽位。
3. **保留站乱序发射（Reservation Station）**：进入后端（Backend）的微操作在保留站（RS）排队。只要源操作数就绪且目标功能单元空闲，哪怕排在一条正卡在内存读取的旧指令之后，硬件调度器也会将其「乱序抢跑」发射执行，借此掩盖局部访存停顿。
4. **执行端口并行运算（Execution Ports）**：核心配有 `8`–`12` 个并行执行端口，分挂整数 ALU、分支单元、向量乘加（FMA / SIMD）与地址生成/访存单元（AGU / Load / Store）。算术运算仅需 `1–4` 周期，但加载指令一旦穿透三级缓存落向本地 `DRAM`（`80 ns`），依赖其返回值的后续微操作链条只能在保留站原地冻结。
5. **重排序缓冲按序退休（ROB Retirement）**：乱序执行的结果不能乱序提交，否则分支猜错或触发缺页异常（Page Fault）时将无法精确回滚。所有微操作要在容量 `256`–`512` 项的 ROB 中严格按原始程序顺序「退休（Retire）」；若队头加载指令等了 `256` 周期仍未拿到内存数据，即便后续数百条微操作已算完，ROB 也会被迅速塞满并反向堵死前端分配。

### 1.2 IPC、CPI 与单核有效吞吐算术（`tools/arith.py` 复算）

看懂五站流水线，便能戳破 `top` 与 `container_cpu_usage_seconds_total` 的假象：Linux 内核统计 CPU 利用率时，只要逻辑核未执行 `HLT`/`MWAIT` 进入 `idle`，无论该周期退休 `5` 条指令还是因等 `DRAM` 而 `0` 条退休，统统记作 `100%` 非空闲（Unhalted Cycles） [[4]](https://www.brendangregg.com/blog/2017-05-09/cpu-utilization-is-wrong.html)。

衡量核心真实产出的核心指标是 IPC（Instructions Per Cycle，每周期退休指令数）与其倒数 CPI（Cycles Per Instruction）。设有效工作主频为 $`f`$（`GHz`），单周期时长为 $`T_{\text{cycle}}`$（`ns`），每秒有效退休指令吞吐为 $`R_{\text{inst}}`$（`GIPS`，$`10^9`$ 条指令/秒）：

$$
T_{\text{cycle}} = \frac{1}{f}, \qquad \text{CPI} = \frac{1}{\text{IPC}}, \qquad R_{\text{inst}} = f \times \text{IPC}
$$

用配套脚本 `tools/arith.py` 对同一颗 `3.2 GHz` 核心在三类典型负载下的真实吞吐做复算：

```bash
# 状态 A：缓存命中良好的在线 RPC/序列化服务（IPC = 1.25）
$ python3 tools/arith.py pipeline 3.2 1.25
cycle 0.3125 ns, CPI 0.80, throughput 4.00 GIPS

# 状态 B：大哈希表/链表指针追逐，频繁穿透 L3 等 DRAM（IPC = 0.35）
$ python3 tools/arith.py pipeline 3.2 0.35
cycle 0.3125 ns, CPI 2.86, throughput 1.12 GIPS

# 状态 C：紧凑循环密集数值运算（接近超标量理想宽度，IPC = 4.00）
$ python3 tools/arith.py pipeline 3.2 4.00
cycle 0.3125 ns, CPI 0.25, throughput 12.80 GIPS
```

同样跑在 `3.2 GHz`（单周期 `0.3125 ns`）、同样在 `mpstat` 中显示 `%usr` 高达 `95%`，状态 A（`IPC=1.25`，`CPI 0.80`）每秒退休 `4.00 GIPS`，状态 B（`IPC=0.35`，`CPI 2.86`）却仅退休 `1.12 GIPS`，真实算力蒸发 `72%`；对比 `5-wide` 核心理论退休上限 `5.00 IPC`（`16.00 GIPS`），`IPC=0.80` 时退休槽位仅占 `16%`，`IPC=0.35` 时只剩 `7%`。不查 `IPC` 就盲目给状态 B 抠算术指令条数，对缓解访存停顿毫无意义。

### 1.3 Top-Down 微架构分析法（TMAM）L1/L2 判读与 `perf stat` 实战

确认 `IPC` 偏低后，怎样快速定界槽位究竟丢在前端饥饿、分支猜错还是后端访存？Intel 架构师 Ahmad Yasin 在 ISPASS 2014 提出的 Top-Down 微架构分析法（TMAM）将分配阶段总可用槽位数设为统一分母 [[2]](https://doi.org/10.1109/ISPASS.2014.6844459)：

$$
N_{\text{slots}} = W \times \text{CPU\_CLK\_UNHALTED.THREAD}
$$

其中 $`W`$ 为核心分配宽度（Skylake-SP / Cascade Lake 为 `4`，Ice Lake 为 `5`，Golden Cove 核心的 Sapphire Rapids / Emerald Rapids 为 `6`）。每个非空闲周期的槽位完备且互斥地落入 Level-1 四棵子树 [[5]](https://github.com/torvalds/linux/blob/master/tools/perf/Documentation/topdown.txt)：

![TMAM 将流水线槽位拆为四棵子树，95% 繁忙下退休仅占 16%](assets/01-cpu-cache-hw/fig-03.svg)

- **Retiring（有效退休，图中 `16%`）**：微操作走完全程并在 ROB 提交。`5-wide` 核心实测 `IPC = 0.80` 时，单微操作指令对应的 `Retiring` 槽位恰好占 `16%`。
- **Bad Speculation（错误投机，图中 `4%`）**：槽位耗费在分支预测失误（`Branch Mispredicts`）或流水线清刷（`Machine Clears`）路径上，微操作被半途丢弃。
- **Frontend Bound（前端受限，图中 `12%`）**：后端有空位接活，前端取指/译码却供不上微操作。多见于数百 MiB 超大二进制热代码碎片化，冲垮 `32 KiB` `L1i` 与指令 `iTLB`。
- **Backend Bound（后端受限，图中 `68%`）**：前端已备好微操作，但后端因 ROB 或保留站满溢而停发。Level-2 继续将其拆为两支：Memory Bound（访存受限，图中 `56%`）利用停顿周期与行填充缓冲（LFB）饱和度细分为缓存层 `14%` 与 `DRAM` 层 `42%`；Core Bound（核心受限，图中 `12%`）则源于非流水化长延迟指令（如 `IDIV` 除法）或同类指令扎堆争抢特定执行端口。

自 Ice Lake / Sapphire Rapids 与 Linux 5.10+ 起，硬件内置专用寄存器 `MSR_PERF_METRICS`（`0x329`）与 `FIXED_CTR3`（`TOPDOWN.SLOTS`），无需多轮复用 PMU 即可单次零失真读出 Top-Down 分布：

```bash
# 1. 采样 5 秒：核对 cycles、instructions、IPC、分支误判与 LLC 未命中率
$ perf stat -d -p $(pgrep -n kv-engine) -- sleep 5

         47,612.40 msec task-clock                #    9.522 CPUs utilized
       152,359,680,000  cycles                    #    3.200 GHz
       121,887,744,000  instructions              #    0.80  insn per cycle
        24,105,310,000  branches                  #  506.282 M/sec
           192,842,480  branch-misses             #    0.80% of all branches
        38,912,400,000  L1-dcache-loads           #  817.274 M/sec
         3,502,116,000  L1-dcache-load-misses     #    9.00% of all L1-dcache accesses
         1,820,440,000  LLC-loads                 #   38.235 M/sec
           983,037,600  LLC-load-misses           #   54.00% of all LL-cache accesses

# 2. Top-Down 一级槽位定界
$ perf stat --topdown -a -- sleep 5
                 retiring      bad speculation       frontend bound        backend bound
S0-D0-C0    2          16.1%                 3.9%                11.8%                68.2%
```

输出结果闭环印证：`10` 线程吃掉 `9.522` 核（单核繁忙约 `95%`），主频跑满 `3.200 GHz`，但 `IPC` 仅 `0.80`、`LLC-load-misses` 高达 `54.00%` 且 `backend bound` 占 `68.2%`，直接锁定瓶颈在内存局部性或跨 NUMA 访存；若 `frontend bound > 25%` 伴随 `iTLB` 未命中激增，则应启用代码段 `2 MiB` 大页（见 [SYS-03](./03-virtual-memory-oom.md)）或 `BOLT`/`PGO` 热代码重排。

## 第 2 章 · 多级缓存延迟阶梯、MESI 一致性与 64 B 伪共享雪崩

既然线上大半「假性高 CPU」都归结为 `Memory Bound`，就要厘清数据在各级片上 SRAM 缓存与 DRAM 之间搬运的物理代价，尤其是多核并发写触发的缓存一致性乒乓风暴。

### 2.1 从寄存器到跨路 DRAM：跨越两个数量级的延迟阶梯与 MSHR 并发上限

受限于晶体管面积与布线电容，存储容量越大、离运算单元越远，加载延迟呈阶梯跃升 [[6]](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)。现代双路服务器普遍采用「每核私有 `L1/L2` + 同路多核共享非包含式（Non-Inclusive）Mesh 网格 `L3`（LLC）」三级架构：

![从 L1d 私有缓存到跨路 DRAM，访存延迟跨越两个数量级](assets/01-cpu-cache-hw/fig-04.svg)

| 存储层级 | 典型容量口径 | 典型加载延迟 | `3.2 GHz` 折算周期 | 共享范围与微架构特征 |
|---|---|---|---|---|
| 物理寄存器堆 | 数百个寄存器 | `0–0.3 ns` | `0–1` 周期 | 核心流水线内部零延迟寻址 |
| `L1d` 数据缓存 | `32–48 KiB` / 核（如 `48 KiB`） | `~1–1.5 ns`（中位 `1.2 ns`） | `4–5` 周期 | 物理核私有，同核双 SMT 线程共享 |
| `L2` 统一缓存 | `1–2 MiB` / 核（如 `2 MiB`） | `~4–5 ns`（中位 `4.5 ns`） | `14–16` 周期 | 物理核私有，指令与数据统一缓存 |
| `L3` 末级缓存（LLC） | `32–128 MiB` / 路（如 `64 MiB`） | `~12–20 ns`（中位 `16 ns`） | `40–64` 周期 | 同 Socket 多核共享，承接网卡 DDIO |
| 本地 NUMA `DRAM` | 数百 `GiB` / 路 | `~70–90 ns`（典型 `80 ns`） | `约 256 周期` | 经片上内存控制器（IMC）读本地 DIMM |
| 跨路远端 `DRAM` | 远端 Socket 内存 | `~120–160 ns`（典型 `140 ns`） | `约 448 周期` | 跨 UPI / Infinity Fabric 一跳访问（见 [SYS-06](./06-numa-pcie-iommu.md)） |

除单次延迟跨越两个数量级（`1.2 ns` 到 `140 ns`）外，单核可同时在途挂起的未命中访存数还受 LFB（Line Fill Buffer，即 MSHR）限制（通常每核 `10`–`16` 个槽位）。顺序扫描数组时硬件预取器可提前拉取后续缓存行；而随机链表/树指针追逐（`p = p->next`，下一跳地址依赖上一跳返回值，内存级并行度 `MLP = 1`）只能串行硬扛每次 `80 ns` 至 `140 ns`（`约 448 周期`）的停顿。

### 2.2 MESI / MOESI 状态机与 64 B 缓存行伪共享（False Sharing）解剖

多核并发读写共享内存时，硬件依靠 MESI 协议（AMD 等架构引入 Owned 态构成 MOESI，允许脏缓存行直接跨核供给读请求而免于先写回 DRAM）在片上互联网络维护四类状态：

- **Modified（`M`，已修改独占）**：仅本核持有最新脏数据，可读可写，被替换或被他核窥探时负责写回/移交。
- **Exclusive（`E`，干净独占）**：仅本核持有干净副本，随时可在本地静默升为 `M` 态写入，零总线广播。
- **Shared（`S`，干净共享）**：多核共持只读副本；任一核想改写哪怕 `1 B`，也要先向互联目录发出 RFO（Read For Ownership，独占所有权请求），等其余持有者全部作废为 `I` 态并回传确认后才能写入（写缓冲 Store Buffer 用于异步掩盖该广播延迟，也是 `mfence` 内存屏障的硬件成因）。
- **Invalid（`I`，已失效）**：缓存行作废，下次访问等同 Cache Miss。

关键隐患在于一致性标签的最小粒度固定为整条 `64 B` 缓存行（Cache Line）。设想全局监控结构体里紧挨着两个逻辑毫不相干的 `8 B`（`uint64_t`）计数器：`req_ok`（位于行内 `offset 0`）由 `Core 0` 高频自增，`req_err`（位于紧邻 `offset 8`）由 `Core 1` 高频自增：

![同属 64 B 缓存行的独立变量并发写，触发跨核乒乓失效](assets/01-cpu-cache-hw/fig-05.svg)

虽然软件层面两线程各自改不同变量且无需加锁，但因 `offset 0` 与 `offset 8` 落在同一条对齐的 `64 B` 缓存行内，硬件被迫上演拉锯战：`Core 0` 发 `RFO` 夺取独占权并把 `Core 1` 副本置 `Invalid`；数纳秒后 `Core 1` 写 `offset 8` 触发反抢 `RFO`，互联目录窥探到脏行攥在 `Core 0` 手中，产生昂贵的跨核修改态命中（`HITM`，Hit Modified）——`Core 0` 暂停存储提交，耗时约 `50 ns`（跨 Socket 可超 `100 ns`）将整条脏行移交 `Core 1`，紧接着下一轮循环再度互抢。原本 `1.2 ns` 的本地 `L1d` 写入退化为几十纳秒的跨核总线乒乓，这就是伪共享（False Sharing）。

### 2.3 通用扩展律（USL）吞吐倒退拐点算术与 `perf c2c` / `alignas(64)` 根治

为何许多组件在 `8` 核、`16` 核测试机上表现良好，搬上 `64` 核或 `128` 核宿主机后吞吐不升反降？经典 Amdahl 定律只包含串行排队项 $`\sigma`$，吞吐随核数 $`N`$ 单调递增收敛于 $`1/\sigma`$；Neil Gunther 的通用扩展律（USL）则在分母中引入了与核心配对数 $`N(N-1)`$ 成正比的一致性损耗项（系数 $`\kappa`$） [[7]](https://doi.org/10.1007/978-3-540-31010-5)：

$$
C(N) = \frac{N}{1 + \sigma (N - 1) + \kappa N (N - 1)}, \qquad N_{\max} = \left\lfloor \sqrt{\frac{1 - \sigma}{\kappa}} \right\rfloor
$$

只要存在伪共享或全局原子争用（$`\kappa > 0`$），一旦核心数越过拐点 $`N_{\max}`$，分母二次项 $`\kappa N(N-1)`$ 便压倒分子线性增长，吞吐调头倒退。用 `tools/arith.py` 代入串行争用 $`\sigma=0.02`$、一致性系数 $`\kappa=0.0005`$ 复算：

```bash
$ python3 tools/arith.py usl 32 0.02 0.0005
USL capacity 15.12x, retrograde peak N_max=44

$ python3 tools/arith.py usl 44 0.02 0.0005
USL capacity 15.68x, retrograde peak N_max=44

$ python3 tools/arith.py usl 64 0.02 0.0005
USL capacity 14.97x, retrograde peak N_max=44

$ python3 tools/arith.py usl 128 0.02 0.0005
USL capacity 10.97x, retrograde peak N_max=44
```

拉通对比 `N = 1` 至 `128` 核的 Amdahl（$`\kappa=0`$）与 USL（$`\kappa=0.0005`$）加速倍数（纵轴量程 `0`–`40`）：

![伪共享一致性惩罚使多核吞吐在 44 核见顶后随核数倒退](assets/01-cpu-cache-hw/fig-06.svg)

| 并发核心数 `N` | `1` | `8` | `16` | `32` | `44`（拐点） | `64` | `96` | `128` |
|---|---|---|---|---|---|---|---|---|
| Amdahl 仅计争用（$`\kappa=0`$） | `1.0x` | `7.02x` | `12.31x` | `19.75x` | `23.66x` | `28.32x` | `33.1x` | `36.16x` |
| USL 含伪共享开销（$`\kappa=0.0005`$） | `1.0x` | `6.85x` | `11.27x` | `15.12x` | `15.68x` | `14.97x` | `12.87x` | `10.97x` |

`8` 核时两者仅差 `2.4%`（`6.85x` 对 `7.02x`），线下压测极易漏检；到 `32` 核扩展比压至 `15.12x`；在 `N_max=44` 核触顶 `15.68x` 后，`64` 核反跌至 `14.97x`，双路 `128` 核更跌至 `10.97x`——多花八倍算力预算，吞吐反倒不如 `16` 核机型（`11.27x`）。

生产定位伪共享无需盲翻源码，Linux `perf c2c` 借助 Intel PEBS / AMD IBS 硬件精确访存采样，直接抓出触发 `lcl_hitm`（同路跨核）与 `rmt_hitm`（跨 NUMA 路）的物理缓存行地址、行内字节偏移（`Data_Offset`）与函数符号 [[8]](https://joemario.github.io/blog/2016/09/01/c2c-blog/) [[9]](https://man7.org/linux/man-pages/man1/perf-c2c.1.html)：

```bash
$ perf c2c record -F 60000 -a --all-user -- sleep 5
$ perf c2c report --stdio

# Shared Data Cache Line Table
Index    Cacheline      Rmt  Lcl   Tot  Stores
  0   0x55a9c0412080  41.2% 36.8% 39.4%   8420  19310

# Pareto ( Cache Line 0x55a9c0412080 )
  Hitm_Rmt  Hitm_Lcl  Store_Refs  Data_Offset  Symbol                  Node{cpus}
     48.5%     44.1%       14210         0x00  [.] WorkerStats::incOk  0{0,2,4,6}
     51.5%     55.9%       13520         0x08  [.] WorkerStats::incErr 1{32,34,36}
```

单条缓存行 `0x55a9c0412080` 吞掉整机 `39.4%` 的 `HITM`：`0x00`（`offset 0`）由 `Node 0` 调 `incOk` 写，`0x08`（`offset 8`）由 `Node 1` 调 `incErr` 写。根治分两步：（1）字节对齐填充：在 C/C++ 中加 `alignas(64)`（Linux 内核宏 `____cacheline_aligned_in_smp`、Java `@Contended`、Go `cpu.CacheLinePad`；考虑硬件相邻行预取器成对拉取 `128 B`，极端热区可对齐至 `128 B`），并将只读字段与高频写字段分置不同缓存行；（2）消除真共享写：若多核并发 `fetch_add` 同一原子变量，须拆成 Per-CPU / Per-Thread 独占对齐槽位，读侧按需聚合求和，将 $`\kappa`$ 压向 `0`。切忌给普通小对象滥加 `alignas(64)` 以免撑爆 `48 KiB` `L1d`。

## 第 3 章 · SMT 超线程争抢、SIMD 降频冲击与 P/C-State 唤醒毛刺

排除了流水线停顿与伪共享后，第三类常见线上症状是「p50 延迟仅 `300 μs`，p99 / p999 却跳刺到 `2–5 ms`」，根源往往出在同物理核超线程竞争、向量指令跨档降频与空闲睡眠唤醒。

### 3.1 同物理核 SMT 超线程共享硬件结构与尾延迟放大

开启同步多线程（SMT / Hyper-Threading）后，单颗物理核对外暴露两个逻辑核（经 `/sys/devices/system/cpu/cpu0/topology/thread_siblings_list` 可查配对，如 `0,64`），但硅片执行引擎并未翻倍：仅通用寄存器与 APIC 中断状态复制两份；ROB 与 Load/Store Buffer 被静态对半切分或受水线限制；而 `8`–`12` 个执行端口、`48 KiB` `L1d`、`32 KiB` `L1i`、`μop` 缓存、`2 MiB` `L2` 与各级 `TLB` 全由两个姊妹逻辑核实时争抢 [[3]](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)。

这带来两条硬约束：其一，开启 SMT 的节点一旦整机 `%Cpu` 超过 `50%`，物理核心其实已全部分完，继续压载通常会引发同核端口争用与排队陡升；其二，混部环境下（见 [SYS-16](./16-colocation-isolation.md)）若在线 RPC 绑逻辑核 `0`，离线压缩容器落入姊妹核 `64`，离线扫描会瞬间洗空在线任务的 `L1d`/`L2` 热缓存。因此低延迟服务配置 `cpuset` 要成对独占物理核的两个姊妹逻辑核（对应 K8s CPU Manager `full-pcpus-only=true`，见 [SYS-14](./14-k8s-scheduler-numa.md)）；对微秒抖动零容忍的核心交易或共识集群，可用启动参数 `nosmt` 关闭超线程，用约 `15%–30%` 极限吞吐换取确定性单核独占。

### 3.2 `AVX-512` 重指令电压频率档位、降频传染与温度墙节流

受限于单颗服务器 CPU `250–380 W` 的热设计功耗（TDP）与瞬态电流上限（$`I_{\text{ccmax}}`$），硬件按激活核数与指令集功耗等级（License Level）分级限制睿频 [[10]](https://travisdowns.github.io/blog/2020/01/17/avxfreq1.html)。在 Skylake-SP / Cascade Lake 等微架构上，标量与轻量 `AVX2` 跑在最高频档（L0）；一旦执行重型 `AVX-512` 乘加或寄存器宽度转换指令，电源控制单元（PCU）为防欠压翻转，会先在抬升电压的约 `8–20 μs` 内把分发速率限到约 `1/4`，切换频率时核心再停顿约 `8–10 μs`；Travis Downs 在 Xeon W-2104 上测得 L0/L1/L2 三档为 `3.2`/`2.8`/`2.4 GHz`，最后一条重型指令结束后约 `650–680 μs` 才回到高频档。

Cloudflare 公开披露过这一典型陷阱 [[11]](https://blog.cloudflare.com/on-the-dangers-of-intels-frequency-scaling/)：在双路 Xeon Silver 4116 上用 NGINX + OpenSSL 1.1.1dev 测试，全部流量走 `AVX-512` 版 ChaCha20-Poly1305 时，`AVX-512` 只占 `2.5%` CPU 时间，每秒请求数却少了 `10%`；只有 `10%` 流量走 ChaCha 时也少了 `5.5%`，因为降频拖慢了同核其余代码（这是基准测试，Cloudflare 生产环境当时已换用 BoringSSL，未受影响）（Sapphire Rapids 与 Zen 4 虽收敛了单核跨档降频，但整包功耗墙多核联降依然存在）。同时须持续监控 `/sys/devices/system/cpu/cpu*/thermal_throttle/core_throttle_count`，防止散热异常触发 `PROCHOT#` 过热保护将主频摁死在 `800 MHz`。

### 3.3 `intel_pstate` 调频器与深睡眠 `C-State` 百微秒唤醒毛刺

工作态调频 P-State 由内核 `cpufreq`（`intel_pstate` / `amd-pstate`）驱动管理 [[13]](https://docs.kernel.org/admin-guide/pm/intel_pstate.html)：默认 `powersave` 档位下空闲后突发流量抵达时，主频需从 `800 MHz` 谷底爬坡，在线节点应统一设为 `performance`。但更隐蔽的坑在于空闲睡眠态 C-State：即便 `cpufreq` 设为 `performance`，只要核心当前无可运行线程，`cpuidle` 调度器照样会将其送入深度断电休眠。 [[12]](https://docs.kernel.org/admin-guide/pm/cpuidle.html)

![深睡眠 C6 断电可省功耗，但唤醒需上百微秒且清空私有缓存](assets/01-cpu-cache-hw/fig-07.svg)

如上表所示：`C0` 唤醒为 `0 μs`；`C1` 仅停核心时钟，唤醒约 `2 μs` 且缓存完好；`C1E` 降频降压，唤醒约 `10 μs`；而核心空闲数毫秒掉入 `C6` 深度断电态时，硬件要先将 `48 KiB` `L1d` 与 `2 MiB` `L2` 脏行全部刷回 `L3` 并清空私有缓存，再把核心电压切至 `0 V`。当网卡中断唤醒该核时，重新上电稳压加恢复上下文就需空耗上百微秒（`intel_idle` 驱动给 Skylake-SP 的 `C6` 标称退出延迟为 `133 μs`）[[21]](https://github.com/torvalds/linux/blob/master/drivers/idle/intel_idle.c)，醒来还要面对空空如也的冷缓存——这正是半夜低峰期 RPC 尾延迟反超白天高峰期的经典原因。

```bash
# 核查当前各级 C-State 硬件标称退出延迟（μs）与累计进入次数
$ cpupower idle-info
Available idle states: POLL C1 C1E C6
C6:
Latency: 133
Usage: 48291042
```

无需修改 GRUB 参数 `intel_idle.max_cstate=1`（`processor.max_cstate` 只对 `acpi_idle` 生效）重启机器，生产环境可直接通过 Linux PM QoS 接口 `/dev/cpu_dma_latency` 动态限幅：由核心服务守护进程打开该设备文件写入 `32` 位二进制整数 `2`（代表最大容忍唤醒延迟 `2 μs`，放行 `C1`、封禁 `C1E/C6`），进程退出关闭文件描述符后即自动恢复节能策略。

## 第 4 章 · CPU 与内存硬件异常闭环：CE/SMI 冻结、MCE Poison 与静默数据损坏

软件栈调优之外，SRE 要直面硅片物理退化：DRAM 电容漏电、通道接触氧化与纳米晶体管老化。现代服务器依托 RAS 硬件机制与内核 `MCA / EDAC / hwpoison` 构建防线，但错误的固件路由会把硬件纠错变成刺穿延迟 SLO 的暗箭。

### 4.1 从 ECC 单比特纠错到 `SMI` 全核劫持：OS 监控无法发现的毫秒级黑洞

服务器 RDIMM 内存标配 ECC（SECDED 或允许整颗颗粒失效的 Chipkill / SDDC）。内存控制器读出 `64 B` 检出单比特可纠错错误（CE）时，硬件当场纠偏返回正确值，但告警上报在 BIOS 中分两条路径 [[1]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[14]](https://docs.kernel.org/admin-guide/RAS/main.html)：

![单比特纠错风暴诱发固件全核冻结，静默损坏则直接逃逸校验](assets/01-cpu-cache-hw/fig-08.svg)

- **OS 优先路径（OS-First / CMCI）**：CE 累计达阈值时触发轻量本地中断 CMCI，仅打断单个逻辑核几十微秒，由内核 `EDAC` 驱动直读 `IA32_MCi_STATUS` 寄存器记录，业务几乎零感知。
- **固件优先路径（Firmware-First / BIOS SMM）**：不少 OEM 主板默认由 BIOS 先行接管以点亮带外 BMC 面板告警。一旦老化内存条爆发间歇性 CE 风暴 [[20]](https://doi.org/10.1145/1555349.1555372)，芯片组便高频拉起最高特权的 SMI（系统管理中断）——整机所有物理核与逻辑核被硬件同步踢出保护模式，集体切入完全透明于 OS 的 Ring `-2` 系统管理模式（SMM）执行主板固件。在 SMM 慢速串行写 BMC 日志的 `2–15 ms` 期间，内核硬软中断、`perf` 与调度时钟全数停摆；等固件返回内核，时间戳 `TSC` 已瞬移十毫秒，`top` 与语言运行时探针完全看不见任何异常 [[17]](https://docs.kernel.org/trace/hwlat_detector.html)。

定位 `SMI` 黑洞直接读取硬件只读计数器 `MSR_SMI_COUNT`（`0x34`）或开启内核 `hwlat` 硬件延迟追踪器：

```bash
# 1. turbostat 每 5 秒观测整机 SMI 增量与 C6% 驻留率
$ turbostat --show Core,CPU,Avg_MHz,Busy%,Bzy_MHz,PkgTmp,SMI,C6% --interval 5
Core    CPU     Avg_MHz Busy%   Bzy_MHz PkgTmp  SMI     C6%
-       -       1120    35.00   3200    62      142     41.20

# 2. hwlat 抓捕超过 500 μs 的底层固件盗取时间窗
$ echo hwlat > /sys/kernel/tracing/current_tracer
$ echo 500 > /sys/kernel/tracing/tracing_thresh
$ head -n 3 /sys/kernel/tracing/trace
         hwlatd-892 [004] d... 41920.118402: #1 inner/outer(us): 4812/4835 count:1
```

健康服务器的 `SMI` 增量通常低且平稳（BIOS 也会为温度传感器、风扇等事件触发 SMI）；若随毛刺同步持续跳增，须立即核查内存 CE 并评估在 BIOS 切回 `OS-First` 模式。

### 4.2 不可纠错错误（UCE）、Machine Check Architecture 与 `hwpoison` 页隔离

若老化 DIMM 未及时更换，同一编码字发生超越 ECC 能力的多比特翻转即演变为不可纠错错误（UCE），触发 `18` 号机器检查异常 `#MC`，Linux 内核按上下文状态分级处置 [[15]](https://docs.kernel.org/mm/hwpoison.html)：

1. **核心上下文受损（`PCC=1` 或内核态关键内存命中 UCE）**：内核页表或 Slab 元数据已损毁，为防脏数据落盘污染文件系统，立即触发 `Machine Check Panic`（由 `kdump` 留存转储，见 [SYS-09](./09-boot-kpatch-kdump.md)）。
2. **后台巡洗提前发现（SRAO）**：内存控制器巡洗器（Patrol Scrubber）在后台扫出空闲坏页，内核 `mm/memory-failure.c` 的 `memory_failure()` 启动 `hwpoison` 流程：若属干净页缓存则静默丢弃，并将该 `4 KiB` 页帧打上 `PG_hwpoison` 永久黑名单（计入 `/proc/meminfo` 的 `HardwareCorrupted`），业务无感逃生。
3. **用户进程读取踩雷（SRAR）**：用户态 `Load` 指令同步命中坏页，`memory_failure()` 卸载该页全部 PTE 映射、标记 `PG_hwpoison`，随后向该进程精准发送带 `BUS_MCEERR_AR` 标志的 `SIGBUS` 信号——仅终止单个受害进程（或由支持容错的数据库引擎捕获重建），保住整机内核与同机其余容器不陪葬。

生产环境统一使用基于内核 tracepoint 的 `rasdaemon` 取代旧版 `mcelog` 汇总插槽级告警 [[16]](https://github.com/mchehab/rasdaemon)：

```bash
$ ras-mc-ctl --summary
Memory controller events summary:
Corrected on DIMM Label(s): 'CPU0_DIMM_A1' location: 0:0:0 errors: 18429
Uncorrected on DIMM Label(s): 'CPU0_DIMM_A1' location: 0:0:0 errors: 1

$ grep HardwareCorrupted /proc/meminfo
HardwareCorrupted:     4 kB
```

### 4.3 超大规模机群中的静默数据损坏（SDC / Mercurial Cores）防御工程

「CPU 算错数一定会抛 MCE」在百亿晶体管时代已不再成立。2021 年 Google 发表《*Cores That Don't Count*》[[18]](https://doi.org/10.1145/3458336.3465297)、Meta 发表《*Silent Data Corruptions at Scale*》[[19]](https://arxiv.org/abs/2102.11245)，报告了偶发算错指令却零硬件告警的缺陷核心（Mercurial Core，「水银核心」）：Google 估计每数千台机器约有几颗，Meta 在数十万台机器中检出数百颗 CPU。

成因在于：缓存与 DRAM 虽有完整 ECC，但核心内部算术单元（ALU）、向量阵列与 AES 加密通路难以全覆盖校验；当纳米门电路因微瑕疵或电迁移老化，在特定指令序列与频率、电压、温度的组合下发生时序违例，算错的结果会被当作合法值写回带正确 ECC 码的内存与磁盘——全程零 MCE、零 EDAC、零内核报错，形成静默数据损坏（SDC）。防御须靠三道工程护栏：（1）存储与网络协议全程携带应用层端到端校验（CRC32C / xxHash / AEAD Tag）；（2）在节点准入与空闲巡检常态化运行硬件微架构测试集（如 Intel OpenDCDiag / Sandstone、Google SiliFuzz）；（3）按宿主机聚合下游解压/验签/CRC 报错率，锁定离群节点后先写 `0` 到 `/sys/devices/system/cpu/cpu<N>/online` 热下线故障物理核双线程止损，再整机返修（GPU SDC 治理见 [SYS-20](./20-gpu-cluster-sre.md)）。

## 第 5 章 · 三起故障复盘

### 5.1 【示意】案例一：老化内存条 CE 风暴触发固件 `SMI`，引发低延迟集群周期性毫秒毛刺

故障现场：某实时竞价裸金属集群单请求正常耗时 `< 400 μs`、p99 `1.1 ms`。其中一台双路节点每隔数十秒规律性爆出 `5–11 ms` 超时尖刺，但监控面板整机 `%Cpu` 仅 `32%`，零丢包、零 GC，`offcputime` 与调度追踪均未见锁阻塞或软中断异常 [[17]](https://docs.kernel.org/trace/hwlat_detector.html)。

根因与处置：运行 `turbostat --interval 1` 与 `ftrace` 的 `hwlat` 追踪器，当场抓到 `SMI` 计数与毛刺同步跳增，`hwlat` 记录单次约 `6,200 μs` 的停顿；联动 `ras-mc-ctl --summary` 查明 `CPU1` 通道一根 `64 GiB` 内存条处于失效前兆期 [[20]](https://doi.org/10.1145/1555349.1555372)，每分钟产生上万次单比特 CE，而 BIOS 默认 `Firmware-First` 模式反复拉起全局 `SMI` 将 `64` 个逻辑核拖入 SMM 慢写 BMC 日志。排空节点更换隐患 DIMM 并将集群 BIOS 基线统一改为 `OS-First (CMCI)` 后毫秒毛刺清零，同时将 `MSR 0x34` 增量 `> 0` 与单条内存 `24h CE > 1000` 接入自动隔离。

### 5.2 【示意】案例二：高并发统计结构 `64 B` 伪共享导致双路 `64` 核机器吞吐反不如 `16` 核

故障现场：按 `perf c2c` 资料 [[8]](https://joemario.github.io/blog/2016/09/01/c2c-blog/) [[9]](https://man7.org/linux/man-pages/man1/perf-c2c.1.html) 描述的伪共享机制构造：设某高并发内存缓存组件在 `16` 核老机型上稳跑 `110 万 QPS`；迁入双路 `64` 核新机型并将工作线程扩至 `64` 后，吞吐反跌至 `88 万 QPS`，全机 `64` 核 `%usr` 却整齐打满至 `96%`。

根因与处置：`perf stat -d` 显示全机 `IPC` 从 `1.38` 降至 `0.39`，`Backend Bound` 达 `76%`，方向与 USL 的一致性惩罚相符（按 2.3 节参数，`64` 核模型值仍为 `14.97x`、高于 `16` 核的 `11.27x`，本例倒退更陡说明实际 κ 更大）；接续运行 `perf c2c` 抓出榜首单条缓存行独占整机 `78%` 的跨路 `rmt_hitm`——全局统计数组 `uint64_t worker_hits[64]` 把 `8` 个不同线程高频自增的计数器挤在同一条 `64 B` 缓存行内，塞爆双路 UPI 一致性总线。给每个统计槽加上 `alignas(64)` 独占缓存行（仅多耗 `3.5 KiB` 内存）后，远程 `HITM` 归零，`IPC` 回升至 `1.41`，`64` 核吞吐跃升至 `345 万 QPS`（提速 `3.9` 倍）。

### 5.3 【公开事故】案例三：Google 与 Meta 公开披露的「水银核心」（Mercurial Core）静默损坏事故

故障现场：据 HotOS 2021 与 Meta 规模化研究披露 [[18]](https://doi.org/10.1145/3458336.3465297) [[19]](https://arxiv.org/abs/2102.11245)，Google 观察到锁语义被违反、AES 在特定核上确定性算错且自逆（同一核加密再解密得回原文，换核解密得到乱码）、存储系统垃圾回收误删活数据、数据库索引随所在核不同而损坏；Meta 的案例是 Spark 解压流水线里用 Scala `math.pow` 算出的文件大小为 `0`，文件没被解压、在数据库中缺失，而该主机的系统事件日志与内核日志都干净。

根因与处置：Meta 团队发现多线程复现时报错零星出现，改单线程后稳定落在 Core 59：`taskset -c 59` 下 `Int(1.1^53)` 得 `0`（正确值 `156`），`Int(1.1^52)=142` 则正确；随后从 Scala 逐层追到 Java、JIT 生成的汇编，定位出错的指令序列。Meta 用这段复现程序在机群里找出更多同类机器，并把它并入机群检测；Google 的做法是在多个应用的报错集中到少数核时隔离这些核，并指出单独隔离一个核比下线整机更难。

## 第 6 章 · Runbook：CPU 微架构瓶颈与硬件亚健康排障清单

遇到节点 CPU 异常打满、吞吐掉底、无故毫秒毛刺或数据校验报错时，先按下方 CPU 利用率 × `IPC` 四象限矩阵 分流定界，再逐项执行 12 条核查清单：

![结合 CPU 利用率与 IPC 四象限分流，十分钟锁定微架构真凶](assets/01-cpu-cache-hw/fig-09.svg)

- [ ] **1. 核查单核偏斜与实际运行主频**：执行 `mpstat -P ALL 1 5` 与 `turbostat --quiet --show Core,CPU,Avg_MHz,Busy%,Bzy_MHz,PkgTmp --interval 5 -n 1`。判据：排除单核 `100%` 偏斜；活跃核 `Bzy_MHz` 应贴近标称全核睿频，跌至 `800–1200 MHz` 立查第 7 项。
- [ ] **2. 采样硬件 `IPC`、LLC 未命中与分支误判**：执行 `perf stat -d -a -- sleep 5`（或 `-p <PID>`）。判据：健康在线负载常满足 `IPC > 1.0`（紧凑计算 `> 1.25`）；若 `%usr + %sys > 80%` 而 `IPC < 0.80` 且 `LLC-load-misses > 20%`，落入右下访存停顿象限；`branch-misses > 3%` 排查热循环随机分支。
- [ ] **3. 执行 Top-Down（TMAM）四子树槽位定界**：在 Linux 5.10+ 运行 `perf stat --topdown -a -- sleep 5`。判据：`Backend Bound > 40%` 查数据结构局部性、跨 NUMA 访存（见 [SYS-06](./06-numa-pcie-iommu.md)）与伪共享；`Frontend Bound > 25%` 评估代码段 `2 MiB` 大页；`Retiring > 50%` 属真实算力饱和（右上象限），用 `perf record -F 99 -g` 抓火焰图优化热点。
- [ ] **4. 用 `perf c2c` 抓捕 `64 B` 伪共享热点**：执行 `perf c2c record -F 60000 -p <PID> -- sleep 5 && perf c2c report --stdio`。判据：单条缓存行占 `Tot Hitm > 15%` 且存在多核并发写不同 `Data_Offset` 时，用 `alignas(64)` 隔离字段或改为 Per-CPU 分片计数。
- [ ] **5. 审计同物理核 SMT 姊妹线程干扰**：核对 `/sys/devices/system/cpu/cpu*/topology/thread_siblings_list` 与容器 `cpuset.cpus`。判据：开 SMT 节点 `%Cpu > 50%` 视为物理核满载线；延迟敏感服务绑核须成对独占同物理核双线程，极端低延迟场景评估 `nosmt`。
- [ ] **6. 排查 `AVX-512` 跨档降频传染**：结合 `turbostat` 主频跌落与 `perf stat -e core_power.lvl2_turbo_license -a -- sleep 5`。判据：若偶发 `512` 位指令致全核降频 `300–600 MHz`，用 `perf record` 定位符号并在编译期加 `-mno-avx512f` 或 `-mprefer-vector-width=256` 限幅至 `AVX2`。
- [ ] **7. 校验 `cpufreq` 调频器与温度墙节流计数**：执行 `cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor | uniq -c` 与 `grep . /sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count`。判据：在线节点统一设 `performance`；`throttle_count` 增量必须为 `0`，大于 `0` 立即检修散热与风道。
- [ ] **8. 封堵深睡眠 `C6` 的百微秒级唤醒毛刺**：对低负载时段（`CPU < 50%`，左上象限）尾延迟升高节点，用 `cpupower idle-info` 与 `turbostat` 查 `C6%`。判据：`C6% > 10%` 的低延迟节点，由守护进程长持 `/dev/cpu_dma_latency` 写入阈值 `2`（锁唤醒延迟 `≤ 2 μs`）或配 `intel_idle.max_cstate=1`（`acpi_idle` 驱动的机器用 `processor.max_cstate=1`）。
- [ ] **9. 侦测 BIOS 固件 `SMI` 全核冻结盲区**：间隔 `10` 秒查 `turbostat` 的 `SMI` 列（或 `rdmsr -a 0x34`）及 `hwlat` 追踪器。判据：运行期 `SMI` 增量应低且平稳（BIOS 也会为温度、风扇等事件触发 SMI）；若持续跳增或与毛刺同步，立即查内存 CE 风暴，并将 BIOS RAS 切为 `OS-First`。
- [ ] **10. 审计 `EDAC / rasdaemon` 内存可纠错错误（CE）速率**：执行 `ras-mc-ctl --summary`。判据：单根 DIMM `24` 小时新增 `CE > 1000` 次或呈加速趋势，主动排空节点预约更换该槽位内存条。
- [ ] **11. 检查 `hwpoison` 隔离坏页与 UCE 残留**：检查 `grep HardwareCorrupted /proc/meminfo` 与 `dmesg -T | grep -iE 'mce|hardware error|memory failure'`。判据：凡 `HardwareCorrupted > 0 kB` 或出现 `Uncorrected` 记录，即使内核靠 `SIGBUS` 未宕机，也必须立即 `cordon` 摘除节点报修。
- [ ] **12. 筛查「水银核心」（Mercurial Core）静默损坏**：对零 MCE 告警却重复产出脏压缩包/坏密文/CRC 错误的离群宿主机，排空业务后运行 `OpenDCDiag (sandstone)` 逐核自检。判据：锁定缺陷物理核后，紧急止损可写 `0` 到 `/sys/devices/system/cpu/cpu<X>/online` 下线该物理核双线程，随后整机换 U。

## 延伸阅读

- 📎 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：当 `IPC` 正常且硬件无异常，拆解运行队列（Runqueue）排队、CFS/EEVDF 抢占延迟与不可中断 `D` 状态卡死（对应四象限分流中的调度排队分支）。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：当 Top-Down 指向 `dTLB / iTLB Bound` 时，四级/五级页表遍历开销与 `2 MiB / 1 GiB` 大页加速。
- 📎 [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：从原子指令缓存行争用延伸到内核排队自旋锁（`qspinlock`）、Futex 睡眠阻塞与 eBPF 追踪。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：展开跨 Socket UPI / Infinity Fabric 拓扑、`80 ns` 本地与 `140 ns` 远端访存的带宽治理。
- 📎 [SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md)：用 Intel RDT（CAT / MBA）在硬件层为在线核心服务划定专属 `L3` 缓存路数与内存带宽护栏。
- 📎 [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：将 CPU 侧 ECC、功耗降频与 SDC 静默损坏闭环横向扩展至万卡 GPU 集群。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总单核流水线 `IPC/GIPS`、Amdahl 定律与通用扩展律（USL）公式及复算脚本。

## 参考文献

[1] Intel Corporation. Intel 64 and IA-32 Architectures Software Developer's Manual, Volume 3 (3A–3D): System Programming Guide (PMU, MCA & SMM) (2024) [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[2] Ahmad Yasin. A Top-Down Method for Performance Analysis and Counters Architecture (IEEE ISPASS, 2014) [https://doi.org/10.1109/ISPASS.2014.6844459](https://doi.org/10.1109/ISPASS.2014.6844459)

[3] Intel Corporation. Intel 64 and IA-32 Architectures Optimization Reference Manual (2024) [https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)

[4] Brendan Gregg. CPU Utilization is Wrong (Brendan Gregg's Blog, 2017) [https://www.brendangregg.com/blog/2017-05-09/cpu-utilization-is-wrong.html](https://www.brendangregg.com/blog/2017-05-09/cpu-utilization-is-wrong.html)

[5] Linux Kernel Organization. Using TopDown metrics (tools/perf/Documentation/topdown.txt) [https://github.com/torvalds/linux/blob/master/tools/perf/Documentation/topdown.txt](https://github.com/torvalds/linux/blob/master/tools/perf/Documentation/topdown.txt)

[6] Ulrich Drepper. What Every Programmer Should Know About Memory (Red Hat, 2007) [https://people.freebsd.org/~lstewart/articles/cpumemory.pdf](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)

[7] Neil J. Gunther. Guerrilla Capacity Planning: A Tactical Approach to Planning for Highly Scalable Applications and Services (Universal Scalability Law) (Springer, 2007) [https://doi.org/10.1007/978-3-540-31010-5](https://doi.org/10.1007/978-3-540-31010-5)

[8] Joe Mario. C2C - False Sharing Detection in Linux Perf (personal blog, 2016) [https://joemario.github.io/blog/2016/09/01/c2c-blog/](https://joemario.github.io/blog/2016/09/01/c2c-blog/)

[9] Linux Kernel Organization. perf-c2c(1): Shared Data C2C/HITM Analyzer (Linux manual page) [https://man7.org/linux/man-pages/man1/perf-c2c.1.html](https://man7.org/linux/man-pages/man1/perf-c2c.1.html)

[10] Travis Downs. Gathering Intel on Intel AVX-512 Transitions (Performance Blog, 2020) [https://travisdowns.github.io/blog/2020/01/17/avxfreq1.html](https://travisdowns.github.io/blog/2020/01/17/avxfreq1.html)

[11] Vlad Krasnov. On the Dangers of Intel's Frequency Scaling (Cloudflare Blog, 2017) [https://blog.cloudflare.com/on-the-dangers-of-intels-frequency-scaling/](https://blog.cloudflare.com/on-the-dangers-of-intels-frequency-scaling/)

[12] Linux Kernel Organization. CPU Idle Time Management (cpuidle) and C-States Documentation (2024) [https://docs.kernel.org/admin-guide/pm/cpuidle.html](https://docs.kernel.org/admin-guide/pm/cpuidle.html)

[13] Linux Kernel Organization. intel_pstate CPU Performance Scaling Driver Documentation (2024) [https://docs.kernel.org/admin-guide/pm/intel_pstate.html](https://docs.kernel.org/admin-guide/pm/intel_pstate.html)

[14] Linux Kernel Organization. Reliability, Availability and Serviceability (RAS) & EDAC Subsystem Documentation (2024) [https://docs.kernel.org/admin-guide/RAS/main.html](https://docs.kernel.org/admin-guide/RAS/main.html)

[15] Linux Kernel Organization. hwpoison — Hardware Memory Poisoning Recovery Handler Documentation (2024) [https://docs.kernel.org/mm/hwpoison.html](https://docs.kernel.org/mm/hwpoison.html)

[16] Mauro Carvalho Chehab. rasdaemon: RAS Logging Daemon for Linux (GitHub Repository, 2024) [https://github.com/mchehab/rasdaemon](https://github.com/mchehab/rasdaemon)

[17] Linux Kernel Organization. Hardware Latency Detector (hwlat_detector) Documentation [https://docs.kernel.org/trace/hwlat_detector.html](https://docs.kernel.org/trace/hwlat_detector.html)

[18] Peter H. Hochschild, Paul Turner, Jeffrey C. Mogul, Rama Govindaraju, Parthasarathy Ranganathan, David E. Culler & Amin Vahdat. Cores That Don't Count (ACM HotOS XVIII, 2021) [https://doi.org/10.1145/3458336.3465297](https://doi.org/10.1145/3458336.3465297)

[19] Harish Dattatraya Dixit, Sneha Pendharkar, Matt Beadon, Chris Mason, Tejasvi Chakravarthy, Bharath Muthiah & Sriram Sankar. Silent Data Corruptions at Scale (arXiv:2102.11245, 2021) [https://arxiv.org/abs/2102.11245](https://arxiv.org/abs/2102.11245)

[20] Bianca Schroeder, Eduardo Pinheiro & Wolf-Dietrich Weber. DRAM Errors in the Wild: A Large-Scale Field Study (ACM SIGMETRICS, 2009) [https://doi.org/10.1145/1555349.1555372](https://doi.org/10.1145/1555349.1555372)
[21] Linux Kernel Organization. drivers/idle/intel_idle.c: native C-state tables (skx_cstates / icx_cstates / spr_cstates) [https://github.com/torvalds/linux/blob/master/drivers/idle/intel_idle.c](https://github.com/torvalds/linux/blob/master/drivers/idle/intel_idle.c)

---

[目录](./README.md) · 下一篇：[SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)
