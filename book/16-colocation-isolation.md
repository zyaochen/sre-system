# SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收

> 纯在线集群常面临「CPU 声明 `75%`、实跑均值仅 `18%`」的资源落差，但把离线批处理直接放入波谷节点后，即便用 `cpuset` 绑开独立物理核，共享末级缓存（L3 LLC）、内存控制器（IMC）带宽、跨路 UPI、脏页同步墙与内核共享锁仍会让在线 P99 延迟翻 `2–4 倍`。
> 本篇从硅片共享通路与内核同步点出发，拆解 Intel RDT / AMD PQoS / ARM MPAM 硬隔离、Linux 6.12 `sched_ext` 可编程调度器及 `CPI`/PSI 联动压制与驱逐机制。公开数据核对于 2026 年 12 月。

## 核心结论

- **`cpuset` 绑核与 `cgroups v2` 配额防不住微架构「噪声邻居」，共享 L3 缓存与内存带宽导致在线 P99 翻 `2–4 倍`**。Google Borg 追踪研究（EuroSys 2020）显示生产（prod）级作业的 CPU 实际用量仅约其分配额度的 `30%`（内存约 `65%`），纯在线集群常见「CPU 声明达 `75%`、内存达 `80%`，全天实跑均值仅 `18%` 与 `40%`」的资源剪刀差 [[1]](https://doi.org/10.1145/3342195.3387517) [[2]](https://doi.org/10.1145/2741948.2741964)；直接填入流式离线任务后，即便物理核隔离，离线也会冲刷单 Socket 共享 L3 缓存（如 `64 MiB`）并推高 IMC 带宽排队（如越过 `75%` 拐点），导致在线 `CPI` 明显劣化（后文算例从 `0.80` 升至 `2.50`）[[3]](https://doi.org/10.1145/2749469.2749475) [[4]](https://dl.acm.org/doi/abs/10.1145/2465351.2465388)。
- **Intel RDT（及 AMD PQoS / ARM MPAM）经 `/sys/fs/resctrl` 在硅片层硬切缓存与带宽，但整机 `CLOSID` 仅 `8–16` 个，严禁「一容器一目录」**。用 CAT 位掩码为在线 LS 分配 12 路 L3 中的 `11` 路（`0x7ff`）、将离线 BE 锁在低 `2` 路（`0x003`），再配 MBA（离线限流 `10%–20%`），可把在线本地 DRAM 读延迟锁在 `≤ 90 ns` [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[8]](https://docs.kernel.org/filesystems/resctrl.html)；因硬件 `CLOSID` 稀缺，顶层目录须按 QoS 聚合至 `≤8` 组，单容器建组必报 `ENOSPC`。
- **`SCHED_IDLE` 无法消除同物理核 SMT 争抢，Linux 6.12 主线 `sched_ext` 让内核调度进化为微秒级 BPF 策略**。CFS/EEVDF 下 `SCHED_IDLE` 仅压低权重，遇唤醒批处理或姊妹超线程争抢 ALU/L1d 仍出 `1–4 ms` 毛刺；Core Scheduling（`PR_SCHED_CORE`）虽能用 Cookie 驱逐异类同核线程，却因 `force_idle` 折损超线程算力 [[12]](https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html) [[13]](https://lwn.net/Articles/861251/)。Linux 6.12 合入 `sched_ext`，支持以 eBPF 编写拓扑感知调度器（`scx_layered`、`scx_lavd`），可借 `scx_bpf_kick_cpu()` 快速触发核间抢占踢出离线（微秒级，典型 `5–20 μs` 量级），且配默认 `30 s` 内核看门狗自动卸载并回退原生调度器 [[14]](https://docs.kernel.org/scheduler/sched-ext.html) [[15]](https://lwn.net/Articles/922405/) [[16]](https://github.com/sched-ext/scx)。
- **混部算力回收严禁篡改原生 `requests`，须以独立扩展资源发券并配齐「`1 s` 级 CPI/PSI 探测 → 毫秒级压制 → 秒级驱逐」控制环**。Koordinator 与 Volcano 按在线历史用量包络（可配高分位如 `P95`）扣减节点安全缓冲，签发 `kubernetes.io/batch-cpu` 与 `kubernetes.io/batch-memory`，防止污染 `requests` 令 HPA 失真 [[17]](https://koordinator.sh/) [[18]](https://volcano.sh/en/docs/)。其中 Koordinator 默认回收上限为 CPU `60%` / 内存 `65%`（预留 `40%` / `35%` 缓冲），成熟集群可按需收紧至 `15%`；节点代理每 `1 s` 巡检 PMU `CPI` 与 PSI，检出在线 `CPI > 1.5x` 基线或内存 `some avg10 > 10%` 即毫秒级压降离线 `cpu.max` 与 `MBA`，越过底线则秒级本地驱逐保住在线 SLO（参见 [`SRE-RunBook` SLO 数学规范](https://zyaochen.github.io/sre-runbook/02-slo-math/)）。

本篇将全书四个维度贯通至混部单机底层：执行与调度解决跨 SMT 干扰与 `5–20 μs` 绝对抢占；地址与容量切分 `64 MiB` L3 缓存路数与可回收 WorkingSet；持久化与吞吐管控 IMC 带宽排队与 `20%` 脏页同步墙；隔离与防护将 `resctrl`、`sched_ext` 看门狗与 `CPI2` 驱逐编织成确定性防线。

![纯在线集群声明 75% 却仅跑 18%，混部将实跑拉升至 55%](assets/16-colocation-isolation/fig-01.svg)

| 章节 | 回答的线上问题 | 核心微架构与内核机制 | 首选观测与控制接口 |
|---|---|---|---|
| 第 1 章 · 资源鸿沟与五维干扰 | 为何 `cpuset` 独立绑核后在线 P99 仍翻 `2–4 倍`？ | 潮汐波谷、LLC 冲刷、IMC 排队、UPI、脏页墙、内核共享锁 | `perf stat`、`sar -B`、`lock_stat` |
| 第 2 章 · RDT / PQoS / MPAM | 怎样在硅片层给在线锁住缓存路数与访存带宽？ | RMID/CLOSID、CMT/MBM、CAT 位掩码、MBA 延迟节流 | `/sys/fs/resctrl`、`pqos -m / -e` |
| 第 3 章 · 绝对抢占与 `sched_ext` | 怎样消除同核 SMT 干扰并实现微秒级无损抢占？ | `SCHED_IDLE`、`PR_SCHED_CORE`、Linux 6.12 `sched_ext` | `prctl`、`/sys/kernel/sched_ext/`、`scx_layered` |
| 第 4 章 · 开源混部控制环与驱逐 | 超卖容量怎么算才不毁掉 HPA？干扰突增如何秒级止损？ | `P95` 水位发券、`CPI2` Z-score、PSI 联动压制与分级驱逐 | Koordinator `koordlet`、`memory.pressure` |
| 第 5–6 章 · 故障复盘与 Runbook | 线上混部节点尾延迟劣化怎样十分钟定界止血？ | 三起典型混部故障拆解 + 12 项量化准入与排障清单 | `perf` + `resctrl` + `bpftool` |

---

## 第 1 章 · 云原生资源鸿沟与跨核噪声邻居五维干扰模型

大规模 Kubernetes 生产集群长期面临一道资源利用率剪刀差。Google 对 Borg 集群的两项追踪研究（EuroSys 2015 与 EuroSys 2020）披露，生产（prod）级服务为防御晚高峰潮汐与故障切流（见 [SYS-14](./14-k8s-scheduler-numa.md)、[SYS-15](./15-kubelet-qos-eviction.md)）普遍过度申请配额：2019 追踪中生产级作业实际 CPU 用量仅约其分配额度的 `30%`、内存用量约其分配额度的 `65%`；2015 追踪估算若将生产与非生产拆到独立集群，中位 cell 需多配 `20%–30%` 机器 [[1]](https://doi.org/10.1145/3342195.3387517) [[2]](https://doi.org/10.1145/2741948.2741964)。在典型的纯在线 Kubernetes 集群中，这一剪刀差常表现为 CPU 声明（`requests`）占整机 `75%`、内存声明达 `80%`，全天实跑均值却仅约 `18%` 与 `40%`（示意水位）。超五成已通电折旧的物理核心与内存通道在平峰期空转。

### 1.1 在线潮汐波谷回收与「绑核即隔离」的工程误区

把容忍分钟级延迟的离线尽力型（`BE`）任务（如 C++/Rust 分布式编译、H.265 视频转码、Spark 洗数与特征工程）填入在线波谷，即可把整机 CPU 实跑水位从 `18%` 拉升至 `55%`、内存拉升至 `65%`。这类在离线混部实践（Heracles 实验在守住延迟 SLO 下可将平均整机利用率推至 `90%`）是提升算力密度的标准路径 [[1]](https://doi.org/10.1145/3342195.3387517) [[3]](https://doi.org/10.1145/2749469.2749475)。

然而迈出混部第一步时，多数团队都会撞上反直觉现场：开启 Kubelet `CPU Manager` `static` 策略（见 [SYS-14](./14-k8s-scheduler-numa.md)），用 `cpuset.cpus` 把在线 `LS` 容器钉在 Socket 0 独立物理核 `0–15`、把离线 `BE` 容器分在同 Socket 独立物理核 `16–31`，连超线程姊妹核都不重叠。但一旦离线转码或特征归并在物理核 `16–31` 拉满吞吐，物理核 `0–15` 上在线微服务的 CPU 利用率远未触顶，P99 响应延迟却会翻上 `2–4 倍` [[3]](https://doi.org/10.1145/2749469.2749475) [[5]](https://doi.org/10.1145/2451116.2451125)。

![cpuset 仅隔离核心，离线仍经共享缓存与内存带宽拖垮在线 P99](assets/16-colocation-isolation/fig-02.svg)

`cpuset` 与 `cgroups v2` 仅隔离逻辑核时间片与虚拟页上限，而在多核芯片 Uncore 互连层与单体 Linux 内核内部，独立物理核仍共享五条关键物理通路与同步点 [[3]](https://doi.org/10.1145/2749469.2749475) [[6]](https://doi.org/10.1145/3297858.3304005)：

1. **共享末级缓存（L3 LLC）冲刷**：单 Socket 共享 `64 MiB` L3 的 Intel Xeon（或单 CCD 共享 `32 MiB` L3 的 AMD EPYC）上，同缓存域全核共用一套 L3 数据池。在线 RPC 依赖常驻 L3 的十几兆路由表与字典维持低延迟；而离线流式扫描每秒横扫数十 `GB/s` 冷数据，几毫秒就将 `64 MiB` L3 热线洗空，迫使在线指针解引用全部坠入 `80 ns` 本地 DRAM。
2. **集成内存控制器（IMC）带宽排队饱和**：同 Socket 全核共享 DDR4/DDR5 通道与 IMC 读写队列（RPQ/WPQ）。离线向量流式读写将单 Socket 带宽打至 `> 85%` 时，IMC 队列指数级膨胀，在线访存请求在控制器门口排起数百纳秒长队 [[3]](https://doi.org/10.1145/2749469.2749475)。
3. **跨 Socket 互连（UPI / Infinity Fabric）拥塞**：离线若未绑本地 NUMA 内存（见 [SYS-06](./06-numa-pcie-iommu.md)），跨路访存会塞满 UPI 链路，拖慢在线跨路读取与网卡 DMA Snoop，令远端延迟从 `140 ns` 恶化至 `300 ns` 以上。
4. **内核全局脏页回写同步墙**：离线短时间倾倒数十 `GiB` 临时文件触及 `vm.dirty_ratio`（默认可用内存 `20%`，见 [SYS-04](./04-vfs-block-nvme.md)）时，VFS 在 `balance_dirty_pages()` 中强制所有普通文件 `write()` 线程（含在线写本地日志）转入同步刷盘阻塞。
5. **内核共享锁争抢（Zone Lock / `lru_lock` / Slab / VFS 锁）**：重型编译每秒数千次 `fork`/`exit` 与高频页分配密集冲击 Buddy 分配器 `zone->lock`、内存回收 `lruvec->lru_lock` 及 VFS dentry/inode 锁，借内核态争抢波及同机在线容器。注意 `mmap_lock` 属各进程独立 `mm_struct` 的可睡眠读写信号量，仅在同进程内部或外部探针扫描该在线进程 `/proc/<pid>/smaps` 时引发争抢，不跨进程直接传染。

### 1.2 微架构退化算术：从 `CPI` 翻三倍到脏页同步墙（`tools/arith.py` 复算）

要把「离线干扰」从定性抱怨变成可精确触发刹车的工程指标，必须算清两条底层算术：一条是 Google `CPI2` 论文（Zhang et al., EuroSys 2013）确立的每条指令时钟周期数（`CPI`）退化率 [[4]](https://dl.acm.org/doi/abs/10.1145/2465351.2465388)，另一条是内存控制器与脏页队列的排队阻塞时间。

先看单核流水线吞吐退化。假设在线核心微服务运行在稳定主频 `3.2 GHz` 的物理核上（如 [SYS-01](./01-cpu-cache-hw.md) 所述，单周期 `0.3125 ns`）。在无离线干扰的纯净基线下，在线工作集（约 `24 MiB`）高度命中 `64 MiB` L3 缓存，实测退休效率 `IPC = 1.25`；当同 Socket 离线批处理启动后，L3 未命中率暴增叠加 IMC 内存通道排队，在线核心绝大部分周期卡在 ROB 队头空等内存返回，实测 `IPC` 跌至 `0.40`。用全书配套脚本 `tools/arith.py` 复算混部前后的单核有效指令吞吐：

```bash
# 纯在线稳态基线：3.2 GHz，L3 命中良好，IPC = 1.25
$ python3 tools/arith.py pipeline 3.2 1.25
cycle 0.3125 ns, CPI 0.80, throughput 4.00 GIPS

# 离线冲刷 L3 + 打满内存带宽后：同核同频 3.2 GHz，IPC 跌至 0.40
$ python3 tools/arith.py pipeline 3.2 0.40
cycle 0.3125 ns, CPI 2.50, throughput 1.28 GIPS
```

这组对比具有很强的迷惑性：在 Prometheus 采集的 `container_cpu_usage_seconds_total` 上，在线容器在干扰前后的核心占用率都显示为忙碌。但在硅片内部，单条指令耗费的时钟周期 `CPI` 从 `0.80` 升至 `2.50`（膨胀 `3.125 倍`），单核每秒真实退休的指令数从 `4.00 GIPS` 跌至 `1.28 GIPS`。若单次在线 RPC 请求平均需要执行 $`4 \times 10^6`$ 条机器指令，纯 CPU 核内执行耗时便从 $`4 \times 10^6 / 4.00\text{ GIPS} = 1.00\text{ ms}`$ 直接拉长至 `3.125 ms`，再叠加服务队列自身的排队效应，客户端看到的 P99 延迟轻易翻上 `2–4 倍`。

再看离线落盘触发的脏页同步回写墙算术。设一台 `256 GiB` 可用内存的混部节点维持默认内核参数 `vm.dirty_background_ratio = 10`（`10%` 唤醒后台 `flusher` 线程）、`vm.dirty_ratio = 20`（`20%` 触发前台同步写阻塞墙），本地单盘 NVMe 给回写队列分配的实际落盘带宽为 `1500 MiB/s`：

```bash
# 256 GiB 可用内存，10% 后台水线，20% 同步阻塞墙，1500 MiB/s 回写速率
$ python3 tools/arith.py dirty 256 10 20 1500
bg wakeup 25.60 GiB, sync wall 51.20 GiB, drain 34.95 s
```

一旦离线 Shuffle 或编译归档任务以 `1500 MiB/s` 以上的速率向页缓存写入临时文件，跨过 `25.60 GiB` 后台水线后继续冲顶至 `51.20 GiB` 同步墙（全排空需 `34.95 s`），任何未开启 `O_DIRECT`、偶发调用 `write()` 写几百字节访问日志的在线线程都会在 VFS 层被挂起陪跑。此外还要计入跨 Socket 远端内存访问惩罚：本地为 `80 ns`、跨 UPI 远端为 `140 ns`，若离线挤占本地页迫使在线 `50%` 内存落到远端 Socket，`python3 tools/arith.py numa 80 140 50` 给出平均访存延迟升至 `110.0 ns`（慢 `1.38x`）。因此，纯靠 `cpuset` 绑核的朴素混部无法撑住生产流量。

---

## 第 2 章 · 微架构硬件隔离：Intel RDT / AMD PQoS / ARM MPAM 与 `resctrl`

既然 `cgroups` 管不到硅片 L3 替换策略与内存控制器速率，现代处理器直接把微架构级阀门做进了硬件：Intel 引入资源导向技术（RDT） [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)，AMD EPYC 实现寄存器兼容的 PQoS [[10]](https://docs.amd.com/v/u/en-US/56375_1.03)，ARM Neoverse 定义了 MPAM 规范 [[11]](https://developer.arm.com/documentation/ddi0598/latest/)。Linux 将其统一挂载于 `/sys/fs/resctrl` [[8]](https://docs.kernel.org/filesystems/resctrl.html)。

### 2.1 `RMID` 与 `CLOSID`：硅片怎样认出当前指令属于哪个容器？

当 `MOV` 指令穿透私有 `L2` 抵达共享 `L3` 与 `IMC` 时，硅片看不见 `task_struct`，全靠逻辑核私有寄存器 `IA32_PQR_ASSOC`（MSR `0x0c8f`）随路染色 [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)：

![resctrl 将 QoS 映射为 CLOSID，在硅片层硬隔离缓存与带宽](assets/16-colocation-isolation/fig-03.svg)

- **双标号绑定**：`IA32_PQR_ASSOC` 高 `32` 位存控制组标号 `CLOSID`，低 `32` 位中的低位字段存监控标号 `RMID`（Intel 规范占低 `10` 位 `9:0`，其余位保留）。将线程 TID 写入 `/sys/fs/resctrl/<group>/tasks` 后，内核在上下文切换热路径 `__resctrl_sched_in()` 中维护每核缓存 `pqr_state`，仅当新旧线程的 `CLOSID` 或 `RMID` 发生变化时才执行一条 `WRMSR` 更新该寄存器 [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[8]](https://docs.kernel.org/filesystems/resctrl.html)。
- **硬件计量与门控**：出核访存包自动携带双标号。CMT / MBM 按 `RMID` 统计实时 L3 占用（`llc_occupancy`）及本地/总内存带宽（`mbm_local_bytes` / `mbm_total_bytes`）[[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[9]](https://github.com/intel/intel-cmt-cat)；CAT / MBA 按 `CLOSID` 查掩码表与节流表，执行缓存路隔离与访存延迟注入。

### 2.2 CAT（缓存分配技术）位掩码算术与 L3 路隔离实战

服务器 L3 采用组相联结构（如 `12` 路、`64 MiB`）。开启 CAT 后，每个 `CLOSID` 对应一段容量位掩码（CBM），每比特映射「1 路（Way）」容量 [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[8]](https://docs.kernel.org/filesystems/resctrl.html)。以单 Socket `12` 路 L3（全掩码 `0xfff`，连续置 `1`）为例：默认根组为 `0xfff`；经 `resctrl` 切分后，给在线组 `ls_online` 配 `0x7ff`（第 `0`–`10` 共 `11` 路，最高路留给系统组；也可配零交集的 `0xffc`），将离线组 `be_batch` 锁死在最低 `2` 路 `0x003`（`16.7%` 容量）。离线每秒扫 `50 GB` 冷帧也只能在低 `2` 路自我覆盖，在线高 `9` 路热数据完全免疫 [[3]](https://doi.org/10.1145/2749469.2749475) [[8]](https://docs.kernel.org/filesystems/resctrl.html)。

在生产 Linux 节点上挂载并检视 `/sys/fs/resctrl` 硬件能力的完整排障与配置命令如下：

```bash
# 1. 核查 CPU 硬件支持的 RDT 特性标志（cat_l3 / cqm_llc / cqm_mbm_local / mba）
$ grep -oE 'rdt_a|cat_l3|cdp_l3|cqm_llc|cqm_mbm_total|cqm_mbm_local|mba' /proc/cpuinfo | sort -u
cat_l3
cdp_l3
cqm_llc
cqm_mbm_local
cqm_mbm_total
mba
rdt_a

# 2. 挂载 resctrl 伪文件系统并读取硬件掩码宽度与 CLOSID 槽位上限
$ mount -t resctrl resctrl /sys/fs/resctrl
$ head -n 1 /sys/fs/resctrl/info/L3/cbm_mask \
            /sys/fs/resctrl/info/L3/min_cbm_bits \
            /sys/fs/resctrl/info/L3/num_closids \
            /sys/fs/resctrl/info/MB/min_bandwidth \
            /sys/fs/resctrl/info/MB/bandwidth_gran
==> /sys/fs/resctrl/info/L3/cbm_mask <==
fff
==> /sys/fs/resctrl/info/L3/min_cbm_bits <==
1
==> /sys/fs/resctrl/info/L3/num_closids <==
16
==> /sys/fs/resctrl/info/MB/min_bandwidth <==
10
==> /sys/fs/resctrl/info/MB/bandwidth_gran <==
10
```

上述输出直接给出了硅片物理边界：当前 CPU 单 Socket L3 掩码全集为 `fff`（`12` 路），最少可切 `1` 路，整机硬件 `num_closids` 上限为 `16`（部分老款 Xeon 甚至仅有 `8` 个，合称 `8–16` 个硬件控制槽位），而 MBA 内存带宽限制步长为 `10%`、最低可压至 `10%`。

### 2.3 MBA（内存带宽分配）排队拐点算术与 `CLOSID` 耗尽陷阱

相比 L3 缓存冲刷，内存带宽饱和是混部环境的隐蔽风险：许多大内存指针跳跃或流式拷贝负载即便把离线锁在 `0x003` 两路 L3 内，离线线程每次 L3 Miss 依然会向集成内存控制器（IMC）发射真实的 DRAM 读写请求。

为什么单 Socket 内存带宽一旦越过 `75%`，在线服务的访存延迟会急剧上升？按排队论经典的 M/M/1 队列驻留时间公式（见 [SYS-22](./22-system-arithmetic.md)），设内存通道空载基础读延迟为 $`T_0 = 80\text{ ns}`$、总线带宽利用率为 $`\rho \in [0, 1)`$，则计入 IMC 队列等待的平均访存延迟 $`T(\rho)`$ 为：

$$
T(\rho) = \frac{T_0}{1 - \rho}
$$

当纯在线服务独占 Socket 时，带宽利用率仅 $`\rho = 0.10 \sim 0.20`$，按上式估算平均访存延迟平缓维持在 `88.9 ns`–`100.0 ns` 之间；而当同 Socket 的离线流式扫描并发核数从 `4 核`、`8 核`、`16 核` 逐步扩至 `24 核` 与 `32 核` 时，总带宽利用率直扑 `75%`（$`1/(1-0.75) = 4\times`$，即 `320 ns`）乃至 `85%`（$`80 / 0.15 \approx 533.3\text{ ns}`$）。

![离线并发扫满内存带宽后，在线访存延迟从 88 ns 飙至 533 ns](assets/16-colocation-isolation/fig-04.svg)

参照 Intel Memory Latency Checker（MLC）带宽-延迟曲线形态与上述 M/M/1 排队模型构造示意算例，同 Socket 离线扫描核数扩展时两组配置的在线本地 DRAM 读延迟趋势如下：

- **无 MBA 限流**：离线 `4 核` 时在线读延迟约 `88 ns`，`8 核` 升至 `112 ns`，`16 核` 爬升至 `185 ns`；扩到 `24 核` 冲破 `75%` 拐点时按模型跳变至 `320 ns`，`32 核` 打满至 `85%` 时升至 `533 ns`。
- **开启 `MBA=10%` 节流**：Intel MBA 在每个核心私有 `L2` 出口与共享互连网格（Mesh/Ring）入口之间串联了硬件可编程请求速率控制器（Programmable Request Rate Controller） [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)。AMD PQoS MBA 与 ARM MPAM `MBW_MAX` 则直接按带宽配额限流，其中 AMD 在 `resctrl` 中以 `1/8 GB/s` 为步长设定上限，而不采用延迟节流模型 [[10]](https://docs.amd.com/v/u/en-US/56375_1.03) [[11]](https://developer.arm.com/documentation/ddi0598/latest/)。为离线 `CLOSID` 写入 `MB:0=10;1=10`（限制在最高 `10%` 带宽配额，常规混部按敏感度设在 `10%–20%`）后，硬件自动对离线核心的 L2 Miss 请求注入背压延迟，将整颗 Socket 的总带宽压在 `55%` 以下线性区。即便离线开满 `4 核`、`8 核`、`16 核`、`24 核` 直至 `32 核`，该示意算例下在线核心 DRAM 读延迟仍可控制在 `82 ns`、`84 ns`、`86 ns`、`88 ns`、`90 ns`，全程守在 `≤ 90 ns` 安全红线内。

```bash
# 3. 创建聚合 QoS 控制组（严禁每 Pod 建目录！全机按 LS / BE 聚合收敛至 ≤8 组）
$ mkdir -p /sys/fs/resctrl/ls_online /sys/fs/resctrl/be_batch

# 4. 为双路 NUMA（Socket 0 与 Socket 1）同时下发 CAT 缓存掩码与 MBA 内存带宽比例
# 在线组：11 路 L3 (0x7ff)，100% 不限内存带宽
$ echo -e "L3:0=7ff;1=7ff\nMB:0=100;1=100" > /sys/fs/resctrl/ls_online/schemata
# 离线组：锁死低 2 路 L3 (0x003)，内存带宽压制在 10%
$ echo -e "L3:0=003;1=003\nMB:0=10;1=10"   > /sys/fs/resctrl/be_batch/schemata

# 5. 递归读取离线 slice 下各叶子容器 cgroup 的线程 TID，批量刷入 resctrl 的 tasks 接口并实时观测 CMT/MBM
$ find /sys/fs/cgroup/kubepods.slice/kubepods-besteffort.slice -name cgroup.threads -exec cat {} + \
  | xargs -n1 -I{} sh -c 'echo {} > /sys/fs/resctrl/be_batch/tasks 2>/dev/null || true'

# 6. 使用 intel-cmt-cat 工具包 pqos 实时观测各组 IPC、LLC 未命中、L3 占用(KB)与本地/远端带宽(MB/s)
$ pqos -m "all:[0-15],[16-31]" -t 5
TIME 2026-12-03 02:15:04
     CORE    IPC      MISSES     LLC[KB]   MBL[MB/s]   MBR[MB/s]
   0-15     1.24        182k    53248.0      4820.5       112.0
  16-31     0.38       4910k     9216.0      6140.2        85.4
```

生产红线警示（`CLOSID` 槽位耗尽 `ENOSPC`）：在 `/sys/fs/resctrl` 顶层每执行一次 `mkdir`，内核就会消耗 `1` 个稀缺硬件 `CLOSID`；而在 `mon_groups/` 子目录下创建监控组则只消耗数量充裕得多的 `RMID`（通常有 `128–512` 个）[[8]](https://docs.kernel.org/filesystems/resctrl.html)。一旦自研容器运行时 Hook 错误地「每启动一个 Pod 就 `mkdir /sys/fs/resctrl/pod-<uid>`」，第 `16` 个（或在 8 槽位机器上第 `8` 个）Pod 启动时内核将直接返回 `ENOSPC`（No space left on device），导致后续上线的所有离线容器落回根组 `0xfff / MB=100%` 裸奔。正确架构必须只建 `ls_guaranteed`、`ls_burstable`、`be_batch` 等 `3–5` 个静态控制组（严格 `≤8` 组），若需按单容器统计 `llc_occupancy` 与 `mbm_local_bytes`，只允许在对应控制组的 `mon_groups/` 下创建纯 `RMID` 监控子目录。

---

## 第 3 章 · CPU 绝对抢占与 Linux 6.12 主线革命 `sched_ext`（BPF 调度器）

用 CAT 与 MBA 封堵了硅片缓存与内存总线漏斗后，计算节点若想把碎片化的超线程算力与短波谷也吃干榨净（即分时共享物理核混部，而非死板切半物理核静态隔离），立即会撞上第二道高墙：当在线 RPC 网络包触发软中断唤醒工作线程时，Linux 内核调度器能否在微秒级把正霸占核心的离线线程干净踢走？

### 3.1 为什么 `SCHED_IDLE` 救不了尾延迟？SMT 超线程与抢占陷阱

Kubernetes 默认给 `BestEffort` Pod 赋最低权重（cgroups v2 `cpu.weight = 1`，见 [SYS-11](./11-cgroups-v2-psi.md)），不少混部方案还以 `chrt -i 0` 将离线设为 `SCHED_IDLE`。但压测表明，单靠 CFS 或 EEVDF（见 [SYS-02](./02-process-scheduler.md)）配 `SCHED_IDLE`，在线服务仍会爆出 `1–4 ms` 毛刺：

![sched_ext 将离线抢占延迟压至 5–20 μs，并支持 BPF 秒级热加载](assets/16-colocation-isolation/fig-05.svg)

1. **`SCHED_IDLE` 仍参与公平类调度计算**：在 `sched_fair` 内，`SCHED_IDLE` 权重为 `3`（`nice 0` 为 `1024`）。在 `wakeup_preempt` 唤醒判定、跨核迁移或离线处于内核不可抢占临界区（未开全抢占等 `cond_resched()`）时，在线唤醒仍会遭遇毫秒级等待。
2. **同物理核超线程（SMT）端口争抢无视调度权重**：物理核开启超线程暴露两个逻辑核（如 `cpu0` 与 `cpu32`）。当在线跑在 `cpu0`、`SCHED_IDLE` 离线 AVX 线程跑在姊妹核 `cpu32` 时，两者在硅片内逐周期争抢同一套译码器、保留站、`8–12` 个执行端口、`48 KiB` `L1d` 与一级 `dTLB` [[3]](https://doi.org/10.1145/2749469.2749475) [[12]](https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html)，把同核在线线程 `CPI` 顶高 `1.5x`–`2.2x`。
3. **内核锁优先级反转**：若 `SCHED_IDLE` 线程持有 ext4 `jbd2` 句柄或内存锁后被踢下核且迟迟拿不到时间片释放锁，会反向阻塞等锁的高优在线线程。

### 3.2 内核 Core Scheduling（`PR_SCHED_CORE`）：同核 SMT 驱逐与算力折损

为根治同物理核 SMT 侧信道与微架构强干扰，Linux 5.14 合入了 Core Scheduling [[12]](https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html) [[13]](https://lwn.net/Articles/861251/)。进程组通过 `prctl(PR_SCHED_CORE, ...)` 绑定 `64` 位 Core Cookie，调度器跨姊妹核选任务时强制核级仲裁：仅相同 Cookie 的线程允许同物理核并发。默认 Cookie 为 `0` 的线程彼此互信、可同核并发，但不能与任意非零 Cookie 线程同核；当在线线程登上 `cpu0` 而就绪队列仅有离线线程时，内核发 IPI 驱逐 `cpu32` 上的离线任务并令 `cpu32` 运行 `force_idle`，把整颗物理核流水线与 `L1/L2` 独享交给 `cpu0` [[12]](https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html)。

```bash
# 查看物理核超线程姊妹配对并为在线服务创建独立 Core Cookie
$ cat /sys/devices/system/cpu/cpu0/topology/thread_siblings_list
0,32
$ coresched new -d $(pgrep -o redis-server)
$ coresched get -s $(pgrep -o redis-server)
cookie of pid 41820 is 0xffff889044a1c800
```

Core Scheduling 借助跨核 IPI 驱动同核互斥（工程实测抢占开销常在百微秒量级），但跨核锁 `sched_core_lock` 有并发开销，且静态互斥频繁触发 `force_idle` 会明显折损超线程吞吐（轻载或异类混跑时甚至低于关闭 SMT）；过去若想定制动态抢占策略，只能维护私有内核补丁分支。

### 3.3 Linux 6.12 主线里程碑：`sched_ext`（`CONFIG_SCHED_CLASS_EXT`）可编程调度器

Linux 6.12 主线内核正式并入可扩展调度类 `sched_ext`（`CONFIG_SCHED_CLASS_EXT`） [[14]](https://docs.kernel.org/scheduler/sched-ext.html) [[15]](https://lwn.net/Articles/922405/)，支持全量接管非实时任务或部分接管（`SCX_OPS_SWITCH_PARTIAL`）。借助 eBPF `struct_ops`，团队无需重编内核即可用 C/Rust 热加载拓扑感知混部调度器，例如开源 `sched-ext/scx` 的 `scx_layered`、`scx_lavd` 与 `scx_rusty` [[16]](https://github.com/sched-ext/scx)：

![sched_ext 经 kick_cpu 微秒级踢出离线，看门狗 30 s 超时自动回退](assets/16-colocation-isolation/fig-06.svg)

1. **分层派发队列（DSQ）**：除每核 `SCX_DSQ_LOCAL` 与 `SCX_DSQ_GLOBAL` 外，可按每个 LLC 域和 QoS 层级调用 `scx_bpf_create_dsq()` 建独立队列 [[14]](https://docs.kernel.org/scheduler/sched-ext.html)，在线 DSQ 恒先于离线消费，摆脱 `vruntime` 纠缠。
2. **微秒级选核与 `scx_bpf_kick_cpu`**：在线唤醒触发 `ops.select_cpu()` 时，优先命中有全空物理核（`scx_bpf_get_idle_smtmask()`）的同 LLC 核心；若无全空核，立即锁定跑离线的核心调用 `scx_bpf_kick_cpu(cpu, SCX_KICK_PREEMPT)` 发射重调度 IPI，在微秒级（典型 `5–20 μs` 量级）踢走离线切入在线 [[14]](https://docs.kernel.org/scheduler/sched-ext.html) [[16]](https://github.com/sched-ext/scx)。
3. **`30 s` 看门狗无损回退**：除 eBPF Verifier 静态校验外，内核软件看门狗（`scx_watchdog_work`）持续巡检。任何可运行线程饥饿超默认 `30 s` 或触发 `scx_bpf_error()`，内核即自动原子卸载 BPF 调度器并将全部任务无损迁回原生 EEVDF [[14]](https://docs.kernel.org/scheduler/sched-ext.html) [[15]](https://lwn.net/Articles/922405/)。

在搭载 Linux `6.12+` 内核的混部节点上，使用开源 `scx_layered` 为在线与离线 cgroup 配置两层硬抢占调度的实战操作如下：

```bash
# 1. 确认 Linux 6.12+ 内核已开启 CONFIG_SCHED_CLASS_EXT 并查看当前状态
$ uname -r && cat /sys/kernel/sched_ext/state
6.12.8-prod-x86_64
disabled

# 2. 编写 scx_layered 分层配置（matches 为二维数组 [OR[AND]]，末层须为兜底空匹配 [[]]，cpus_range 表示分配核数上下界）
$ cat <<'EOF' > /etc/scx_layered_coloc.json
[
  {
    "name": "ls_online_tier",
    "matches": [[{ "CgroupPrefix": "kubepods.slice/kubepods-guaranteed.slice/" }],
                [{ "CgroupPrefix": "kubepods.slice/kubepods-burstable.slice/" }]],
    "kind": { "Confined": { "cpus_range": [1, 64], "util_range": [0.0, 0.85], "preempt": true, "preempt_first": true } }
  },
  {
    "name": "be_batch_tier",
    "matches": [[{ "CgroupPrefix": "kubepods.slice/kubepods-besteffort.slice/" }]],
    "kind": { "Open": { "preempt": false } }
  },
  {
    "name": "normal",
    "matches": [[]],
    "kind": { "Open": {} }
  }
]
EOF

# 3. 热加载 BPF 调度器并验证状态（配置文件以 f: 或 file: 前缀作位置参数传入；Ctrl+C 退出或进程崩溃时内核无损切回 EEVDF）
$ scx_layered f:/etc/scx_layered_coloc.json &
$ cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops
enabled
layered

# 4. 用 bpftool 核验已挂载的 sched_ext struct_ops 实例
$ bpftool struct_ops show
14: layered         sched_ext_ops
```

有了 `sched_ext`，混部平台升级抢占算法从「提前三个月灰度重装全集群内核镜像」变成了「DaemonSet 滚动更新一个几兆大小的 `scx` 用户态二进制」，一旦灰度的在线 P99 指标有异动，`kill` 掉守护进程即可在毫秒级切回主线 EEVDF。

---

## 第 4 章 · 开源混部控制环（Koordinator / Volcano / Katalyst）与 CPI 异常驱逐

配齐单机 `resctrl` 与 `sched_ext` 后，千节点集群规模化回收算力还需控制面动态发券加节点本地止损。CNCF Koordinator [[17]](https://koordinator.sh/)、Volcano [[18]](https://volcano.sh/en/docs/) 与开源 Katalyst [[21]](https://gokatalyst.io/) 沉淀了标准两级架构。

### 4.1 动态超卖容量算术：双轨扩展资源发券与 HPA 防污染设计

若直接用 Webhook 把在线 Pod 原生 `requests.cpu` 从 `16` 核改小为实跑 `4` 核，会立即引发两类事故：一是原生 HPA 失真触发误扩容，因为 HPA 按 `实跑 / requests` 计算利用率，缩减分母会让利用率从 `25%` 虚高至 `100%`；二是破坏 `Guaranteed` 等级（`requests == limits`，见 [SYS-15](./15-kubelet-qos-eviction.md)）导致失去静态绑核。

开源混部引擎采用双轨扩展资源模型化解该矛盾 [[17]](https://koordinator.sh/) [[18]](https://volcano.sh/en/docs/) [[21]](https://gokatalyst.io/)：保持在线原生 `requests` 不变，节点代理按滑动窗口统计整机在线真实用量包络（可配高分位如 `P95`），再扣减整机容量安全缓冲。成熟集群缓冲可按经验设为 `15%`，Koordinator 默认则留 `40%` CPU 与 `35%` 内存余量。差值封装为独立扩展资源上报调度面。Koordinator 与 Volcano 使用 `kubernetes.io/batch-cpu` 和 `kubernetes.io/batch-memory`，Katalyst 则上报至 CNR 的 `katalyst.kubewharf.io/reclaimed_millicpu` 与 `reclaimed_memory`：

$$
C_{\text{batch}} = \max\!\Big(0,\; C_{\text{allocatable}} \times (1 - \beta_{\text{safety}}) - U_{\text{online, P95}} - C_{\text{system}}\Big)
$$

以 `64` 核、`256 GiB` 内存节点为例：在线原生声明 `48` 核（`75%`），但 `24` 小时实跑 `P95` 仅 `14` 核，系统预留 `2` 核，扣 `15%`（`9.6` 核）缓冲后可签发 $`64 \times 0.85 - 14 - 2 = 38.4`$ 核（`38,400` 单位 `batch-cpu`）。内存侧设当前 `used = 210 GiB`、冷文件缓存 `inactive_file = 30 GiB`、硬驱逐线 `8 GiB`（见 [SYS-15](./15-kubelet-qos-eviction.md)），用 `tools/arith.py` 复算：

```bash
# 256 GiB 总量，210 GiB 已用，30 GiB 非活跃文件缓存，8 GiB 硬驱逐水线
$ python3 tools/arith.py evict 256 210 30 8
WorkingSet 180.0 GiB, available 76.0 GiB, margin +68.0 GiB
```

在 `+68.0 GiB` 驱逐裕量上再扣 `15%`（`38.4 GiB`）突发缓冲，仍可安全签发 `29.6 GiB` `batch-memory`，全程零污染在线 `requests`。

### 4.2 基于 `CPI2` 与 PSI 的毫秒级动态压制及秒级分级驱逐

静态 `P95` 发券无法抵御突发流量洪峰或恶意离线带宽冲刷。从 Google Heracles（Lo et al., ISCA 2015）[[3]](https://doi.org/10.1145/2749469.2749475)、PARTIES（ASPLOS 2019）[[6]](https://doi.org/10.1145/3297858.3304005)、`CPI2`（Zhang et al., EuroSys 2013）[[4]](https://dl.acm.org/doi/abs/10.1145/2465351.2465388) 到 Koordinator / Volcano，单节点内部均设有不依赖 API Server 的本地硬实时控制环。

![混部引擎按 P95 水位动态发券，借 CPI 与 PSI 闭环秒级止损](assets/16-colocation-isolation/fig-07.svg)

守护进程以 `1 s` 周期轮询两路信号。一是经 `perf_event_open` 采在线 cgroup 实时 `CPI`，对比纯净基线均值 $`\mu_{\text{CPI}}`$ 与标准差 $`\sigma_{\text{CPI}}`$ 求 Z-score [[4]](https://dl.acm.org/doi/abs/10.1145/2465351.2465388)。若在线 `CPI > 1.5x` 基线且伴随 `LLC-load-misses` 突增 `> 2x` 或单路内存带宽 `> 75%`，即锁定微架构干扰；二是读取 cgroups v2 PSI 水线（见 [SYS-11](./11-cgroups-v2-psi.md)）[[19]](https://docs.kernel.org/accounting/psi.html) [[20]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，监控 `some avg10 > 10%` 实质停顿。

![五维共享通路须配齐硬件与内核护栏，单靠 cgroups 无法防干扰](assets/16-colocation-isolation/fig-08.svg)

本地控制环按严重度执行三级止损：

- **第一级（`100 ms–1 s` 微架构软压制）**：在线 `CPI > 1.5x` 基线、LLC 未命中突增 `> 2x` 或单路带宽 `> 75%` 时，毫秒级收窄离线 `cpu.max`，并将 `be_batch` 的 MBA 从 `10%–20%` 压至最低 `10%`、CAT 锁死低 `2 路`（`0x003`）。
- **第二级（`1–3 s` 异步回收与 I/O 限流）**：内存 `PSI some avg10 > 10%`、脏页逼近 `20%` 或内核共享内存锁（`zone->lock`、`lru_lock`）等待 `> 5 ms` 时，下调离线 `memory.high` 与 `io.max` [[20]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。这可迫使离线自回收页缓存，免于触发波及在线的全局 Direct Reclaim（见 [SYS-03](./03-virtual-memory-oom.md)）。
- **第三级（`3–5 s` 本地分级驱逐）**：压制 `3 s` 后若在线 SLO 错误预算仍快速消耗（见 [`SRE-RunBook` SLO 数学规范](https://zyaochen.github.io/sre-runbook/02-slo-math/)）或跌破内存硬水线，守护进程直接按低优先级与高带宽/高 WorkingSet 排序本地 `SIGKILL` 离线 `BE` 容器，秒级腾空内存与总线带宽。

在生产 Kubernetes 集群中申领 Koordinator 离线扩展算力并联动 `resctrl` / 动态压制的标准工作负载声明如下：

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: video-transcode-worker-09
  labels:
    koordinator.sh/qosClass: BE          # 声明为离线尽力而为等级，归入离线隔离策略
    koordinator.sh/priority: "100"       # Koordinator 子优先级标签：分值越低越先被本地守护进程驱逐
spec:
  priorityClassName: koord-batch
  containers:
    - name: ffmpeg-worker
      image: registry.example.org/media/ffmpeg-avx2:6.1
      resources:
        requests:
          kubernetes.io/batch-cpu: "8000"        # 申请 8 核回收波谷算力（毫核，不占原生 requests.cpu）
          kubernetes.io/batch-memory: "16Gi"     # 申请 16 GiB 回收内存
        limits:
          kubernetes.io/batch-cpu: "8000"
          kubernetes.io/batch-memory: "16Gi"
```

---

## 第 5 章 · 典型故障复盘：三起混部隐蔽干扰

在离线混部的线上事故极少表现为直观的「整机 CPU `100%` 打满」，绝大多数问题都呈现为「监控大盘风平浪静，在线核心接口尾延迟却规律性飙升」。以下复盘三起有代表性的典型混部故障模式。

### 5.1 【示意】离线视频转码打满单 Socket 内存带宽（`> 85%`），独立绑核的在线 Redis P99 上升 `3.5x`

- **故障现场**：双路 `64` 核（单路 `32` 核、`64 MiB` 12 路 L3、DDR4 峰值 `115 GB/s`）节点上，在线 Redis 分片经 Kubelet `static` 策略独占 Socket 0 物理核 `0–15`。凌晨批处理调度两个 4K H.265 转码与 C++ 编译 Pod 至同 Socket 物理核 `16–31`。随后 Redis CPU 仅 `42%`、`runqlat` p99 `< 35 μs`，但 `GET/MGET` P99 延迟从 `1.2 ms` 上涨 `3.5x` 至 `4.2 ms`。
- **根因定位**：`perf stat -C 0-15 -d -- sleep 5` 抓出在线核 `IPC` 从 `1.25` 跌至 `0.40`（`CPI` 从 `0.80` 升至 `2.50`），`LLC-load-misses` 翻 `4.6 倍`。按 Intel SDM Vol. 3B 规范执行 `pqos -m "all:[0-15],[16-31]"` [[7]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[9]](https://github.com/intel/intel-cmt-cat)，证实核 `16–31` 上的 `ffmpeg` 以 `98.5 GB/s` 扫过主存。单 Socket IMC 带宽冲过 `> 85%`，洗空 `64 MiB` L3 热键并将本地 DRAM 读延迟从 `82 ns` 顶到 `533 ns` 以上。
- **止血与根治**：挂载 `/sys/fs/resctrl`，在线迁入 `ls_online`（`L3:0=7ff` 占 `11` 路，`MB:0=100`），离线锁入 `be_batch`（`L3:0=003` 低 `2` 路，`MB:0=10` 限流 `10%`）。`3 s` 内 Socket 0 总带宽回落至 `46 GB/s`（`40%`），在线 DRAM 延迟回到 `86 ns`，Redis P99 恢复 `1.25 ms`。

### 5.2 【厂商公告】Meta TMO（`2022`）：基于 Linux PSI 闭环的透明内存卸载在数百万服务器节省 `20%`–`32%` 内存

- **工程背景与痛点**：`2022` 年 `6` 月，Meta 工程师 Johannes Weiner 与 Dan Schatzberg 公开了自 `2021` 年起在数百万台数据中心服务器上投产的透明内存卸载系统 TMO（同步发表于 ACM ASPLOS 2022）[[22]](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)。在超大规模混部机群中，DRAM 预计占到服务器基础设施支出的 `33%` 与功耗的 `38%`，但机群统计显示过去 `5` 分钟内未被访问的「冷内存」平均约占总内存的 `35%`。然而传统按阈值强行换页在延迟敏感的混部负载上极易引发尾延迟失控。
- **核心机制**：TMO 由内核与用户态两部分组成闭环 [[19]](https://docs.kernel.org/accounting/psi.html) [[22]](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)。内核侧采用 Meta 上游合入的 PSI（Pressure Stall Information）直接度量 CPU、内存与 I/O 短缺造成的实时工作停顿；用户态代理 `Senpai` 依据 PSI 反馈，在无需预先剖析应用的前提下对业务容器与基础设施 Sidecar 容器施加温和的阈下内存压力，把冷匿名页与文件缓存按与文件缓存周转率成比例的节奏卸载到压缩内存（生产平均约 `3x` 压缩比）或 NVMe SSD（同容量单位字节成本较压缩内存低约 `10x`）。
- **生产成效**：通过以实时停顿率而非静态利用率作为负反馈边界，TMO 在保障在线延迟敏感服务不受损的前提下，在数百万台生产服务器上实现了每机 `20%`–`32%` 的总内存节省，并将核心操作系统组件全部合入 Linux 主线内核 [[20]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[22]](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)。

### 5.3 【示意】运行时插件「一 Pod 一目录」耗尽 `CLOSID` 报 `ENOSPC`，新离线 Pod 裸奔

- **故障现场**：新上线自研 NRI 隔离插件的混部集群两周后多节点在线检索 P99 翻倍，而 `/sys/fs/resctrl/be_batch/schemata` 配置显示正常。
- **根因定位**：核查发现新调度的 `6` 个离线特征 Pod 的线程全部留在根组 `/sys/fs/resctrl/tasks`（`0xfff` / `100%`），插件日志充满被忽略的 `mkdir /sys/fs/resctrl/pod-...: ENOSPC`。该机型 `num_closids` 仅 `16`（老机型仅 `8`），插件按 Pod 建顶层目录且异常退出未 `rmdir`，耗尽 `16` 个 `CLOSID` 后新离线 Pod 全部落回根组裸奔。
- **止血与根治**：清除散装目录，固化 `ls_guaranteed`、`ls_burstable`、`be_batch`、`system_reserved` 四个全局静态组（严守 `≤8` 组），单容器观测迁入 `mon_groups/` 走 `RMID` [[8]](https://docs.kernel.org/filesystems/resctrl.html)，并对根组残留离线 PID 设巡检告警。

![混部后在线 P99 劣化，先看调度排队再按 CPI 拆微架构瓶颈](assets/16-colocation-isolation/fig-09.svg)

---

## 第 6 章 · Runbook：在离线混部准入、微架构干扰定位与自动压制清单

当线上纳管混部节点或突发在线 P99 翻 `2–4 倍` 告警时，按上方分流树依次执行以下 12 项量化核查与处置：

- [ ] **1. 硬件 RDT / PQoS / MPAM 与 `resctrl` 准入**：执行 `grep -oE 'cat_l3|mba|cqm_llc|cqm_mbm_local' /proc/cpuinfo | sort -u` 与 `mount | grep resctrl`。阈值：承载低延迟在线服务的混部节点须支持 `cat_l3` + `mba` 且已挂载 `/sys/fs/resctrl`。处置：缺失硬件隔离的老机型降级为纯批处理或非敏感中间件池。
- [ ] **2. `CLOSID` 槽位余量与根组逃逸核查**：查 `cat /sys/fs/resctrl/info/L3/num_closids`、`find /sys/fs/resctrl -maxdepth 1 -type d | wc -l`，比对离线 TID 是否留在 `/sys/fs/resctrl/tasks`。阈值：顶层控制组 `≤8` 组（防触碰 `8–16` 上限报 `ENOSPC`），根组离线 PID 为 `0`。处置：合并散装目录至静态 `ls_online / be_batch`，监控迁入 `mon_groups/`，逃逸 TID 刷回 `be_batch/tasks`。
- [ ] **3. 在线 `runqlat` 排队与 CFS 节流初筛**：执行 `runqlat-bpfcc -m 1 5` 并查在线 cgroup `cpu.stat` 的 `throttled_usec` 增量。阈值：在线排队 p99 `> 1 ms` 或 `throttled_usec` 增长。处置：属配额节流则按 [SYS-11](./11-cgroups-v2-psi.md) 放宽在线 `cpu.max`；属离线霸核则转第 4、5 项。
- [ ] **4. 同物理核 SMT 跨级混跑核查**：执行 `lscpu -e=CPU,NODE,CORE` 对照在离线 `cpuset.cpus`。阈值：p99 `< 5 ms` 的 `Guaranteed` 在线容器与离线共享同物理核超线程数须为 `0`。处置：启用 Kubelet `full-pcpus-only=true`，或用 `coresched` / `sched_ext` 开启同核互斥。
- [ ] **5. Linux 6.12+ `sched_ext` 状态与看门狗巡检**：查 `cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops` 与 `dmesg | grep -i sched_ext`。阈值：状态为 `enabled`、抢占延迟 `5–20 μs`、看门狗 `30 s` 超时回退次数 `0`。处置：异常回退时保留 BPF 现场切回 EEVDF，同步收窄离线 `cpu.max`。
- [ ] **6. 在线 PMU `CPI` 膨胀率定界**：执行 `perf stat -a -e cycles,instructions,LLC-loads,LLC-load-misses -G <online_cgroup> -- sleep 5`。阈值：在线实时 `CPI` 较平峰基线上升 `> 1.5x`（如 `0.80` 升至 `2.50`）。处置：确诊硅片微架构停顿，立即转第 7、8 项拆解缓存与内存带宽。
- [ ] **7. L3 缓存冲刷观测与 CAT 路掩码收紧**：执行 `pqos -m "llc:[0-15],[16-31]" -t 5`。阈值：在线 `LLC-load-misses` 突增 `> 2x` 且离线占 L3 超 `25%`。处置：向 `be_batch/schemata` 写最低 `2` 路掩码（`L3:0=003;1=003`），高路（`0x7ff`）锁给在线。
- [ ] **8. 单 Socket 内存带宽饱和核查与 MBA 节流**：执行 `pqos -m "mbl:[0-15],[16-31];mbr:[0-15],[16-31]" -t 5`。阈值：单路聚合带宽超 MLC 峰值的 `75%`（高危 `> 85%`）或远端 `MBR` 占比 `> 20%`。处置：将离线 MBA 压至 `10%`（`MB:0=10;1=10`）并绑本地 `cpuset.mems`，确保在线 DRAM 读延迟 `≤ 90 ns`。
- [ ] **9. cgroups v2 PSI 压力水线检查**：读 `/proc/pressure/{cpu,memory,io}` 与在线切片 `memory.pressure`。阈值：`some avg10` `> 10%` 或 `full avg10 > 2%`。处置：按 `50%` 步长下压离线 `memory.high` 迫使离线自回收页缓存，防全局 Direct Reclaim。
- [ ] **10. 全局脏页回写墙与块 I/O 限流**：查 `grep -E 'nr_dirty|nr_writeback' /proc/vmstat` 与 `iostat -xz 1`。阈值：脏页超可用内存 `15%`（逼近 `20%` 同步墙）或 `w_await > 5 ms`。处置：对离线写 `io.max` 限流写带宽，在线去除主链路缓冲同步写。
- [ ] **11. 内核共享锁与进程 `mmap_lock` 争抢排查**：执行 `perf lock contention -a -b -- sleep 5`。阈值：`zone->lock`、`lru_lock` 或在线进程 `mmap_lock` 最大等待 `> 5 ms`。处置：关停高频扫 `/proc/*/smaps` 探针，限制离线并发 `fork` 度数。
- [ ] **12. 超卖缓冲核验与秒级紧急驱逐**：核查 `Node.status.allocatable` 的 `batch-cpu` / `batch-memory` 配置。阈值：原生 `requests` 零污染、安全缓冲 `≥ 15%`、本地驱逐耗时 `< 5 s`。处置：SLO 燃烧率告警且压制 `3 s` 未恢复时，摘除混部标签并本地 `SIGKILL` 清退离线 `BE` Pod。

---

## 延伸阅读

- [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：深入乱序流水线 ROB 阻塞、`IPC/CPI` 算术与 Top-Down 定界。
- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：对照 CFS 与 Linux 6.6 EEVDF，理解 `sched_ext` 替代公平类的内核基础。
- [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：拆解 `balance_dirty_pages()` 同步回写墙与 `cgroup_writeback` 隔离。
- [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：详解单 Socket IMC 通道、UPI 带宽上限与跨 NUMA 访存惩罚。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流机制、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：掌握 `cpu.max`、`memory.high`、`io.max` 与 PSI 阻塞率原语。
- [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：衔接中心拓扑打分与 Kubelet `CPU / Topology Manager` 绑核。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：厘清三级 QoS、WorkingSet 口径与节点驱逐水线。
- [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总 `CPI`、M/M/1 排队拐点、脏页排空与驱逐裕量复算公式。
- [`SRE-RunBook`｜SLO 数学规范与错误预算燃烧率控制](https://zyaochen.github.io/sre-runbook/02-slo-math/)：将单机压制与驱逐阈值锚定到业务级延迟 SLO 错误预算。

## 参考文献

[1] Muhammad Tirmazi, Adam Barker, Nan Deng, Md E. Haque, Zhijing Gene Qin, Steven Hand, Mor Harchol-Balter & John Wilkes. Borg: the Next Generation (ACM EuroSys, 2020) [https://doi.org/10.1145/3342195.3387517](https://doi.org/10.1145/3342195.3387517)

[2] Abhishek Verma, Luis Pedrosa, Madhukar Korupolu, David Oppenheimer, Eric Tune & John Wilkes. Large-scale cluster management at Google with Borg (ACM EuroSys, 2015) [https://doi.org/10.1145/2741948.2741964](https://doi.org/10.1145/2741948.2741964)

[3] David Lo, Liqun Cheng, Rama Govindaraju, Parthasarathy Ranganathan & Christos Kozyrakis. Heracles: Improving Resource Efficiency at Scale (ACM/IEEE ISCA, 2015) [https://doi.org/10.1145/2749469.2749475](https://doi.org/10.1145/2749469.2749475)

[4] Xiao Zhang, Eric Tune, Robert Hagmann, Rohit Jnagal, Vrigo Gokhale & John Wilkes. CPI2: CPU performance isolation for shared compute clusters (Proceedings of the 8th ACM European Conference on Computer Systems / EuroSys, 2013) [https://dl.acm.org/doi/abs/10.1145/2465351.2465388](https://dl.acm.org/doi/abs/10.1145/2465351.2465388)

[5] Christina Delimitrou & Christos Kozyrakis. Paragon: QoS-Aware Scheduling for Heterogeneous Datacenters (ACM ASPLOS, 2013) [https://doi.org/10.1145/2451116.2451125](https://doi.org/10.1145/2451116.2451125)

[6] Shuang Chen, Christina Delimitrou & José F. Martínez. PARTIES: QoS-Aware Resource Partitioning for Multiple Interactive Services (ACM ASPLOS, 2019) [https://doi.org/10.1145/3297858.3304005](https://doi.org/10.1145/3297858.3304005)

[7] Intel Corporation. Intel 64 and IA-32 Architectures Software Developer's Manual, Volume 3B: Resource Director Technology (RDT) Monitoring and Allocation (2024) [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[8] Linux Kernel Organization. User Interface for Resource Control feature (resctrl) Documentation (2024) [https://docs.kernel.org/filesystems/resctrl.html](https://docs.kernel.org/filesystems/resctrl.html)

[9] Intel Corporation. intel-cmt-cat: User Space Software for Intel Resource Director Technology (pqos) (GitHub Repository, 2024) [https://github.com/intel/intel-cmt-cat](https://github.com/intel/intel-cmt-cat)

[10] AMD Corporation. AMD64 Technology Platform Quality of Service Extensions (Pub. #56375) [https://docs.amd.com/v/u/en-US/56375_1.03](https://docs.amd.com/v/u/en-US/56375_1.03)

[11] Arm Limited. Arm Architecture Reference Manual Supplement: Memory System Resource Partitioning and Monitoring (MPAM) for A-profile architecture (2024) [https://developer.arm.com/documentation/ddi0598/latest/](https://developer.arm.com/documentation/ddi0598/latest/)

[12] Linux Kernel Organization. Core Scheduling (PR_SCHED_CORE) Kernel Documentation (2024) [https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html](https://docs.kernel.org/admin-guide/hw-vuln/core-scheduling.html)

[13] Jonathan Corbet. Core scheduling lands in 5.14 (LWN.net, 2021) [https://lwn.net/Articles/861251/](https://lwn.net/Articles/861251/)

[14] Linux Kernel Organization. Extensible Scheduler Class (sched_ext) Documentation (Linux 6.12, 2024) [https://docs.kernel.org/scheduler/sched-ext.html](https://docs.kernel.org/scheduler/sched-ext.html)

[15] Jonathan Corbet. The extensible scheduler class (LWN.net, 2023) [https://lwn.net/Articles/922405/](https://lwn.net/Articles/922405/)

[16] sched-ext Community & Meta Kernel Team. scx: sched_ext BPF Schedulers Collection (scx_layered, scx_lavd, scx_rusty) (GitHub Repository, 2024) [https://github.com/sched-ext/scx](https://github.com/sched-ext/scx)

[17] CNCF Koordinator Authors. Koordinator: QoS-based Scheduling System for Hybrid Orchestration Workloads on Kubernetes (CNCF Project Documentation, 2024) [https://koordinator.sh/](https://koordinator.sh/)

[18] CNCF Volcano Authors. Volcano: Cloud Native Batch & Colocation Scheduling System (CNCF Incubating Documentation, 2024) [https://volcano.sh/en/docs/](https://volcano.sh/en/docs/)

[19] Johannes Weiner & Linux Kernel Organization. PSI — Pressure Stall Information Documentation (2024) [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

[20] Linux Kernel Organization. Control Group v2 (cgroups v2) Unified Hierarchy Documentation (2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[21] Katalyst Authors. Katalyst: QoS-based Resource Management System for Colocation Workloads on Kubernetes (Open Source Documentation, 2024) [https://gokatalyst.io/](https://gokatalyst.io/)

[22] Johannes Weiner & Dan Schatzberg (Meta Engineering). Transparent memory offloading: more memory at a fraction of the cost and power (Engineering at Meta, June 20, 2022) [https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/)

---

上一篇：[SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md) · [目录](./README.md) · 下一篇：[SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md)
