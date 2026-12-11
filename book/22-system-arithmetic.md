# SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本

> **一句话**：多数容量事故并非死于冷门内核缺陷，而是死于白板上把十进制 `GB/s` 当二进制 `GiB/s`、在 `85%` 利用率下线性外推排队时延、把 `16` 线程共享的 `200 ms` CFS 配额误判为不节流，或漏算 `1024` 节点串联后跌至 `42.77` 小时的集群 MTBF；将全书 `20` 条算式与失效边界固化为 `tools/arith.py`，才能十分钟完成可复核的容量核算。
>
> 🎯 **这篇文档解决什么问题**：扩容选型与复盘高频踩中四类盲区——「堆核翻倍吞吐反降（忽略一致性二次项）」、「五成水位频爆百毫秒毛刺（忽视排队发散与多线程配额秒空）」、「NVMe 与 PCIe 跑不满带宽或未满一年磨穿闪存（混淆编码损耗、队列深度与写放大）」、「千卡训练频繁被落盘与掉机打断（漏算锁页内存、状态体积与最优存盘周期）」。本篇收拢 `SYS-01` 至 `SYS-20` 定量模型，浓缩为七组公式与 2026 延迟速查表。
>
> 使用方式：导读给出单位原则与 `tools/arith.py` 全部 `20` 个子命令路由表；第 1–7 章逐条拆解① 数学表达式、② 物理口径、③ 适用与失效边界、④ 复算命令与输出、⑤ 正文链接；第 8 章汇总 `0.3125 ns` 至 `44.80 s` 延迟阶梯；评审现场直接翻至第 9 章勾选 12 条核对清单。数据与脚本核对于 2026 年 12 月。

## 导读 · 先给结论

- **脱离失效边界套公式比不估算更危险**。Amdahl 假设跨核零通信 [[1]](https://doi.org/10.1145/1465482.1465560)，遇 `64 B` 伪共享须切至含 $`\kappa N(N-1)`$ 的 USL 扩展律 [[2]](https://doi.org/10.1007/978-3-540-31010-5)；M/M/1 面对微突发与 GC 仅为乐观下界，重尾现实须乘 Kingman 变异因子 [[6]](https://doi.org/10.1017/S0305004100036094)。
- **二进制内存（`KiB/MiB/GiB/TiB`，$`2^{10}`$）与十进制磁盘/总线（`KB/MB/GB/TB`、$`10^9\text{ B/s}`$）混算会产生 `2.4%`–`9.95%` 偏差**。`128 GiB` 虚机经 `25 Gbps` 首轮传输需 `43.98 s`（CLI 输出 `44.0 s`）；`70B` 模型 `16 B/param` 全状态为 `1120.0 GB`（二进制 `1043.1 GiB`）。
- **稳态均值掩盖不了毫秒级配额秒空与秒级同步回写墙**。Little 定律算出 `300.0` 仅是均值；`200 ms / 100 ms`（等效 `2.00` 核）遇 `16` 线程齐跑 `12.50 ms` 即耗尽并冻结 `87.50 ms` [[7]](https://docs.kernel.org/scheduler/sched-bwc.html)；`256 GiB` 内存撞 `20%` 脏页墙（`51.20 GiB`）后按 `1500 MiB/s` 刷盘需排空 `34.95 s` [[10]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。
- **条带与集群规模翻倍，串联失效率同步倍增**。`8` 盘（单盘 `7.0 GB/s`、AFR `1.2%`）组 `RAID0` 得 `56.0 GB/s`，年故障率却升至 `9.21%` [[14]](https://doi.org/10.1145/50202.50214) [[25]](https://doi.org/10.1145/176979.176981)；单机 MTBF `43800` 小时（`5` 年）扩至 `1024` 台后坍缩至 `42.77` 小时，在单次存盘开销 `C = 2 min` 下按 Young-Daly 一阶公式每 `101.3 min` 存盘 [[26]](https://doi.org/10.1145/361147.361115) [[21]](https://doi.org/10.1016/j.future.2004.11.016)。

仓库内置 `tools/arith.py` 仅依赖标准库（单测 `python3 -m unittest discover -s tools`），`20` 个子命令速查路由如下：

| 组 | 子命令与参数签名 | 核心输出 | 失效与警戒拐点 | 主篇章 |
|---|---|---|---|---|
| 一 | `pipeline <ghz> <ipc>` | 周期 `ns`、`CPI`、`GIPS` | 自旋假高 `IPC`；`< 0.80` 查访存 | [SYS-01](./01-cpu-cache-hw.md) |
| 一 | `amdahl <parallel_frac> <workers>` | 加速比、无穷核上限 | 无法解释一致性引发的加核降速 | [SYS-01](./01-cpu-cache-hw.md) |
| 一 | `usl <workers> <sigma> <kappa>` | USL 容量、峰值 $`N_{\max}`$ | 跨 NUMA 边界会出现阶跃衰减 | [SYS-01](./01-cpu-cache-hw.md) |
| 二 | `little <rate_per_s> <latency_ms>` | 稳态并发 $`L`$ | 雪崩期失真；槽位须留 `3x` 余量 | [SYS-02](./02-process-scheduler.md) |
| 二 | `mm1 <service_us> <util_pct>` | 等待与总驻留 `us` | `>= 100%` 发散；重尾乘 Kingman | [SYS-02](./02-process-scheduler.md) |
| 二 | `cfs <quota_ms> <period_ms> <threads>` | 等效核、烧光与停顿 `ms` | `cpuset < T` 或开 `burst` 时偏离 | [SYS-11](./11-cgroups-v2-psi.md) |
| 三 | `pagetable <rss_gib> [page_kib] [tlb]` | 页数、PTE、TLB 半径 | 多进程页表翻倍；稀疏页碎片 | [SYS-03](./03-virtual-memory-oom.md) |
| 三 | `dirty <avail_gib> <bg%> <wall%> <mib_s>` | 唤醒线、阻塞墙、排空 `s` | 设 `dirty_bytes` 或 `O_DIRECT` 失效 | [SYS-04](./04-vfs-block-nvme.md) |
| 四 | `iops <iops> <block_kib> [qd]` | `MiB/s`、`MB/s`、时延 | 多队列 NVMe 下 `%util` 假满载 | [SYS-04](./04-vfs-block-nvme.md) |
| 四 | `waf <host_tb_d> <waf> <drv_tb> <dwpd>` | NAND 日写、DWPD、寿命 | 区分 `5` 年与 `3` 年质保口径 | [SYS-04](./04-vfs-block-nvme.md) |
| 四 | `overlay <lower_layers> [stat_us]` | 冷负查找耗时 `us` | 命中 `dcache` 热态后降至纳秒级 | [SYS-12](./12-overlayfs-oci-cri.md) |
| 四 | `raid0 <drives> <bw_gb_s> <afr_pct>` | 聚合带宽、阵列年故障率 | PCIe 收敛截断；同批盘相关老化 | [SYS-17](./17-cloud-native-storage.md) |
| 五 | `pcie <gen> <lanes>` | 单/双向物理载荷 `GB/s` | 未扣 TLP 包头（DMA 再折 `8%`–`15%`） | [SYS-06](./06-numa-pcie-iommu.md) |
| 五 | `numa <local_ns> <remote_ns> <rem_pct>` | 混合延迟 `ns`、倍率 | 跨路带宽满载时延迟非线性跳涨 | [SYS-06](./06-numa-pcie-iommu.md) |
| 五 | `ept <guest_levels> <host_ept_levels>` | 二维遍历最坏访存次数 | PSC 缓存与宿主机大页可短路 | [SYS-07](./07-kvm-qemu-memory.md) |
| 五 | `livemig <ram_gib> <dirty_g> <link_g> [ms]` | 首轮秒数、脏页比、停机上限 | 脏页比 `>= 85%` 预拷贝难收敛 | [SYS-07](./07-kvm-qemu-memory.md) |
| 六 | `evict <tot> <used> <inact_f> <hard>` | 工作集、可用量、边际 | `tmpfs` 不回收；上涨触发内核 OOM | [SYS-15](./15-kubelet-qos-eviction.md) |
| 六 | `pinned <workers> <buf_mib> <gpus>` | 宿主机锁页内存 `GiB` | 缓存池保留峰值；须加 RDMA 锁页 | [SYS-18](./18-ai-node-architecture.md) |
| 七 | `ckpt <params_b> <b_per_p> <bw_gb_s>` | 状态体积、同步写耗时 | 碎文件卡 MDS；两级异步转储解耦 | [SYS-19](./19-ai-storage-checkpoint.md) |
| 七 | `mtbf <nodes> <node_mtbf_h> [ckpt_min]` | 集群 MTBF、最优存盘分 | `C` 逼近 MTBF 时须用高阶修正式 | [SYS-20](./20-gpu-cluster-sre.md) |

---

## 第 1 章 · 第一组：CPU 流水线吞吐与多核扩展律（`pipeline` / `amdahl` / `usl`）

### 1.1 单核时钟周期、CPI 与有效指令吞吐（`pipeline`）

- **① 数学表达式**：设核心实际工作主频为 $`f`$（`GHz`，$`10^9\text{ cycles/s}`$），每周期退休指令数为 $`\text{IPC}`$，则单周期时长 $`T_{\text{cycle}}`$（`ns`）、每指令周期数 $`\text{CPI}`$ 与单核指令吞吐 $`R_{\text{inst}}`$（`GIPS`，$`10^9\text{ inst/s}`$）为：

$$
T_{\text{cycle}} = \frac{1}{f}, \qquad \text{CPI} = \frac{1}{\text{IPC}}, \qquad R_{\text{inst}} = f \times \text{IPC}
$$

- **② 物理口径**：$`f`$ 须取运行期硬件实测活跃主频（Linux `turbostat` 的 `Bzy_MHz / 1000`，由 `APERF/MPERF` 计数折算）[[23]](https://github.com/torvalds/linux/blob/master/tools/power/x86/turbostat/turbostat.8)，而非铭牌基频；$`\text{IPC} = \text{instructions} / \text{cycles}`$ 由 PMU 硬件计数器采样 [[3]](https://doi.org/10.1109/ISPASS.2014.6844459)。`5-wide` 超标量核心跑紧凑在线 RPC 常在 `IPC = 1.0–1.6`，而大哈希表随机访存穿透 `L3` 等 `80 ns` 主存时，`%Cpu` 虽显示 `100%`，`IPC` 却跌至 `0.35` 附近。
- **③ 适用与失效边界**：仅限同指令集、同编译选项对比。三类场景不应盲套：（1）忙轮询假高 `IPC`：自旋锁空转或 DPDK 空轮询令 `IPC > 2.5`，但有效业务产出为零；（2）SIMD 向量化不可直接比 `GIPS`：`AVX-512` 单条指令顶替 `8`–`16` 条标量指令（部分架构如 Skylake-SP / Cascade Lake 还会触发每档数百 MHz 的跨档降频，Sapphire Rapids 与 Zen 4 已明显收敛），退休指令数下降而字节吞吐翻倍；（3）SMT 超线程共享：双逻辑核共享物理执行端口，整核产出须合并姊妹核计数。
- **④ 复算与输出**（见 [SYS-01](./01-cpu-cache-hw.md)）：

```bash
$ python3 tools/arith.py pipeline 3.2 1.25
cycle 0.3125 ns, CPI 0.80, throughput 4.00 GIPS

$ python3 tools/arith.py pipeline 3.2 0.35
cycle 0.3125 ns, CPI 2.86, throughput 1.12 GIPS
```

### 1.2 Amdahl 定律：串行临界区上限（`amdahl`）

- **① 数学表达式**：设可无损并行工作量时间占比为 $`p \in [0, 1)`$，串行占比为 $`1 - p`$，并发核数为 $`N \ge 1`$，则整体加速比 $`S(N)`$ 与无穷核上限 $`S_{\max}`$ 为 [[1]](https://doi.org/10.1145/1465482.1465560)：

$$
S(N) = \frac{1}{(1 - p) + \dfrac{p}{N}}, \qquad S_{\max} = \frac{1}{1 - p}
$$

- **② 物理口径**：全局互斥锁临界区、单线程归并或同步刷盘哪怕只占 `5%`（$`p = 0.95`$），无穷核理论提速也被焊死在 `20.00x`；投入 `64` 核仅换回 `15.42x`（单核边际效率 `24.1%`）。
- **③ 适用与失效边界**：假设固定任务规模且跨核零通信开销。两类场景失效：（1）加核后吞吐反降：Amdahl 曲线单调递增，凡实测高核数吞吐回落必存在一致性二次开销，须切至 USL；（2）多核满载睿频退坡：`64` 核齐跑触发功耗墙降频时，实测提速须再乘全核/单核频率比。
- **④ 复算与输出**（见 [SYS-01](./01-cpu-cache-hw.md)、[SYS-05](./05-syscall-lock-ebpf.md)）：

```bash
$ python3 tools/arith.py amdahl 0.95 64
speedup 15.42x (theoretical ceiling 20.00x)
```

### 1.3 Gunther 通用扩展律（USL）：一致性倒退拐点（`usl`）

- **① 数学表达式**：引入串行争用系数 $`\sigma \ge 0`$ 与跨核一致性弹跳系数 $`\kappa \ge 0`$ 后，$`N`$ 核相对吞吐容量 $`C(N)`$ 及当 $`\kappa > 0, \sigma < 1`$ 时的倒退峰值核数 $`N_{\max}`$ 为 [[2]](https://doi.org/10.1007/978-3-540-31010-5)：

$$
C(N) = \frac{N}{1 + \sigma (N - 1) + \kappa N (N - 1)}, \qquad N_{\max} = \left\lfloor \sqrt{\frac{1 - \sigma}{\kappa}} \right\rfloor
$$

- **② 物理口径**：$`N`$ 核间有 $`N(N-1)/2`$ 对交互路径，多线程并发改写同一条 `64 B` 缓存行（伪共享）触发 RFO 作废广播与远程 `HITM`，令分母二次项 $`\kappa N(N-1)`$ 最终压倒分子 [[16]](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)。如下图所示，核数 $`N`$ 取 `1`、`8`、`16`、`32`、`44`、`64`、`128` 时，Amdahl（`p=0.95`）从 `1.0` 经 `5.93`、`9.14`、`12.55`、`13.97`、`15.42` 单调升至 `17.41`（上限 `20` 即 `20.00x`）；而 USL（`σ=0.02, κ=0.0005`）经 `1.0`、`6.85`、`11.27`、`15.12` 在 `N_max=44` 触顶 `15.68`（`15.68x`），到 `64` 核跌回 `14.97`，`128` 核更是跌至 `10.97`。

![一致性开销让多核扩展在 44 核见顶，64 核后反降速](assets/22-system-arithmetic/fig-01.svg)

- **③ 适用与失效边界**：适合以 `1–16` 核实测点回归预测整机拐点。失效边界：跨越双路 NUMA Socket 边界（如 `32 → 33` 核）时片间延迟阶跃跳变，真实衰落比单一常系数 $`\kappa`$ 更陡峭；压测客户端自身瓶颈会导致回归参数失真。
- **④ 复算与输出**（见 [SYS-01](./01-cpu-cache-hw.md)、[SYS-05](./05-syscall-lock-ebpf.md)）：

```bash
$ python3 tools/arith.py usl 32 0.02 0.0005
USL capacity 15.12x, retrograde peak N_max=44

$ python3 tools/arith.py usl 44 0.02 0.0005
USL capacity 15.68x, retrograde peak N_max=44

$ python3 tools/arith.py usl 64 0.02 0.0005
USL capacity 14.97x, retrograde peak N_max=44
```

---

## 第 2 章 · 第二组：并发队列、排队发散与 CFS 配额节流（`little` / `mm1` / `cfs`）

### 2.1 Little 定律：稳态并发守恒（`little`）

- **① 数学表达式**：稳态系统内平均在途并发数 $`L`$（排队 + 执行）等于长期平均到达率 $`\lambda`$（`req/s`）乘平均驻留时间 $`W_{\text{ms}} / 1000`$（`s`）[[5]](https://doi.org/10.1287/opre.9.3.383)：

$$
L = \lambda \times \frac{W_{\text{ms}}}{1000}
$$

- **② 物理口径**：与概率分布及服务台数量无关。`20000 req/s` 乘 `15 ms` 驻留意味着稳态时刻平均占住 `300.0` 个线程槽、数据库连接或块队列槽位（QD）。
- **③ 适用与失效边界**：要求输入等于输出的流量守恒稳态。两处需要注意：（1）过载雪崩期失真：到达率超处理上限且伴随超时丢弃时，仅拿成功响应耗时算 $`L`$ 会严重低估积压；（2）不应用均值 $`L`$ 设定连接池硬上限：下游 p99 抖动涨 `4` 倍时瞬时并发冲上 `1200`，硬上限须留 `3x–5x` 余量并配快速熔断。
- **④ 复算与输出**（见 [SYS-02](./02-process-scheduler.md)、[SYS-04](./04-vfs-block-nvme.md)）：

```bash
$ python3 tools/arith.py little 20000 15
in-flight concurrency 300.0
```

### 2.2 M/M/1 排队发散与 Kingman 重尾修正（`mm1`）

- **① 数学表达式**：泊松到达、均值 $`S`$（`μs`）指数服务、利用率 $`\rho = U\% / 100 \in [0, 1)`$ 的单队列平均总驻留时间 $`W`$、纯排队等待 $`W_q`$，及一般重尾突发 G/G/1 队列的 Kingman 近似等待时长 $`W_{q,\text{G/G/1}}`$ 为 [[6]](https://doi.org/10.1017/S0305004100036094)：

$$
W = \frac{S}{1 - \rho}, \qquad W_q = \frac{\rho}{1 - \rho} S, \qquad W_{q,\text{G/G/1}} \approx \left(\frac{c_a^2 + c_s^2}{2}\right)\frac{\rho}{1 - \rho}S
$$

- **② 物理口径**：因子 $`1/(1-\rho)`$ 在 `70%`–`85%` 拐弯发散——净服务 `50 us` 在 `50%` 利用率下排队 `50.0 us`（驻留 `100.0 us`），到 `85%` 涨至等待 `283.3 us`、总驻留 `333.3 us`（`6.67` 倍），`95%` 时升至 `1000.0 us`。线上微突发（到达变异系数 $`c_a \ge 2`$）叠 GC/I/O 毛刺（服务变异系数 $`c_s \ge 3`$）令 $`(c_a^2+c_s^2)/2 = 6.5`$，真实排队比 M/M/1 陡峭数倍。
- **③ 适用与失效边界**：不应代入 $`\rho \ge 100\%`$（队列随时间无限发散）；多核共享工作窃取队列（M/M/c）在中低水位排队轻于单队列，但越过 `85%` 后同样随 $`1/(1-\rho)`$ 陡峭发散。
- **④ 复算与输出**（见 [SYS-02](./02-process-scheduler.md)、[SYS-14](./14-k8s-scheduler-numa.md)）：

```bash
$ python3 tools/arith.py mm1 50 85
queue wait 283.3 us, mean sojourn 333.3 us

$ python3 tools/arith.py mm1 50 95
queue wait 950.0 us, mean sojourn 1000.0 us
```

### 2.3 cgroups CFS 配额多线程耗尽与节流停顿（`cfs`）

- **① 数学表达式**：设 CFS 周期为 $`P`$（`ms`，默认 `100`）、周期配额为 $`Q`$（`ms`）、并发活跃线程数为 $`T \ge 1`$，则等效核数 $`C_{\text{eff}}`$、单周期烧光窗口 $`W_{\text{burn}}`$（`ms`）与节流冻结窗口 $`W_{\text{stall}}`$（`ms`）为 [[7]](https://docs.kernel.org/scheduler/sched-bwc.html) [[8]](https://www.kernel.org/doc/ols/2010/ols2010-pages-245-254.pdf)：

$$
C_{\text{eff}} = \frac{Q}{P}, \qquad W_{\text{burn}} = \min\!\left(P,\; \frac{Q}{T}\right), \qquad W_{\text{stall}} = \max\!\left(0,\; P - W_{\text{burn}}\right)
$$

- **② 物理口径**：容器设 `limits.cpu: "2"`（`200 ms / 100 ms`，等效 `2.00` 核）却唤醒 `16` 个活跃线程（按下图 `T1–T4`、`T5–T8`、`T9–T12`、`T13–T16` 共 `4` 组）在宿主机多核齐跑时，每组在 `0` 至 `12.5` ms（`12.50 ms`）内各烧掉 `50 ms` 合计耗尽 `200 ms` 额度，余下横跨 `25`、`50`、`75` 至 `100` ms 的 `87.50 ms` 全组被强行冻结，`nr_throttled` 暴增。

![16 线程 12.50 ms 烧光配额，余下 87.50 ms 全组节流](assets/22-system-arithmetic/fig-02.svg)

- **③ 适用与失效边界**：假设宿主机空闲核 $`\ge T`$。失效边界：（1）Linux 5.14+ 开启 `cpu.max.burst` 可吸收偶发单周期微突发，但持续高并发耗尽结转池后照旧节流；（2）`cpuset` 绑死在 `2` 核时至多 `2` 线程同跑，转为核内排队而非 `12.50 ms` 跨核秒空；（3）`15 s` 粒度 CPU 均值监控掩盖了每秒单次突发引发的 `87.50 ms` 毛刺。
- **④ 复算与输出**（见 [SYS-02](./02-process-scheduler.md)、[SYS-11](./11-cgroups-v2-psi.md)）：

```bash
$ python3 tools/arith.py cfs 200 100 16
effective 2.00 cores, burn 12.50 ms, throttle stall 87.50 ms
```

---

## 第 3 章 · 第三组：虚拟内存页表、TLB 覆盖与脏页回写墙（`pagetable` / `dirty`）

大内存节点上，页表开销、TLB 覆盖半径与默认百分比脏页水线是制造隐形吞吐跳水的两大根源。

### 3.1 页表末级 PTE 占用与 TLB 覆盖半径（`pagetable`）

- **① 数学表达式**：设进程常驻集为 $`\text{RSS}_{\text{GiB}}`$，页大小为 $`P_{\text{KiB}}`$（标准页 `4`，大页 `2048` 即 `2 MiB`），每项 PTE 占 `8 B`，单核二级共享 TLB（STLB）项数为 $`E_{\text{TLB}}`$，则物理页总数 $`N_{\text{pages}}`$、末级 PTE 内存 $`M_{\text{PTE}}`$（`MiB`）与 TLB 覆盖半径 $`R_{\text{TLB}}`$（`MiB`）为 [[9]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)：

$$
N_{\text{pages}} = \frac{\text{RSS}_{\text{GiB}} \times 1024^2}{P_{\text{KiB}}}, \qquad M_{\text{PTE}} = \frac{N_{\text{pages}} \times 8}{1024^2}, \qquad R_{\text{TLB}} = \frac{E_{\text{TLB}} \times P_{\text{KiB}}}{1024}
$$

- **② 物理口径**：如下图所示，`512 GiB` 常驻集在 `4 KiB` 标准页下多达 `134,217,728` 页，末级 PTE 吃掉 `1024.00 MiB` 不可换出内存，且 `1536` 项二级共享 TLB（STLB）仅覆盖 `6.00 MiB`（占 `512 GiB` 的 `0.0011%`）；切为 `2048 KiB`（`2 MiB`）大页后缩至 `262,144` 页，末级页表仅 `2.00 MiB`（省 `512` 倍），`1536` 项覆盖扩至 `3072.00 MiB`（占 `0.5859%`）。

![切 2 MiB 大页后，512 GiB 进程页表缩至 2.00 MiB](assets/22-system-arithmetic/fig-03.svg)

- **③ 适用与失效边界**：适用于单进程致密地址分配。失效边界：（1）多进程独立 `mmap` 同一大文件未开启共享页表时，`M_PTE` 按进程数翻倍；（2）极度稀疏小对象强开 `THP=always` 会引发内存膨胀与同步规整（Direct Compaction）百毫秒卡顿；（3）部分 CPU 大页专用 dTLB 槽位数少于标准页槽位，须查微架构手册 [[4]](https://cdrdv2.intel.com/v1/dl/getContent/671488)。
- **④ 复算与输出**（见 [SYS-03](./03-virtual-memory-oom.md)）：

```bash
$ python3 tools/arith.py pagetable 512 4 1536
pages 134,217,728, leaf PTE 1024.00 MiB, TLB reach 6.00 MiB

$ python3 tools/arith.py pagetable 512 2048 1536
pages 262,144, leaf PTE 2.00 MiB, TLB reach 3072.00 MiB
```

### 3.2 Linux Page Cache 脏页水线与同步排空耗时（`dirty`）

- **① 数学表达式**：设可分配脏页基准内存为 $`M_{\text{avail}}`$（`GiB`），后台回写比 `dirty_background_ratio` 为 $`r_{\text{bg}}\%`$，同步节流比 `dirty_ratio` 为 $`r_{\text{wall}}\%`$，存储持续回写带宽为 $`B_{\text{flush}}`$（`MiB/s`），则后台唤醒线 $`D_{\text{bg}}`$、同步阻塞墙 $`D_{\text{wall}}`$（`GiB`）及积压排空耗时 $`T_{\text{drain}}`$（`s`）为 [[10]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：

$$
D_{\text{bg}} = M_{\text{avail}} \frac{r_{\text{bg}}}{100}, \qquad D_{\text{wall}} = M_{\text{avail}} \frac{r_{\text{wall}}}{100}, \qquad T_{\text{drain}} = \frac{D_{\text{wall}} \times 1024}{B_{\text{flush}}}
$$

- **② 物理口径**：`256 GiB` 机器沿用内核默认 `10% / 20%`（定义见 `mm/page-writeback.c` [[24]](https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c)）时，后台唤醒线达 `25.60 GiB`，同步墙高达 `51.20 GiB`；一旦突发写入撞墙，业务线程陷入 `balance_dirty_pages()` 同步阻塞，以 `1500 MiB/s` 落盘需整整 `34.95 s` 才能排空。
- **③ 适用与失效边界**：仅针对缓冲写（Buffered I/O）。一旦设置了互斥的 `vm.dirty_bytes`（大内存节点必设 `1–2 GiB`）、使用 `O_DIRECT` 绕过页缓存，或受限于子 cgroup 局部内存配额时，宿主机百分比公式不再适用。
- **④ 复算与输出**（见 [SYS-04](./04-vfs-block-nvme.md)）：

```bash
$ python3 tools/arith.py dirty 256 10 20 1500
bg wakeup 25.60 GiB, sync wall 51.20 GiB, drain 34.95 s
```

---

## 第 4 章 · 第四组：块存储吞吐、SSD 写放大寿命与联合挂载查找（`iops` / `waf` / `overlay` / `raid0`）

### 4.1 块设备 IOPS、带宽与队列深度时延换算（`iops`）

- **① 数学表达式**：设每秒 I/O 数为 $`\text{IOPS}`$，块大小为 $`B_{\text{KiB}}`$（`KiB`），平均队列深度为 $`\text{QD}`$，按带宽单位换算与 Little 定律 [[5]](https://doi.org/10.1287/opre.9.3.383)，二进制吞吐 $`\text{BW}_{\text{MiB/s}}`$、十进制吞吐 $`\text{BW}_{\text{MB/s}}`$ 与均值时延 $`L_{\text{avg}}`$（`μs`）为：

$$
\text{BW}_{\text{MiB/s}} = \frac{\text{IOPS} \times B_{\text{KiB}}}{1024}, \qquad \text{BW}_{\text{MB/s}} = \frac{\text{IOPS} \times B_{\text{KiB}} \times 1024}{10^6}, \qquad L_{\text{avg}} = \frac{\text{QD}}{\text{IOPS}} \times 10^6
$$

- **② 物理口径**：`250000`（`250k IOPS`）× `4 KiB` 等于二进制 `976.6 MiB/s`，折厂商十进制规格书恰为 `1024.0 MB/s`；低延迟 NVMe（如 SLC/SCM 盘型单队列裸读约 `15 μs`；常规企业级 TLC NVMe 约 `60–100 μs`，见 `SYS-04`）推至 `QD = 32`、`250k IOPS` 吃满多闪存通道时，按 Little 定律单请求均值时延升至 `128.0 us`。
- **③ 适用与失效边界**：`iostat %util = 100%` 在多硬件队列 NVMe [[11]](https://nvmexpress.org/specifications/) 上失真（仅代表至少 `1` 个队列非空，可能只用了 `< 10%` 硬件并发能力）；大小块混合负载须分拆读写块体积核算。
- **④ 复算与输出**（见 [SYS-04](./04-vfs-block-nvme.md)、[SYS-17](./17-cloud-native-storage.md)）：

```bash
$ python3 tools/arith.py iops 250000 4 32
throughput 976.6 MiB/s (1024.0 MB/s), mean latency 128.0 us
```

### 4.2 NVMe 写放大（WAF）、等效 DWPD 与磨损寿命（`waf`）

- **① 数学表达式**：设主机日逻辑写入 $`W_{\text{host}}`$（`TB/day`）、综合写放大 $`\text{WAF} \ge 1.0`$、盘标称容量 $`C_{\text{drive}}`$（`TB`）、`5` 年质保额定每日全盘写 $`\text{DWPD}_{\text{rated}}`$，则闪存颗粒日写入 $`W_{\text{nand}}`$、等效覆写率 $`\text{DWPD}_{\text{eff}}`$ 与理论寿命 $`Y_{\text{life}}`$（年）为 [[12]](https://doi.org/10.1145/1534530.1534544)：

$$
W_{\text{nand}} = W_{\text{host}} \times \text{WAF}, \qquad \text{DWPD}_{\text{eff}} = \frac{W_{\text{nand}}}{C_{\text{drive}}}, \qquad Y_{\text{life}} = \frac{\text{DWPD}_{\text{rated}}}{\text{DWPD}_{\text{eff}}} \times 5.0
$$

- **② 物理口径**：如下图所示，主机日写 `12 TB`（`12 TB/day`）经 FTL 垃圾回收 `× 2.5` 放大后，NAND 颗粒实写 `30.00 TB`（`30.00 TB/day`）；除以 `3.84`（`3.84 TB`）盘容得等效 `7.81x`（`7.81 DWPD`）；对比 `1.0 DWPD` 质保 `5` 年（`5 ÷ 7.81`），仅 `0.64 年`（`0.64 years`，不足 `8` 个月）即磨穿闪存耐久上限。

![2.5 倍写放大把标称 5 年的企业级 SSD 磨损压短到 0.64 年](assets/22-system-arithmetic/fig-04.svg)

- **③ 适用与失效边界**：基于企业级盘 5 年质保口径（消费级 `3` 年盘须将 `5.0` 换为 `3.0`）；LSM-Tree 引擎需注意将块层实测写入而非业务入口 KV 量填作 $`W_{\text{host}}`$；开启 `fstrim` 或顺序写对齐擦除块可将设备 `WAF` 压近 `1.0`。
- **④ 复算与输出**（见 [SYS-04](./04-vfs-block-nvme.md)、[SYS-17](./17-cloud-native-storage.md)）：

```bash
$ python3 tools/arith.py waf 12 2.5 3.84 1.0
NAND 30.00 TB/day, effective 7.81 DWPD, lifetime 0.64 years
```

### 4.3 OverlayFS 多层冷态负查找耗时（`overlay`）

- **① 数学表达式**：设只读镜像层数为 $`L_{\text{lower}} \ge 1`$、单层冷元数据 `stat` 平均耗时 $`t_{\text{stat}}`$（`μs`，NVMe 典型 `2.5 μs`），则冷态查询不存在文件的最坏耗时为 [[13]](https://docs.kernel.org/filesystems/overlayfs.html)：

$$
T_{\text{lookup}} = L_{\text{lower}} \times t_{\text{stat}}
$$

- **② 物理口径**：动态库或 Python `import` 搜索不存在路径且未遇 `opaque` 目录时，OverlayFS 须穿透全部 `40` 层 `lowerdir` 均确认 `ENOENT`，单次冷查达 `100.0 us`，上千次路径探测会拖慢冷启动数百毫秒。
- **③ 适用与失效边界**：仅限首次冷查找或 `dcache` 被内存回收清空后；热态命中 VFS 负 `dentry` 缓存仅需约 `0.1 μs`（百纳秒级）。
- **④ 复算与输出**（见 [SYS-12](./12-overlayfs-oci-cri.md)）：

```bash
$ python3 tools/arith.py overlay 40 2.5
cold lookup 100.0 us
```

### 4.4 本地多盘 NVMe RAID0 吞吐与年故障率放大（`raid0`）

- **① 数学表达式**：$`N`$ 块单盘带宽 $`B_{\text{single}}`$（`GB/s`）、单盘年化故障率 $`p = \text{AFR}\% / 100`$ 的无冗余条带阵列（独立串联失效率模型见 [[14]](https://doi.org/10.1145/50202.50214)，无冗余条带命名为 RAID 0 见 [[25]](https://doi.org/10.1145/176979.176981)），聚合带宽与年内整组全毁概率为：

$$
B_{\text{agg}} = N \times B_{\text{single}}, \qquad P_{\text{fail}} = 1 - (1 - p)^N
$$

- **② 物理口径**：`8` 块 `7.0 GB/s`（AFR `1.2%`）NVMe 组 `RAID0` 得 `56.0 GB/s` 带宽，但任坏一盘全盘皆墨，阵列年故障率升至 `9.21%`。
- **③ 适用与失效边界**：假设上游 PCIe Switch 无带宽收敛截断且各盘独立失效；同批次盘在相同写放大磨损下步入寿命末期会出现强相关团灭，不应只有唯一的持久化副本。
- **④ 复算与输出**（见 [SYS-17](./17-cloud-native-storage.md)、[SYS-19](./19-ai-storage-checkpoint.md)）：

```bash
$ python3 tools/arith.py raid0 8 7.0 1.2
aggregate 56.0 GB/s, array annual failure 9.21%
```

---

## 第 5 章 · 第五组：服务器总线带宽、NUMA 跨跳与虚拟化内存迁移（`pcie` / `numa` / `ept` / `livemig`）

### 5.1 PCIe Gen 3/4/5/6 物理编码效率与有效带宽（`pcie`）

- **① 数学表达式**：设单通道原始传输率为 $`R_{\text{GT/s}}`$（`GT/s`）、物理层编码效率为 $`\eta_{\text{enc}}`$、协商通道宽度为 $`L_{\text{lanes}} \in \{1, 2, 4, 8, 16, 32\}`$，则物理层单向与双向有效载荷带宽（十进制 `GB/s`，$`10^9\text{ B/s}`$）为 [[15]](https://pcisig.com/specifications)：

$$
\text{BW}_{\text{uni}} = \frac{R_{\text{GT/s}} \times \eta_{\text{enc}} \times L_{\text{lanes}}}{8.0}, \qquad \text{BW}_{\text{bi}} = 2 \times \text{BW}_{\text{uni}}
$$

- **② 物理口径**：PCIe 3.0（`8.0 GT/s`）、PCIe 4.0（`16.0 GT/s`）、PCIe 5.0（`32.0 GT/s`）均采用 `128b/130b` 编码（效率 `98.46%`），故 `x16` 单向有效载荷依次为 `15.754 GB/s`、`31.508 GB/s`、`63.015 GB/s`（双向 `31.508 GB/s`、`63.015 GB/s`、`126.031 GB/s`）；PCIe 6.0（`64.0 GT/s` PAM4）改用含 FEC 纠错的定长 `242B/256B` FLIT 帧（效率 `94.53%`），`x16` 物理层单向理论载荷为 `121.000 GB/s`（双向 `242.000 GB/s`）。

![PCIe Gen5 x16 扣编码损耗后物理层单向理论上限 63.015 GB/s](assets/22-system-arithmetic/fig-05.svg)

- **③ 适用与失效边界**：`pcie` 给出物理链路层天花板。三处失效边界：（1）事务层 TLP 与数据链路层（DLL）封装二次折损：PCIe 3.0–5.0 每次 `64` 位寻址 DMA 写至少附带 `24 B` 固定封装（`16 B` TLP 头、`6 B` DLL 序列号/LCRC 与 `2 B` 物理层定界符，开 ECRC 再加 `4 B`），在 `MPS = 256 B` 下 PCIe 5.0 x16 的有效 DMA 吞吐常见折损约 `10%–14%` 至 `54–56 GB/s`（开 `512 B` MPS 常见约 `57–58 GB/s`）；（2）跨 Socket 挂载桥接瓶颈：线程与 PCIe 设备分处不同 NUMA 节点时受限于片间 UPI 带宽；（3）IOMMU `strict` 模式：高频解映射触发同步 IOTLB 冲刷可砍半吞吐。
- **④ 复算与输出**（见 [SYS-06](./06-numa-pcie-iommu.md)、[SYS-08](./08-virtio-vfio-offload.md)、[SYS-18](./18-ai-node-architecture.md)）：

```bash
$ python3 tools/arith.py pcie 5 16
unidirectional 63.015 GB/s, bidirectional 126.031 GB/s

$ python3 tools/arith.py pcie 6 16
unidirectional 121.000 GB/s, bidirectional 242.000 GB/s
```

### 5.2 多路 NUMA 混合访存等效延迟（`numa`）

- **① 数学表达式**：设本地主存空载延迟为 $`L_{\text{local}}`$（`ns`）、跨路远端延迟为 $`L_{\text{remote}}`$（`ns`）、远端访存占比为 $`r = R_{\text{remote}}\% / 100`$，则等效主存延迟与劣化倍率为 [[16]](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)：

$$
L_{\text{eff}} = (1 - r) L_{\text{local}} + r L_{\text{remote}}, \qquad K_{\text{slow}} = \frac{L_{\text{eff}}}{L_{\text{local}}}
$$

- **② 物理口径**：双路 DDR5 节点本地 `80.0 ns`（`80 ns`）、远端 `140.0 ns`（`140 ns`）；未绑核自由漂移或开启交错分配（`50%` 远端）时，缓存未命中等效访存升至 `110.0 ns`，变慢 `1.38x`（精确值 `1.375x`）。
- **③ 适用与失效边界**：仅限中低带宽水位；当跨路互连被流式访问打进高水位排队区时，实测远端延迟会非线性升至 `300–450 ns`；反之高 L3 命中率计算任务会掩盖主存延迟差。
- **④ 复算与输出**（见 [SYS-06](./06-numa-pcie-iommu.md)、[SYS-14](./14-k8s-scheduler-numa.md)）：

```bash
$ python3 tools/arith.py numa 80 140 50
effective latency 110.0 ns (1.38x vs local)
```

### 5.3 虚拟化二维嵌套页表（EPT / NPT）最坏访存次数（`ept`）

- **① 数学表达式**：设客户机页表级数为 $`G \ge 2`$、宿主机 EPT/NPT 级数为 $`H \ge 2`$，嵌套快表全冷未命中时的最坏内存遍历次数与裸机原生次数为 [[9]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)：

$$
N_{\text{nested}} = G \times H + G + H = (G + 1)(H + 1) - 1, \qquad N_{\text{native}} = G
$$

- **② 物理口径**：客户机每级页表基址均为 GPA，硬件每走 `1` 级客户机页表须先走 $`H`$ 级宿主机 EPT 翻译基址再读 `1` 次客户机表项（共 $`G(H+1)`$ 次），拿到最终数据页 GPA 后再走 $`H`$ 级 EPT 得 HPA。标准 `4×4` 页表最坏需 `24` 次访存（原生 `4` 次的 `6` 倍），开启 `LA57` 的 `5×5` 页表最坏达 `35` 次（原生 `5` 次的 `7` 倍）。
- **③ 适用与失效边界**：常规局部性负载受 MMU 页结构缓存（PSC）保护，平均仅需数次访存；宿主机开启 `1 GiB` 大页（$`H = 2`$）叠客户机 `2 MiB` 大页（$`G = 3`$）可将最坏次数从 `24` 压至 `11`。
- **④ 复算与输出**（见 [SYS-07](./07-kvm-qemu-memory.md)、[SYS-13](./13-sandbox-microvm.md)）：

```bash
$ python3 tools/arith.py ept 4 4
nested 2D page walk 24 refs (vs 4 native)

$ python3 tools/arith.py ept 5 5
nested 2D page walk 35 refs (vs 5 native)
```

### 5.4 KVM Pre-Copy 热迁移耗时、脏页比与停机上限（`livemig`）

- **① 数学表达式**：设虚机分配内存 $`M_{\text{GiB}}`$、写脏速率 $`R_{\text{dirty}}`$（`Gbps`）、迁移可用带宽 $`B_{\text{link}}`$（`Gbps`）、停机切换窗口预算 $`T_{\text{down}}`$（`ms`），则首轮全扫耗时 $`T_{\text{round1}}`$（`s`）、脏页带宽比 $`\rho_{\text{dirty}}`$ 与最终停机最多可拷数据量 $`M_{\text{stop}}`$（`MiB`）为 [[17]](https://www.usenix.org/legacy/event/nsdi05/tech/full_papers/clark/clark.pdf)：

$$
T_{\text{round1}} = \frac{M_{\text{GiB}} \times 1024^3 \times 8}{B_{\text{link}} \times 10^9}, \qquad \rho_{\text{dirty}} = \frac{R_{\text{dirty}}}{B_{\text{link}}}, \qquad M_{\text{stop}} = \frac{(B_{\text{link}} \times 10^9 / 8) \times (T_{\text{down}} / 1000)}{1024^2}
$$

- **② 物理口径**：`128 GiB` 虚机经 `25 Gbps` 迁移，首轮耗时精确为 `43.98 s`（CLI 输出 `44.0 s`）；`4 Gbps` 写脏速率占带宽 `16.0%`，经 `3` 轮迭代即可将残余脏页压入 `300 ms` 停机拷贝上限 `894.1 MiB` 以内完成无感切换。
- **③ 适用与失效边界**：须开 `multifd` 跑满带宽。若写脏速率接近或高于链路带宽（$`\rho_{\text{dirty}} \ge 85\%`$），Pre-Copy 无法收敛，需启用 `auto-converge` 降频节流 vCPU 或切 Post-Copy；大比例零页会被快速跳过使首轮短于 `43.98 s`。
- **④ 复算与输出**（见 [SYS-07](./07-kvm-qemu-memory.md)）：

```bash
$ python3 tools/arith.py livemig 128 4 25 300
round-1 44.0 s, dirty/link ratio 16.0%, stop-copy cap 894.1 MiB
```

---

## 第 6 章 · 第六组：Kubelet 驱逐余量与 AI 节点锁页内存（`evict` / `pinned`）

### 6.1 Kubelet `WorkingSet` 口径与硬驱逐边际（`evict`）

- **① 数学表达式**：设节点总内存 $`M_{\text{total}}`$、总已用 $`M_{\text{used}}`$、冷文件页缓存 $`M_{\text{inactive\_file}}`$、硬驱逐水线 $`M_{\text{hard}}`$（均以 `GiB` 计），则 Kubelet 工作集、可用量与安全边际为 [[18]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)：

$$
M_{\text{ws}} = M_{\text{used}} - M_{\text{inactive\_file}}, \qquad M_{\text{avail}} = M_{\text{total}} - M_{\text{ws}}, \qquad M_{\text{margin}} = M_{\text{avail}} - M_{\text{hard}}
$$

- **② 物理口径**：Kubelet 拒绝把活跃热页缓存 `active_file` 算作可回收内存 [[18]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。如下图所示，`128 GiB`（`128`）节点已用 `118 GiB`（`118`）、未分配空闲 `10.0 GiB`（`128 - 118`）、`inactive_file` `14.0 GiB` 时，`WorkingSet` 为 `104.0 GiB`，`available` 为 `24.0 GiB`，距硬驱逐线 `4.0 GiB` 尚有 `+20.0 GiB` 余量；但若全表扫描把冷缓存提拔为 `active_file`，无需新增匿名页即可瞬间吞掉 `14.0 GiB` 边际。

![104.0 GiB 工作集决定驱逐线，32.00 GiB 锁页焊死底盘](assets/22-system-arithmetic/fig-06.svg)

- **③ 适用与失效边界**：无 Swap 节点上 `tmpfs`（`emptyDir: Memory`）计入 `shmem` 永不进 `inactive_file`；Kubelet 驱逐存在秒级采样延迟，瞬时上涨超 `+20.0 GiB` 会直接触发内核同步 OOM Killer 抢跑杀进程。
- **④ 复算与输出**（见 [SYS-11](./11-cgroups-v2-psi.md)、[SYS-15](./15-kubelet-qos-eviction.md)）：

```bash
$ python3 tools/arith.py evict 128 118 14 4
WorkingSet 104.0 GiB, available 24.0 GiB, margin +20.0 GiB
```

### 6.2 AI 节点多卡 DataLoader 锁页内存总量（`pinned`）

- **① 数学表达式**：设单机挂载加速卡数 $`G \ge 1`$、每卡异步加载子进程数 $`W \ge 0`$、每进程常驻锁页缓冲 $`B_{\text{MiB}}`$（`MiB`），按多卡多 Worker 缓冲容量线性累加，全机锁页内存总量（`GiB`）为：

$$
M_{\text{pinned}} = \frac{W \times B_{\text{MiB}} \times G}{1024}
$$

- **② 物理口径**：PyTorch `DataLoader` 开启 `pin_memory=True` 后将主机张量放入锁页内存以加速 H2D 传输 [[19]](https://pytorch.org/docs/stable/data.html#memory-pinning)；底层由 CUDA 驱动固定物理页帧供 PCIe DMA 直读（不等价于 `mlock()`、也不会像 `mlock()` 那样移入内核 `Unevictable` LRU 链表，但同样不可被 `kswapd` 换出回收）。`8` 卡机每卡开 `8` 个进程、每进程持 `512 MiB` 锁页池，即锁定 `32.00 GiB` 不可回收底盘（见上图底层红色层）。
- **③ 适用与失效边界**：PyTorch 缓存分配器按历史最大 Batch 峰值驻留锁页块；容量规划还须额外加上 RDMA 网卡 `ibv_reg_mr` 与 NCCL 锁定的 `8–24 GiB` 物理内存。
- **④ 复算与输出**（见 [SYS-18](./18-ai-node-architecture.md)）：

```bash
$ python3 tools/arith.py pinned 8 512 8
host locked (pinned) RAM 32.00 GiB
```

---

## 第 7 章 · 第七组：大模型训练状态体积、落盘停顿与集群 MTBF 寻优（`ckpt` / `mtbf`）

百卡至万卡同步训练集群中，状态体积与串联故障率共同锁定了检查点工程的生死线。

### 7.1 混合精度 AdamW 全量状态体积与同步落盘耗时（`ckpt`）

- **① 数学表达式**：设参数量为 $`\Phi_{\text{B}}`$（十亿，$`10^9`$）、每参数状态字节数 $`b_{\text{param}}`$（`B/param`）、存储聚合写带宽 $`B_{\text{storage}}`$（十进制 `GB/s`），则状态十进制体积 $`S_{\text{GB}}`$、二进制体积 $`S_{\text{GiB}}`$ 与同步写停顿 $`T_{\text{write}}`$（`s`）为 [[20]](https://doi.org/10.1109/SC41405.2020.00024)：

$$
S_{\text{GB}} = \Phi_{\text{B}} \times b_{\text{param}}, \qquad S_{\text{GiB}} = \frac{\Phi_{\text{B}} \times 10^9 \times b_{\text{param}}}{1024^3}, \qquad T_{\text{write}} = \frac{S_{\text{GB}}}{B_{\text{storage}}}
$$

- **② 物理口径**：混合精度 AdamW 完整状态含 `2 B`（`BF16` 权重）+ `2 B`（`BF16` 梯度）+ `4 B`（`FP32` 主权重）+ `8 B`（`FP32` 一阶动量与二阶方差）= `16 B/param` [[20]](https://doi.org/10.1109/SC41405.2020.00024)。`70B`（`70`）模型单份全状态达 `1120.0 GB`（折合内存 `1043.1 GiB`），在 `25 GB/s` 持续带宽下同步直写需全集群停顿 `44.80 s`。
- **③ 适用与失效边界**：要求 ZeRO/FSDP 分片去重写出。若数千卡并发创建碎文件打爆并行文件系统元数据节点（MDS），耗时将退化至数分钟；采用「GPU → 宿主机锁页内存 → 异步刷盘」两级流水可将冻结训练步的净暴露时间压至秒级。
- **④ 复算与输出**（见 [SYS-19](./19-ai-storage-checkpoint.md)）：

```bash
$ python3 tools/arith.py ckpt 70 16 25
state 1120.0 GB (1043.1 GiB), write stall 44.80 s
```

### 7.2 千机串联 MTBF 坍缩与 Young-Daly 最优存盘周期（`mtbf`）

- **① 数学表达式**：设同步训练独占节点数 $`N \ge 1`$、单机平均无故障时间 $`\text{MTBF}_{\text{node}}`$（`h`）、单次存盘暴露净开销 $`C`$（`min`），则串联集群 MTBF（`h`）与 Young（1974）一阶最优存盘间隔 $`\tau_{\text{opt}}`$（`min`；Daly 2006 一阶修正式在其基础上减 $`C`$，当 $`C \ll \text{MTBF}_{\text{cluster}} \times 60`$ 时两者接近）为 [[26]](https://doi.org/10.1145/361147.361115) [[21]](https://doi.org/10.1016/j.future.2004.11.016)：

$$
\text{MTBF}_{\text{cluster}} = \frac{\text{MTBF}_{\text{node}}}{N}, \qquad \tau_{\text{opt}} = \sqrt{2 \times C \times \left(\text{MTBF}_{\text{cluster}} \times 60\right)}
$$

- **② 物理口径**：如下图所示，哪怕单机达到 `5` 年（`43800` 小时）才坏一次的高可靠性，串联 `1024` 台节点后集群 MTBF 也会除以 `1024` 坍缩至 `42.77` 小时（`42.77 h`）；将 `70B` 状态（`16 B/param` 计 `1120.0 GB`，`25 GB/s` 直写 `44.80 s`）连同屏障对齐与慢盘长尾的同步端到端暴露开销计为 `C=2 min`（`2` 分钟）时，每隔 `101.3 min` 存盘一次可令「存盘开销 + 故障回滚重算」总损耗最小化（约 `3.95%`；若进一步切为两级异步快照将 `C` 压至数秒，最优间隔与损耗还会大幅下降，见 `SYS-19`）。

![千机集群 MTBF 缩至 42.77 小时，每 101.3 分钟存盘耗损最小](assets/22-system-arithmetic/fig-07.svg)

- **③ 适用与失效边界**：要求无记忆泊松故障且 $`C \ll \text{MTBF}_{\text{cluster}} \times 60`$。当超万卡慢存储导致 $`C`$ 逼近集群 MTBF（记 $`M = \text{MTBF}_{\text{cluster}} \times 60`$）时，一阶式误差显著放大，须改用 Daly（2006）基于指数故障模型推导的高阶微扰修正式 $`\tau_{\text{Daly}} = \sqrt{2 C M}\left[1 + \frac{1}{3}\left(\frac{C}{2M}\right)^{1/2} + \frac{1}{9}\left(\frac{C}{2M}\right)\right] - C`$（$`C < 2M`$，等价于 Lambert $`W_0`$ 精确解）[[21]](https://doi.org/10.1016/j.future.2004.11.016)；工程上仍应配套预热备机池将重调度恢复时长 $`R`$ 压进分钟级以降低故障停机占比。
- **④ 复算与输出**（见 [SYS-19](./19-ai-storage-checkpoint.md)、[SYS-20](./20-gpu-cluster-sre.md)）：

```bash
$ python3 tools/arith.py mtbf 1024 43800 2
cluster MTBF 42.77 h, Young-Daly optimal ckpt every 101.3 min
```

---

## 第 8 章 · 2026 服务器系统延迟量级速查表（从 `0.3 ns` 周期到 TB 落盘）

延续 Jeff Dean 与 Colin Scott 的延迟量级基准 [[22]](https://colin-scott.github.io/personal_website/research/interactive_latency.html)，下图将 2026 服务器横跨 `6` 个数量级的 `10` 个典型节点折算为统一微秒（`μs`）对数坐标，紧接全量级速查表（右列将 `0.3125 ns` 单周期放大为人类直觉的 `1` 秒）：

![从主存访问到微虚机启动，系统关键延迟横跨 6 个数量级](assets/22-system-arithmetic/fig-08.svg)

| 硬件 / 内核关键事件 | 典型量级 / 模型复算值 | 对数图微秒口径 | 拟人尺度（`0.3125 ns` = `1 s`） | 关联算式与篇章 |
|---|---|---|---|---|
| `3.2 GHz` 单核时钟周期 | `0.3125 ns` | `0.0003125 μs` | `1` 秒 | `SYS-01` · `pipeline` |
| `L1d` 缓存命中（`48 KiB`，`4` 周期） | `1.25 ns` | `0.00125 μs` | `4` 秒 | `SYS-01` |
| `L2` 缓存命中（`2 MiB`，`14` 周期） | `4.4 ns` | `0.0044 μs` | `14` 秒 | `SYS-01` |
| 分支预测失误流水线冲刷惩罚 | `15 ns` | `0.015 μs` | `48` 秒 | `SYS-01` |
| `L3` 末级缓存命中（`SYS-01` 典型 `12–20 ns`，大 Mesh 远分片可达 `24 ns`） | `24 ns` | `0.024 μs` | `1.3` 分钟 | `SYS-01`、[SYS-16](./16-colocation-isolation.md) |
| 本地 DDR5 DRAM 随机读（空载） | `80.0 ns` | `0.08 μs` | `4.3` 分钟 | `SYS-06` · `numa` |
| 双路 `50%` 远端混合访存等效时延 | `110.0 ns` | `0.11 μs` | `5.9` 分钟 | `SYS-06` · `numa` |
| 跨路 NUMA 远端 DRAM 随机读 | `140.0 ns` | `0.14 μs` | `7.5` 分钟 | `SYS-06` · `numa` |
| 空系统调用往返（开启 KPTI 典型量级） | `350 ns` | `0.35 μs` | `18.7` 分钟 | `SYS-05` |
| 线程上下文切换 / 轻量 `VM-Exit` | `1.5 μs` | `1.5 μs` | `1.3` 小时 | `SYS-02`、`SYS-07` |
| OverlayFS 单层冷元数据 `stat` | `2.5 μs` | `2.5 μs` | `2.2` 小时 | `SYS-12` · `overlay` |
| 超低延迟 NVMe `4K` 随机裸读（`QD=1`，SLC/SCM 级；常规 TLC 约 `60–100 μs`） | `15 μs` | `15 μs` | `13.3` 小时 | `SYS-04`、`SYS-06` |
| OverlayFS `40` 层冷负查找（注：`C6` 唤醒见 `SYS-01`，`intel_idle` 标称 `133–290 μs`） | `100.0 μs` | `100 μs` | `3.7` 天 | `SYS-12` · `overlay` |
| NVMe `250k IOPS`（`QD=32`）均值时延 | `128.0 μs` | `128 μs` | `4.7` 天 | `SYS-04` · `iops` |
| `85%` 负载 M/M/1 驻留（等待 `283.3 μs`） | `333.3 μs` | `333.3 μs` | `12.3` 天 | `SYS-02` · `mm1` |
| `16` 线程 CFS `200 ms` 配额耗尽窗口 | `12.50 ms` | `12,500 μs` | `1.27` 年 | `SYS-11` · `cfs` |
| CFS 单周期节流停顿窗口 | `87.50 ms` | `87,500 μs` | `8.87` 年 | `SYS-11` · `cfs` |
| Firecracker 微虚机冷启动就绪 | `125 ms` | `125,000 μs` | `12.7` 年 | `SYS-13` |
| `51.20 GiB` 脏页同步墙排空（`1500 MiB/s`） | `34.95 s` | `34,950,000 μs` | `3,544` 年 | `SYS-04` · `dirty` |
| `128 GiB` 虚机 `25 Gbps` 热迁移首轮 | `43.98 s` | `43,980,000 μs` | `4,460` 年 | `SYS-07` · `livemig` |
| `70B` 全状态 `1120.0 GB` 同步落盘 | `44.80 s` | `44,800,000 μs` | `4,543` 年 | `SYS-19` · `ckpt` |

---

## 第 9 章 · Runbook：容量评审与架构估算防翻车 12 条核对清单

架构评审与大促扩容签字前，按下方四维分流树定位 `tools/arith.py` 算式并逐项核对：

![容量评审先拆四维物理硬边界，拒绝按均值拍脑袋扩容](assets/22-system-arithmetic/fig-09.svg)

- [ ] **1. 校验单核 `IPC` 效率**：执行 `perf stat -d -p <PID> -- sleep 10` 并复算 `arith.py pipeline <GHz> <IPC>`。判据：`%Cpu > 80%` 而 `IPC < 0.80` 先治缓存/NUMA 访存停顿；`IPC > 2.5` 伴低 QPS 先查忙等自旋。
- [ ] **2. 大机型扩容前验算 USL 拐点 $`N_{\max}`$**：以 `1–16` 核压测点拟合后跑 `arith.py usl <N> <sigma> <kappa>`。判据：目标核数 $`N > N_{\max}`$（如 `N_max=44` 上 `64` 核）时拆分为多进程绑独立 NUMA 节点，并用 `perf c2c` 消除伪共享。
- [ ] **3. 按 Little 定律留足 `3x` 并发槽位**：运行 `arith.py little <peak_qps> <avg_ms>`（须代入平均驻留时间而非 `p99`）。判据：线程池、连接池与 `io_uring` 队列上限设为稳态均值 $`L`$ 的 `3–5` 倍以吸收 `p99` 抖动，严禁拿均值卡死上限，同时配超时快速熔断。
- [ ] **4. 在线低延迟队列严守 `70%` 水位红线**：运行 `arith.py mm1 <service_us> <util_pct>` 并乘 Kingman 因子 $`(c_a^2+c_s^2)/2`$。判据：日常峰值利用率 `> 70%`（逼近 `85%` 陡峭发散区）立即扩容或限流。
- [ ] **5. 封堵多线程容器 CFS 秒空节流**：核对活跃线程数 $`T`$ 与 `cpu.max`，运行 `arith.py cfs <quota_ms> <period_ms> <T>`。判据：`burn < 25 ms`（如 `12.50 ms`）或线上节流率 `> 1%` 时，收敛 `GOMAXPROCS`/线程池或移除延迟敏感容器 CPU `limit`。
- [ ] **6. `RSS > 64 GiB` 必评 `2 MiB / 1 GiB` 大页**：运行 `arith.py pagetable <rss_gib> 4 1536` 对比 `2048`，虚机叠加 `arith.py ept 4 4`。判据：末级 PTE `> 128 MiB` 或 `dTLB-load-misses > 5%`（虚机最坏 `24` 次访存）时启用静态大页或 `madvise` THP。
- [ ] **7. `>= 128 GiB` 节点改用字节级脏页水线**：运行 `arith.py dirty <avail_gib> 10 20 <flush_mib_s>`。判据：同步墙排空 `drain > 3.0 s`（如 `34.95 s`）时，立即设 `vm.dirty_background_bytes = 536870912`（`512 MiB`）、`vm.dirty_bytes = 2147483648`（`2 GiB`）。
- [ ] **8. 存储选型联审双进制吞吐与闪存磨损寿命**：运行 `arith.py iops` 与 `waf`。判据：拒看 NVMe `iostat %util`；折算写放大后的闪存寿命必须 `>= 5.0` 年（杜绝 `0.64 years` 透支），随机写库必选 `>= 3 DWPD` 盘型并开启定期 `fstrim`。
- [ ] **9. 严控 OverlayFS 层数与 `RAID0` 无冗余风险**：运行 `arith.py overlay <layers> 2.5` 与 `raid0 <N> <bw> <afr>`。判据：容器镜像压在 `<= 20` 层以内；多盘 `RAID0`（如 `8` 盘年故障率 `9.21%`）仅限存放无状态临时缓存。
- [ ] **10. 验算 PCIe 实得载荷、NUMA 亲和与热迁移收敛**：运行 `arith.py pcie`、`numa` 与 `livemig`。判据：DMA 带宽在物理层（如 Gen5 x16 `63.015 GB/s`）上再扣 `10%–15%` TLP 开销；核心服务跨路访存压至 `< 5%`；热迁移确保脏页比 `< 50%`。
- [ ] **11. 对齐 Kubelet `WorkingSet` 并预留 AI 锁页底盘**：运行 `arith.py evict` 与 `pinned <workers> <buf_mib> <gpus>`。判据：节点硬驱逐线 `>= 4 GiB`；训练 Pod 内存限额显式加上全卡 `DataLoader` 锁页池（如 `32.00 GiB`）与 RDMA 注册内存。
- [ ] **12. 按串联 MTBF 与状态体积锁定异步存盘周期**：运行 `arith.py ckpt` 与 `arith.py mtbf`。判据：同步写停顿 `> 15 s`（如 `44.80 s`）必改两级异步快照；存盘间隔锚定在 Young-Daly 最优值（如 `101.3 min`）`±20%` 区间并配热备节点池。

---

## 延伸阅读

- 📎 [SYS-00｜索引｜SRE-System：地图、篇目与阅读路径](./README.md)：按五阶段检索各专题底层机制。
- 📎 [SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)：黄金十分钟分流与故障案例库。
- 📎 [`SRE-Network`](https://zyaochen.github.io/sre-network/)：跨机网络带宽时延积（BDP）、TCP 吞吐上限与 RoCEv2 水线算术。
- 📎 [`从 0 开始 GPU 优化`](https://zyaochen.github.io/zero-to-gpu/)：GPU 算术强度、Roofline 拐点与 Tensor Core MFU 核算。

## 参考文献

[1] Gene M. Amdahl. Validity of the Single Processor Approach to Achieving Large Scale Computing Capabilities (AFIPS, 1967) [https://doi.org/10.1145/1465482.1465560](https://doi.org/10.1145/1465482.1465560)

[2] Neil J. Gunther. Guerrilla Capacity Planning (Universal Scalability Law) (Springer, 2007) [https://doi.org/10.1007/978-3-540-31010-5](https://doi.org/10.1007/978-3-540-31010-5)

[3] Ahmad Yasin. A Top-Down Method for Performance Analysis and Counters Architecture (ISPASS, 2014) [https://doi.org/10.1109/ISPASS.2014.6844459](https://doi.org/10.1109/ISPASS.2014.6844459)

[4] Intel. Intel 64 and IA-32 Optimization Reference Manual (2024) [https://cdrdv2.intel.com/v1/dl/getContent/671488](https://cdrdv2.intel.com/v1/dl/getContent/671488)

[5] John D. C. Little. A Proof for the Queuing Formula: L = λW (Operations Research, 1961) [https://doi.org/10.1287/opre.9.3.383](https://doi.org/10.1287/opre.9.3.383)

[6] J. F. C. Kingman. The Single Server Queue in Heavy Traffic (Proc. Camb. Phil. Soc., 1961) [https://doi.org/10.1017/S0305004100036094](https://doi.org/10.1017/S0305004100036094)

[7] Linux Kernel. CFS Bandwidth Control (sched-bwc) (2024) [https://docs.kernel.org/scheduler/sched-bwc.html](https://docs.kernel.org/scheduler/sched-bwc.html)

[8] Paul Turner et al. CPU Bandwidth Control for CFS (Linux Symposium, 2010) [https://www.kernel.org/doc/ols/2010/ols2010-pages-245-254.pdf](https://www.kernel.org/doc/ols/2010/ols2010-pages-245-254.pdf)

[9] Intel. Intel 64 and IA-32 Architectures Software Developer's Manual, Volume 3 (Vol. 3A Paging & TLB; Vol. 3C VMX & EPT) (2024) [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[10] Linux Kernel. Documentation for /proc/sys/vm/ (2024) [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[11] NVM Express. NVM Express Specifications (NVMe Base Specification) [https://nvmexpress.org/specifications/](https://nvmexpress.org/specifications/)

[12] Xiao-Yu Hu et al. Write Amplification Analysis in Flash-Based Solid State Drives (SYSTOR, 2009) [https://doi.org/10.1145/1534530.1534544](https://doi.org/10.1145/1534530.1534544)

[13] Linux Kernel. Overlay Filesystem (overlayfs) (2024) [https://docs.kernel.org/filesystems/overlayfs.html](https://docs.kernel.org/filesystems/overlayfs.html)

[14] David A. Patterson, Garth Gibson & Randy H. Katz. A Case for Redundant Arrays of Inexpensive Disks (RAID) (SIGMOD, 1988) [https://doi.org/10.1145/50202.50214](https://doi.org/10.1145/50202.50214)

[15] PCI-SIG. PCI Express Base Specification 6.0.1 (2023) [https://pcisig.com/specifications](https://pcisig.com/specifications)

[16] Ulrich Drepper. What Every Programmer Should Know About Memory (2007) [https://people.freebsd.org/~lstewart/articles/cpumemory.pdf](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)

[17] Christopher Clark et al. Live Migration of Virtual Machines (NSDI, 2005) [https://www.usenix.org/legacy/event/nsdi05/tech/full_papers/clark/clark.pdf](https://www.usenix.org/legacy/event/nsdi05/tech/full_papers/clark/clark.pdf)

[18] Kubernetes SIG-Node. Node-Pressure Eviction & WorkingSet Signals (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

[19] PyTorch. Memory Pinning in torch.utils.data (2024) [https://pytorch.org/docs/stable/data.html#memory-pinning](https://pytorch.org/docs/stable/data.html#memory-pinning)

[20] Samyam Rajbhandari et al. ZeRO: Memory Optimizations Toward Training Trillion Parameter Models (SC20, 2020) [https://doi.org/10.1109/SC41405.2020.00024](https://doi.org/10.1109/SC41405.2020.00024)

[21] John T. Daly. A Higher Order Estimate of the Optimum Checkpoint Interval for Restart Dumps (FGCS, 2006) [https://doi.org/10.1016/j.future.2004.11.016](https://doi.org/10.1016/j.future.2004.11.016)

[22] Colin Scott (based on Jeff Dean). Numbers Every Programmer Should Know By Year [https://colin-scott.github.io/personal_website/research/interactive_latency.html](https://colin-scott.github.io/personal_website/research/interactive_latency.html)

[23] Linux Kernel. turbostat(8) — Report processor frequency and idle statistics [https://github.com/torvalds/linux/blob/master/tools/power/x86/turbostat/turbostat.8](https://github.com/torvalds/linux/blob/master/tools/power/x86/turbostat/turbostat.8)

[24] Linux Kernel v6.6. mm/page-writeback.c (dirty_background_ratio, vm_dirty_ratio) [https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c](https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c)

[25] Peter M. Chen, Edward K. Lee, Garth A. Gibson, Randy H. Katz & David A. Patterson. RAID: High-Performance, Reliable Secondary Storage (ACM Computing Surveys, 1994) [https://doi.org/10.1145/176979.176981](https://doi.org/10.1145/176979.176981)

[26] John W. Young. A First Order Approximation to the Optimum Checkpoint Interval (Communications of the ACM, 1974) [https://doi.org/10.1145/361147.361115](https://doi.org/10.1145/361147.361115)

---

上一篇：[SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md) · [目录](./README.md)
