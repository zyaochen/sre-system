# SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱

> **一句话**：把双路 `128` 核、`512 GiB` 内存、挂载 `200G` 网卡与多块 `NVMe / GPU` 的现代服务器当成扁平资源池部署高吞吐或大内存业务，极易撞上四堵物理高墙——单线程首次触页（First-Touch）塞满 `Node 0` 诱发整机空闲 `40%` 下的换页死螺旋、远端 `50%` 跨跳访存把 `80 ns` 延迟拉高至 `110.0 ns`（`1.38x`）、网卡与进程跨 Socket 错配横穿 UPI 并废掉本地 `L3` DDIO 加速，以及严格模式 IOMMU 每次释放缓冲区同步刷 IOTLB 烧掉 `15%–30%` CPU；顺着 `numactl`、`lstopo` 与 `lspci` 对齐物理连线，才能把标称带宽兑现为有效吞吐。
>
> 🎯 **这篇文档解决什么问题**：线上排障常撞见四类反常识现场——「`256 GiB` 双路机器还剩 `>100 GiB` 空闲内存，MySQL 或 JVM 却狂刷 Swap 假死」、「`200G` 网卡与 NVMe 插满 PCIe 5.0 槽位，实测吞吐卡在单向标称 `63.015 GB/s` 一半且 UPI 告警饱和」、「升级发行版内核后裸金属节点 `softirq` 上涨 `25%`，火焰图卡在 `qi_submit_sync` 与 `intel_iommu_tlb_sync`」、「同颗 PCIe Switch 下相邻训练 GPU 与 RDMA 网卡点对点直通带宽大幅腰斩」。现代服务器早已演变为多颗芯粒（Chiplet）、多组内存控制器与多棵 PCIe 根复合体（Root Complex）拼装的片上异构网络；本篇打通从 NUMA 内存亲和、PCIe 代际带宽算术、IOMMU 页表开销直达 CXL 分层内存的定量治理链路。
>
> 使用方式：第 1 章剖析多路 NUMA、Intel SNC 与 AMD Chiplet（`NPS1/2/4`）拓扑、跨跳算术、首次触页 Swap Insanity 与 AutoNUMA 毛刺；第 2 章推演 PCIe 3.0–6.0 编码带宽、TLP `MPS/MRRS` 折损、Root Complex 树与跨 Socket 丢失 DDIO 的代价；第 3 章拆解 IOMMU（VT-d / AMD-Vi / SMMU）IOVA 页表、`iommu.strict` 与 `iommu.passthrough=1` 权衡及 PCIe ACS 拦截；第 4 章解析 CXL 协议栈（`CXL.io / .cache / .mem`）与 Linux `CPU-less` 分层内存；第 5 章复盘三起故障。线上止损可直翻第 6 章执行 12 项量化 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **多路共享前端总线难以随核心数扩展，跨 Socket 访存带来显著延迟惩罚（典型示意约 `1.75x`），首次触页策略更会诱发局部换页雪崩**。以双路 DDR5 服务器典型量级为例，本地访存约 `80 ns`（SLIT 距离 `10`），经 UPI / Infinity Fabric 跨 `1 跳` 涨至约 `140 ns`（常见 `Distance 21`；NUMA 距离机制与平台架构见 [[2]](https://doi.org/10.1145/2508834.2513149) [[3]](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)），远端占 `50%` 时等效延迟升至 `110.0 ns`（`1.38x`）。单实例占逾半机内存的 MySQL 或 JVM 若未配 `numactl --interleave=all`，单核预热会把物理页 `100%` 钉在 `Node 0`，整机剩 `40%` 空闲内存时 `Node 0` 已独自爆发换页风暴（Swap Insanity）[[6]](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)。
- **PCIe 标称速率须扣除线路编码与 TLP 包头，外设与消费核同属一棵 Root Complex 才能保住本地 DDIO**。按十进制口径（$`10^9\text{ B/s}`$），PCIe 5.0（`32.0 GT/s`，`128b/130b` 效率 `98.46%`）`x16` 单向带宽为 `63.015 GB/s`（双向 `126.031 GB/s`），PCIe 6.0 切 `PAM4` 与 `242B/256B` FLIT（`94.53%`）升至单向 `121.000 GB/s` [[9]](https://pcisig.com/specifications/pciexpress/)；若 `LnkSta` 退化至 `Gen3 x4`，单向仅剩 `3.938 GB/s`。网卡在 `Socket 0` 而消费线程在 `Socket 1` 时，DMA 既要横穿 `140 ns` UPI，又彻底丢掉直写本地 `L3` 的 DDIO 加速 [[10]](https://doi.org/10.1145/3230543.3230560) [[11]](https://www.intel.com/content/dam/www/public/us/en/documents/technology-briefs/data-direct-i-o-technology-brief.pdf)。
- **裸金属宿主机在 `100G/200G` 下启用严格模式 IOMMU（`iommu.strict=1`），同步刷 IOTLB 可烧掉 `15%–30%` CPU（典型高吞吐场景量级示意）**。IOMMU（VT-d / AMD-Vi）靠多级 IOVA 页表防越界 DMA 并支撑 VFIO 直通 [[14]](https://docs.kernel.org/arch/x86/iommu.html)；主线内核在 x86 上默认采用 `IOMMU_DEFAULT_DMA_LAZY`（ARM64 等平台及部分发行版配置为 `STRICT`），一旦落入 `iommu.strict=1`，每次 `dma_unmap` 均同步刷硬件 IOTLB 并引发多核锁争用 [[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)。可信裸金属节点可配 `iommu.passthrough=1`（宿主机 DMA 旁路至 `<1%` 损耗，VFIO 直通仍独立建表），不可信外设环境可退守 `iommu.strict=0`（默认最长 `10 ms` 批量异步刷，典型损耗约 `3%–7%`）[[18]](https://docs.kernel.org/admin-guide/kernel-parameters.html)。
- **PCIe ACS 在专用异构节点全开会阻断同颗 PCIe Switch 下的网卡与 GPU 点对点直通**。BIOS 置位 ACS `Upstream Forwarding` 后，同 Switch 下的 `200G` RDMA 卡与训练 GPU 无法横向直传 TLP，被迫上送 CPU 根复合体再原路折返，导致 GPUDirect RDMA 性能显著下降甚至挂起 [[19]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs)。
- **CXL 复用 PCIe 5.0/6.0 物理层输出一致性内存语义，以 `250 ns` 延迟填平跨路 DRAM 与 `15 μs` NVMe 断层**。CXL Type 3 扩展器经 `CXL.mem` 在 Linux 6.x 挂载为 `CPU-less` NUMA 节点 [[20]](https://computeexpresslink.org/cxl-specification/)，配合 MGLRU、DAMON 与透明页放置（TPP）实现冷页下沉、热页提回 `80 ns` 本地 DDR5 [[21]](https://doi.org/10.1145/3575693.3578835) [[22]](https://doi.org/10.1145/3582016.3582063)。

本篇将全书四个核心维度锚定到主板与封装拓扑：执行与调度审视跨 NUMA 线程漂移、AutoNUMA 扫页中断与软中断跨路绑核停顿；地址与容量贯通节点物理页水线、首次触页与交错策略、IOVA 四级页表及 CXL `CPU-less` 内存池；持久化与吞吐核算 PCIe 3.0–6.0 有效带宽、`MPS/MRRS` 分片损耗、DDIO 命中率与 ACS 绕行折损；隔离与护栏厘清 IOMMU 防恶意 DMA、VFIO 直通边界与 `passthrough=1` 安全取舍。文中容量用二进制 `KiB / MiB / GiB / TiB`，总线与网络吞吐用十进制 `GB/s`（$`10^9\text{ B/s}`$）与 `Gbps`。

![服务器拓扑四层物理边界决定访存与 DMA 真实吞吐](assets/06-numa-pcie-iommu/fig-01.svg)

| 章节 | 回答的线上问题 | 核心硬件与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 多路 NUMA 与偏斜风暴 | 为何整机剩 `40%` 内存却狂刷 Swap？`SNC/NPS4` 是什么？ | UPI/IF、Distance 矩阵、First-Touch、`interleave`、AutoNUMA | `numactl -H`、`numastat -p` |
| 第 2 章 · PCIe 根复合体与 DDIO | 插满 Gen5 槽为何跑不满 `63.015 GB/s`？跨路网卡亏在哪？ | `128b/130b` 与 `PAM4`、`MPS/MRRS`、Root Complex、DDIO | `lspci -tv`、`lspci -vvv`、`lstopo` |
| 第 3 章 · IOMMU 页表与 ACS 暗坑 | 裸金属收发包为何烧掉 `30%` CPU？同侧 P2P 为何腰斩？ | VT-d/SMMU、IOTLB Shootdown、`passthrough=1`、PCIe ACS | `perf top`、`dmesg \| grep iommu` |
| 第 4 章 · CXL 池化与分层内存 | 单机通道插满后怎样扩容且不掉进 `15 μs` Swap？ | `CXL.io/.cache/.mem`、`CPU-less` Node、TPP 热升冷降 | `cxl list`、`/sys/kernel/mm/numa/` |
| 第 5–6 章 · 事故复盘与 Runbook | 吞吐折损或局部 OOM 怎样十分钟内锁定物理错配点？ | 三路拓扑分流决策树 + 12 项量化排障清单 | `numastat` + `lspci` + `perf stat` |

## 第 1 章 · 多路 NUMA 拓扑、Chiplet 切分与内存偏斜风暴

早期四核、八核处理器共享前端总线访问单一内存控制器，各核访存延迟完全一致，称为一致内存访问（UMA） [[1]](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)。核心数跨过 `16` 核迈向 `64–256` 核后，集中式总线撞上两道极限：芯片封装引脚密度最多引出 `8–12` 条 DDR5 通道，且百核争抢单一仲裁队列使排队延迟超线性发散。现代服务器将集成内存控制器（IMC）拆分进各物理插槽（Socket）乃至计算簇内部，构成非一致内存访问（NUMA）架构 [[2]](https://doi.org/10.1145/2508834.2513149)。

### 1.1 UPI / Infinity Fabric 互联、Intel SNC 与 AMD Chiplet（NPS1/2/4）

多路主板上每颗物理 CPU 直连本地 DIMM 插槽，插槽间通过高速点对点一致性链路互联——Intel Xeon 采用 UPI（第 4/5 代 `16.0–20.0 GT/s`），AMD EPYC 采用 Infinity Fabric（xGMI，`32 Gbps/lane`） [[3]](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html) [[4]](https://www.amd.com/content/dam/amd/en/documents/epyc-technical-docs/tuning-guides/58015-epyc-9004-tg-architecture-overview.pdf)。`Socket 0` 核心读取 `Socket 1` 物理页时，未命中请求须横穿 UPI/xGMI 经对端归属代理（Home Agent）完成目录嗅探（Directory Snoop）才能取回 `64 B` 缓存行。

随着单颗 CPU 突破 `60–96` 核，多芯片/芯粒（Multi-Tile / Chiplet）封装更打破了「1 颗 Socket = 1 个 NUMA Node」的旧假设：

1. **Intel Sub-NUMA Clustering（SNC-2 / SNC-4）**：第 4/5/6 代 Xeon 芯片内部网格（Mesh）跨越数十站点，对角线访存代价较高。BIOS 开启 `SNC-2`（或 `SNC-4`）后，单颗 Socket 被切为 `2`（或 `4`）个独立 NUMA 域，就近绑定核心、`L3` 切片与 DDR5 通道，本地延迟降低 `10–15 ns`，但单节点容量缩至单路总量的 $`1/2`$ 或 $`1/4`$ [[3]](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)。
2. **AMD EPYC Chiplet 与 NPS（`NPS1 / NPS2 / NPS4`）**：`96` 核 EPYC 9654（Genoa）由中央 `1` 颗 `6 nm` I/O Die（IOD）与四周 `12` 颗 `5 nm` 计算芯粒（CCD，每颗 8 核 + 32 MiB L3）组成，共引出 `12` 条 DDR5 通道 [[4]](https://www.amd.com/content/dam/amd/en/documents/epyc-technical-docs/tuning-guides/58015-epyc-9004-tg-architecture-overview.pdf)：
   - **`NPS1`（默认通用档）**：整颗 Socket 作为 `1` 个 NUMA 节点，`12` 通道硬件交错，大内存单实例带宽最稳；
   - **`NPS2`**：上下半区切为 `2` 个节点（各 `6` 通道）；
   - **`NPS4`（低延迟/HPC 档）**：按 IOD 四象限切为 `4` 个节点（各 `3` 通道 + `3` 颗 CCD），双路呈现 `8` 个节点，可缩短象限内就近访存延迟（示意约 `8–12 ns`），但未绑核进程极易跨象限退化。

固件通过 ACPI SLIT 表向内核上报节点间相对距离矩阵（本地约定为 `10`）[[2]](https://doi.org/10.1145/2508834.2513149)，内核据此按距离递增顺序选择回退节点 [[5]](https://docs.kernel.org/admin-guide/mm/numa_memory_policy.html)，执行 `numactl -H` 即可查验：

```bash
# 开启 SNC-2 或四路环形互联服务器的典型拓扑输出
$ numactl -H
available: 4 nodes (0-3)
node 0 cpus: 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15
node 0 size: 128842 MB
node 0 free: 61204 MB
node 1 cpus: 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31
node 1 size: 129010 MB
node 1 free: 118450 MB
...
node distances:
node   0   1   2   3
  0:  10  12  21  31
  1:  12  10  31  21
  2:  21  31  10  12
  3:  31  21  12  10
```

常见相对距离刻度（本地约定为 `10`，其余值随主板固件定义，见 [[2]](https://doi.org/10.1145/2508834.2513149)）在现代 DDR5 服务器上的典型量级示意为：`10` 纯本地命中（约 `80 ns`）；`11–12` 同 Socket 跨 `SNC/NPS` 象限（约 `90–95 ns`）；`20–21`（如 `Distance 21`）经直连 UPI / Infinity Fabric 跨 `1 跳`（约 `140 ns`）；未全连接的四路对角线借道转发升至 `31`（跨 `2 跳`，约 `200 ns`）。

### 1.2 跨跳访存延迟算术（`tools/arith.py` 复算）

设本地 DRAM 延迟为 $`L_{\text{local}}`$（`ns`），远端节点延迟为 $`L_{\text{remote}}`$（`ns`），远端访问占比为 $`r \in [0, 1]`$，核心感知的等效访存延迟 $`L_{\text{eff}}`$ 与相对纯本地降速倍数 $`S_{\text{slow}}`$ 为：

$$
L_{\text{eff}} = (1 - r) \cdot L_{\text{local}} + r \cdot L_{\text{remote}}, \qquad S_{\text{slow}} = \frac{L_{\text{eff}}}{L_{\text{local}}}
$$

取 DDR5 双路基线 $`L_{\text{local}} = 80\text{ ns}`$、跨 `1 跳` $`L_{\text{remote}} = 140\text{ ns}`$ 与四路跨 `2 跳` $`L_{\text{remote}} = 200\text{ ns}`$，用 `tools/arith.py numa` 对 `0%`、`25%`、`50%`、`75%`、`100%` 五档复算：

```bash
# 双路跨 1 跳（本地 80 ns，远端 140 ns）：50% 远端散落
$ python3 tools/arith.py numa 80 140 50
effective latency 110.0 ns (1.38x vs local)

# 双路跨 1 跳其余档位：r = 0%, 25%, 75%, 100%
$ python3 tools/arith.py numa 80 140 0   # -> effective latency 80.0 ns (1.00x vs local)
$ python3 tools/arith.py numa 80 140 25  # -> effective latency 95.0 ns (1.19x vs local)
$ python3 tools/arith.py numa 80 140 75  # -> effective latency 125.0 ns (1.56x vs local)
$ python3 tools/arith.py numa 80 140 100 # -> effective latency 140.0 ns (1.75x vs local)

# 四路跨 2 跳（本地 80 ns，远端 200 ns）：r = 25%, 50%, 75%, 100%
$ python3 tools/arith.py numa 80 200 25  # -> effective latency 110.0 ns (1.38x vs local)
$ python3 tools/arith.py numa 80 200 50  # -> effective latency 140.0 ns (1.75x vs local)
$ python3 tools/arith.py numa 80 200 75  # -> effective latency 170.0 ns (2.12x vs local)
$ python3 tools/arith.py numa 80 200 100 # -> effective latency 200.0 ns (2.50x vs local)
```

![远端访存占 50% 时延迟涨至 110.0 ns，降速 1.38x](assets/06-numa-pcie-iommu/fig-02.svg)

未绑核线程被调度器平摊在双路之间（$`r = 50\%`$）时，`L3` 未命中主存加载即从 `80.0 ns` 涨至 `110.0 ns`（`1.38x`）；若在 `Node 0` 预热后整体漂移到 `Node 1`（$`r = 100\%`$），延迟升至 `140.0 ns`（`1.75x`），四路跨 `2 跳` 更达 `200.0 ns`（`2.50x`）。高并发流式扫描还可能打满跨路互联链路，排队效应会显著放大延迟（典型可达数百纳秒；Gaud 等人在多路 NUMA 实测中观察到互联与内存控制器拥塞可将延迟从约 `300` 周期推高至 `1,200` 周期）[[8]](https://doi.org/10.1145/2814328)。

### 1.3 First-Touch 首次触页、MySQL/JVM Swap Insanity 与 `interleave=all`

比跨跳降速更严重的是 Linux 默认首次触页（First-Touch）策略引发的单节点容量枯竭。如 [SYS-03](./03-virtual-memory-oom.md) 所述，`mmap()` 仅建立虚拟地址区间，真正向虚拟页写入首字节触发缺页异常时，伙伴系统才按 `struct mempolicy` 分配物理页 [[5]](https://docs.kernel.org/admin-guide/mm/numa_memory_policy.html)：

- **`MPOL_DEFAULT`（默认本地优先）**：在当前执行缺页异常的 CPU 所属本地节点分配，耗尽才允许回退远端；
- **`MPOL_BIND`（`--membind`）**：严格限制在指定节点集，满则直接回收或 OOM；
- **`MPOL_PREFERRED`**：优先目标节点，满后平滑溢出；
- **`MPOL_INTERLEAVE`（`--interleave=all`）**：按页号对各节点轮询交错分配，保证全节点水位均衡与通道带宽聚合。

2010 年 Jeremy Cole 拆解了著名的 MySQL「Swap Insanity」（换页疯病） [[6]](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)——在双路 `256 GiB`（`Node 0`、`Node 1` 各 `128 GiB`）主机上运行单实例 MySQL（或大堆 JVM `-XX:+AlwaysPreTouch`）时极易重现：

![首次触页塞满 Node 0，余 40% 内存仍爆发换页风暴](assets/06-numa-pcie-iommu/fig-03.svg)

1. **单核预热致极端偏斜**：主线程在 `Node 0` 调用 `mmap` 并单核 `memset` 预热 `110 GiB` 缓冲池，`MPOL_DEFAULT` 将 `110 GiB` 物理页 `100%` 塞入 `128 GiB` 的 `Node 0`，而 `Node 1` 空闲 `>100 GiB`。
2. **文件页缓存压穿水线**：承接流量后，Redo/Binlog 与备份读表产生的 Page Cache 继续往 `Node 0` 累加，压穿本地 `low` 水线。
3. **局部回收狂刷匿名页**：开启 `vm.zone_reclaim_mode=1` 时内核在跨节点借页前会优先回收本地未映射文件页（置位 bit 2 即值含 `4` 时更会直接本地换出）；即便设为 `0`，`Node 0` 的 `kswapd0` 为腾出本地页框也会在 `swappiness > 0` 时把 InnoDB 缓冲池匿名页成批换入磁盘 Swap。此时整机仍剩逾 `40%` 空闲内存，SQL 一旦踩中 Swap 页，单次访存即从纳秒级跌至微秒至毫秒级（较本地 DRAM 慢数百至数万倍，查询延迟可放大数十至数百倍）。

排查单进程各节点物理页分布必须用 `numastat -p <pid>`：

```bash
$ numastat -p 18420
Per-node process memory usage (in MBs) for PID 18420 (mysqld)
                           Node 0          Node 1           Total
                  --------------- --------------- ---------------
Private                 121840.00         9420.00       131260.00
Total                   122276.60         9444.60       131721.20
```

总计 `128.6 GiB`（`131721.20 MiB`）进程内存中，有 `119.4 GiB`（`122276.60 MiB`）淤积在 `Node 0`（其中 `Private` 私有页 `128.2 GiB` 中 `119.0 GiB` 落在 `Node 0`）。工作集超单节点容量的服务只有两条出路：要么拆分为双实例分别以 `numactl --cpunodebind=0 --membind=0` 对齐单节点；要么单实例启动前置 `numactl --interleave=all`（MySQL 可开 `innodb_numa_interleave=ON`，OpenJDK 可按 GC 与堆规模评估开启 `-XX:+UseNUMA`）[[6]](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)。

### 1.4 AutoNUMA（`kernel.numa_balancing`）页迁移原理与长尾毛刺

Linux 默认开启的 AutoNUMA（`kernel.numa_balancing=1`）试图自动把线程与远端物理页迁往同一节点 [[7]](https://lwn.net/Articles/488709/)。因硬件缺乏低开销每页访问计数，主线 Linux 的自动 NUMA 均衡在进程自身 `task_work` 上下文（`task_numa_work()`）定期将批次 PTE 置为触发缺页的保护位（`PROT_NONE`）并刷 TLB；业务线程再次触碰该页即陷入次要缺页 `do_numa_page()`，若确认由远端核持续访问，便将对应页（`4 KiB` 或 `2 MiB` THP）迁移至本地节点 [[8]](https://doi.org/10.1145/2814328)。

在 `>128 GiB` 大内存库或已配 `interleave=all` 的实例上，多线程跨路共享缓冲池会令 AutoNUMA 反复制造全核 TLB 击落与跨节点乒乓搬运（Page Ping-Pong）：

```bash
$ egrep 'numa_pte_updates|numa_hint_faults|numa_pages_migrated' /proc/vmstat
numa_pte_updates 98451204
numa_hint_faults 41208930
numa_hint_faults_local 14835210
numa_pages_migrated 8934120
```

对已完成显式绑核或交错分配的核心库，若 `numa_pages_migrated` 达数千页/秒并引发规律性 `p999` 毛刺，应执行 `sysctl -w kernel.numa_balancing=0` 关停后台扫页。

## 第 2 章 · PCIe 代际算术、根复合体树与跨 Socket DMA 陷阱

纵向连接 `200G / 400G` 网卡、NVMe 盘与 GPU 的 PCIe 总线带宽已追平内存通道，插槽错配或链路降级会直接砍半整机 I/O 吞吐 [[10]](https://doi.org/10.1145/3230543.3230560)。

### 2.1 PCIe 3.0 至 6.0 编码开销与物理带宽算术（`tools/arith.py` 复算）

PCIe 每条全双工通道（Lane）含独立收发差分对，常见宽度为 `x1 / x4 / x8 / x16`。由符号速率 $`R_{\text{GT/s}}`$、线路编码效率 $`\eta`$ 与通道数 $`N_{\text{lanes}}`$ 计算单向十进制物理带宽 $`B_{\text{uni}}`$（`GB/s`，$`10^9\text{ B/s}`$）[[9]](https://pcisig.com/specifications/pciexpress/)：

$$
B_{\text{uni}} = \frac{R_{\text{GT/s}} \times \eta \times N_{\text{lanes}}}{8}, \qquad B_{\text{bi}} = 2 \times B_{\text{uni}}
$$

- **PCIe 3.0 / 4.0 / 5.0**：采用 NRZ 调制与 `128b/130b` 编码（效率 $`\eta = 128/130 \approx 98.46\%`$），速率依次翻倍为 `8.0`、`16.0`、`32.0 GT/s`。
- **PCIe 6.0**：为克服高频铜损改用每符号 `2 bit` 的 PAM4 达 `64.0 GT/s`，配定长 `242B/256B` FLIT 流控单元（含轻量 FEC 与 CRC，效率 $`\eta = 242/256 \approx 94.53\%`$）[[9]](https://pcisig.com/specifications/pciexpress/)。

用 `tools/arith.py pcie` 复算各代际 `x1`、`x16` 与故障降速档 `Gen3 x4`：

```bash
# 主流 AI / 存储标配：PCIe Gen5 x16
$ python3 tools/arith.py pcie 5 16
unidirectional 63.015 GB/s, bidirectional 126.031 GB/s

# Gen3 / Gen4 / Gen6 在 x1 与 x16 下的物理吞吐
$ python3 tools/arith.py pcie 3 1   # -> unidirectional 0.985 GB/s, bidirectional 1.969 GB/s
$ python3 tools/arith.py pcie 3 16  # -> unidirectional 15.754 GB/s, bidirectional 31.508 GB/s
$ python3 tools/arith.py pcie 4 1   # -> unidirectional 1.969 GB/s, bidirectional 3.938 GB/s
$ python3 tools/arith.py pcie 4 16  # -> unidirectional 31.508 GB/s, bidirectional 63.015 GB/s
$ python3 tools/arith.py pcie 5 1   # -> unidirectional 3.938 GB/s, bidirectional 7.877 GB/s
$ python3 tools/arith.py pcie 6 1   # -> unidirectional 7.562 GB/s, bidirectional 15.125 GB/s
$ python3 tools/arith.py pcie 6 16  # -> unidirectional 121.000 GB/s, bidirectional 242.000 GB/s

# 链路降级事故：Gen4 x16（31.508 GB/s）退化至 Gen3 x4
$ python3 tools/arith.py pcie 3 4
unidirectional 3.938 GB/s, bidirectional 7.877 GB/s
```

![PCIe Gen5 x16 单向 63.015 GB/s，Gen6 改用 PAM4](assets/06-numa-pcie-iommu/fig-04.svg)

由此可见：双口 `200G`（`400 Gbps` = `50.0 GB/s`）网卡插在 `PCIe 4.0 x16`（`31.508 GB/s`）槽位绝无可能跑满线速，必须配 `PCIe 5.0 x16`（`63.015 GB/s`）；而金手指灰尘令 `Gen4 x16` 跌至 `Gen3 x4`（`3.938 GB/s`）时，带宽直接缩水至 $`1/8`$。

### 2.2 TLP 事务层分包损耗：`MaxPayloadSize (MPS)` 与 `MaxReadRequestSize (MRRS)`

健康的 `PCIe 4.0 x16`（物理层 `31.508 GB/s`）实际有效 DMA 往往明显低于物理层上限（示意约 `25–27 GB/s`），损耗主要来自事务层报文（TLP）与数据链路层（DLL）封装开销 [[10]](https://doi.org/10.1145/3230543.3230560)：PCIe 3.0–5.0 每个 `64` 位寻址写 TLP 需附加 `16 B` TLP 头（开 ECRC 再加 `4 B`）、`6 B` DLL 序列号/LCRC 与 `2 B` 物理层定界符，固定包头至少 `24 B`。`lspci -vvv` 的 `DevCap / DevCtl` 暴露两个关键协商参数：

1. **`MaxPayloadSize (MPS)`**：单包最大载荷（`128 B`–`4096 B`），同路径所有桥与设备取最短板。若 BIOS 保守锁在 `128 B`，单包载荷效率仅 $`128/(128+24)=84.2\%`$；切至 `256 B` 或 `512 B` 即可回升至 `91.4%` 与 `95.5%`（内核可加 `pci=pcie_bus_perf` 自动协商最优值）。
2. **`MaxReadRequestSize (MRRS)`**：单次非投递读请求上限（常设 `512 B` 或 `4096 B`）。受限于在途事务标签（Tags，`256` 或 `1024` 个）与百纳秒往返延迟，驱动若误将 `MRRS` 压至 `128 B`，在途字节数不足以填满 PCIe 带宽时延积，读吞吐即掉入半速。

### 2.3 Root Complex 树、PCIe Switch 与跨 Socket 丢失 DDIO 的双重惩罚

多路服务器每颗物理 Socket（乃至 SNC/NPS 子域）各自内置独立的 PCIe 根复合体（Root Complex，RC），分别引出 `64–80` 条通道挂载对应半区槽位；8 卡 AI 节点还会在 Root Port 下串接 PCIe Switch（如 PEX89104），把同侧 `2` 块 GPU、`200G/400G` 网卡与本地 NVMe 聚在同一子树下 [[19]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs)。排障第一步通常是先用 `sysfs` 与 `lstopo` 查清设备归属节点 [[13]](https://www.open-mpi.org/projects/hwloc/)：

```bash
$ cat /sys/bus/pci/devices/0000:3b:00.0/numa_node
0
$ cat /sys/bus/pci/devices/0000:3b:00.0/local_cpulist
0-31,64-95
$ lstopo-no-graphics --whole-io
Machine (504GB total)
  Package L#0 -> NUMANode L#0 (P#0 252GB) + L3 L#0 (60MB)
    HostBridge -> PCIBridge 0000:3a:00.0 -> PCI 3b:00.0 (Net enp59s0f0, 200GbE)
  Package L#1 -> NUMANode L#1 (P#1 252GB) + L3 L#1 (60MB)
    HostBridge -> PCIBridge 0000:ae:00.0 (PCIe Switch) -> PCI b1:00.0 (GPU0) + PCI b5:00.0 (nvme4n1)
```

当 `200G` 网卡挂在 `Socket 0`（`Node 0`），而软中断、应用线程或消费 GPU 跑在 `Socket 1`（`Node 1`）时，每次收发包都会遭受双重重创：

![跨 Socket 错配使 DMA 横穿 UPI 并丢掉 DDIO 加速](assets/06-numa-pcie-iommu/fig-05.svg)

- **丢掉本地 `L3` DDIO 直写加速**：开启 Intel DDIO（Data Direct I/O）时，若接收缓冲区位于 `Socket 0` 本地内存，根复合体直接把网卡 DMA 数据写入 `Socket 0` 末级缓存 `L3`（Intel 初始白皮书称写分配上限为 `10%` LLC，较新平台默认占用 2 路缓存 way），本地核软中断直接命中 `L3`（典型约十余纳秒）而免去主存往返 [[11]](https://www.intel.com/content/dam/www/public/us/en/documents/technology-briefs/data-direct-i-o-technology-brief.pdf) [[12]](https://www.usenix.org/conference/atc20/presentation/farshin)。一旦缓冲区与消费线程落在远端 `Node 1`，`Socket 0` RC 无法把数据注入对端 `L3`，既污染本端 `L3` 又令远端 I/O 线程缓存未命中剧增（Farshin 等人实测升至本地无争用场景的 `20x`），被迫走跨路互联读写远端内存；而在本地高吞吐下，若在途描述符超出 DDIO 可用缓存路数，还会触发 *Leaky DMA* 把未读包提前逐出 `L3` [[12]](https://www.usenix.org/conference/atc20/presentation/farshin)。
- **双向挤占 UPI / Infinity Fabric 带宽**：跨路收包、读远端 NVMe 或喂远端 GPU 的流量全部压上跨槽互联通道，平白制造东西向拥塞（网卡多队列绑核详见 [`SRE-Network`](https://zyaochen.github.io/sre-network/)）。

## 第 3 章 · IOMMU/SMMU 重映射、IOTLB 击落风暴与 ACS 暗坑

在根复合体入口驻守着决定外设隔离与高吞吐开销的硬件单元——IOMMU（Intel 称 VT-d，AMD 称 AMD-Vi，ARM 称 SMMUv3） [[14]](https://docs.kernel.org/arch/x86/iommu.html)。

### 3.1 为什么必须有 IOMMU：防恶意 DMA 越界与 VFIO 虚机硬件直通

未启用 IOMMU 时，PCIe 设备发起 DMA 报文直接填写宿主机物理地址（HPA），带来两道硬伤：
1. **外设越界覆写宿主机**：故障固件或被篡改的恶意 PCIe 卡只需构造一条 Posted Write TLP，即可绕过 CPU MMU 权限直接覆写宿主机内核或窃取容器密钥 [[17]](https://doi.org/10.1145/2872362.2872379)。
2. **虚机直通无法落地**：KVM 客户机驱动只认客户机物理地址（GPA）（详见 [SYS-07](./07-kvm-qemu-memory.md)、[SYS-08](./08-virtio-vfio-offload.md)），缺乏硬件翻译则无法安全操纵物理网卡或 SR-IOV VF。

IOMMU 按 PCIe 设备号（`BDF` / StreamID）维护多级（典型四级）IOVA（I/O Virtual Address）页表 [[14]](https://docs.kernel.org/arch/x86/iommu.html) [[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)：直通给虚机的设备通常在启动时静态钉住整台虚机的 GPA→HPA 映射（不启用 vIOMMU 或内存热插拔时运行期基本无页表变动开销，启用 vIOMMU 时则需仿真与维护动态映射 [[15]](https://www.usenix.org/legacy/event/atc11/tech/final_files/Amit.pdf)）；而宿主机内核动态 DMA 在收发包或提交块 I/O 时动态调用 `dma_map_*()` 建映射，完成后立即调用 `dma_unmap_*()` 拆除映射 [[14]](https://docs.kernel.org/arch/x86/iommu.html) [[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)。

### 3.2 `100G/200G` 下的 IOTLB Shootdown 风暴：Strict、Lazy 与 Passthrough 权衡

IOMMU 内置高速缓存 IOTLB（支持 ATS 的外设还带本地 Dev-IOTLB），性能黑洞正出在 `dma_unmap` 撕毁页表时的缓存失效同步上 [[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)：

1. **Strict 严格模式（`iommu.strict=1`）**：为保证缓冲区释放后即不可被旧映射访问，每次 `dma_unmap` 都需向根复合体失效队列提交指令并同步等待硬件刷空 IOTLB（启用 ATS 的外设还须等待设备侧 Dev-IOTLB 失效响应；Markuze 等人在 Intel Sandy Bridge 上测得单次 IOTLB 失效约 `2,000` 周期且受锁串行化）[[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg) [[17]](https://doi.org/10.1145/2872362.2872379)。`100G/200G` 网卡高频 `unmap` 撞上失效队列与 IOVA 分配锁时，典型可烧掉 `15%–30%` 整机 CPU（高吞吐场景量级示意）。
2. **Lazy 延迟批量模式（`iommu.strict=0`）**：Linux 原生即支持每 `10 ms`（`IOVA_DEFAULT_FQ_TIMEOUT`）或攒满批次后触发全局 IOTLB 刷新，但早期全局锁竞争严重；Peleg 等人在 USENIX ATC 2015 提出了每核刷新队列与每核 IOVA 缓存（Magazine）以消除多核锁瓶颈（在 `16` 核 `10 Gb/s` 网卡基准上达到无 IOMMU 吞吐的 `88.5%–100%`）[[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)。高吞吐 `100G` 场景下延迟批量模式通常可将 CPU 损耗压至个位数百分点（典型示意约 `3%–7%`），代价是留出最长约 `10 ms` 的延迟释放窗口。
3. **Passthrough 宿主机旁路（`iommu.passthrough=1` / `iommu=pt`）**：面向自有可信硬件裸金属节点的黄金配置。宿主机物理驱动建立 `1:1` 恒等映射，彻底绕开动态 IOVA 页表与 IOTLB 刷新，CPU 损耗 `<1%`；同时 IOMMU 硬件保持激活，交给 `vfio-pci` 直通虚机的设备仍自动进入独立隔离域受严格页表保护 [[18]](https://docs.kernel.org/admin-guide/kernel-parameters.html)。

![裸金属开 passthrough=1 消除 15%–30% IOMMU 损耗](assets/06-numa-pcie-iommu/fig-06.svg)

`10` 秒确认节点是否误入严格模式：

```bash
# DMA = 严格模式 (strict=1)，DMA-FQ = 延迟批量 (strict=0)，identity = passthrough=1 旁路
$ head -n 5 /sys/kernel/iommu_groups/*/type
==> /sys/kernel/iommu_groups/12/type <==
DMA
$ dmesg | grep -iE 'iommu|DMAR|AMD-Vi'
[    1.412088] iommu: Default domain type: Translated
[    1.412090] iommu: DMA domain TLB invalidation policy: strict mode

# perf top 如下符号合计超过 10%–15% 即为 IOTLB 同步风暴
$ perf top -g --no-children
  14.82%  [kernel]  [k] qi_submit_sync
   6.45%  [kernel]  [k] intel_iommu_tlb_sync
   4.91%  [kernel]  [k] alloc_iova_fast
```

受控机房裸金属节点在 `GRUB_CMDLINE_LINUX` 追加 `iommu.passthrough=1` 滚动重启，即可无损收回两成 CPU 算力。

### 3.3 PCIe ACS（访问控制服务）拦截同 Switch P2P DMA 的性能暗坑

在多租户虚机场景下，若同一颗 PCIe Switch 下两块卡分属不同租户，允许 Switch 横向直转会绕开树根处的 CPU IOMMU 造成越界访问。因此开启虚拟化时 BIOS 常默认置位 Switch 端口的 PCIe ACS（Access Control Services）重定向位（`UpFwd+` / `ReqRedir+`）[[9]](https://pcisig.com/specifications/pciexpress/) [[19]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs)：

![开启 ACS 迫使同 Switch P2P DMA 绕回根复合体](assets/06-numa-pcie-iommu/fig-07.svg)

在单租户 AI 训练节点上，ACS 置位会让原本在 Switch 芯片内横向直达的 GPUDirect RDMA 发生折返跑：`200G` RDMA 卡写隔壁 GPU `BAR1` 的 TLP 被 Switch 拦截强行上送 CPU 根复合体，经 IOMMU 查表后再沿同一条上行 `x16` 链路折返下行写入 HBM，显著拉低跨机 P2P 吞吐（高负载下可腰斩，严重时甚至触发通信挂起）[[19]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs)。

```bash
$ lspci -vvv | egrep '^[0-9a-f]{2}:|ACSCtl:'
ae:00.0 PCI bridge: Broadcom / LSI PEX89104 PCIe Gen5 Switch
        ACSCtl: SrcValid+ TransBlk- ReqRedir+ CmpltRedir+ UpFwd+ EgressCtrl- DirectTrans-
```

多租户切卡虚机宿主机必须保留 ACS 开启（否则整颗 Switch 合并为单个 `iommu_group` 无法拆卡直通）；整机独占的裸金属或容器化 AI 节点则应在 BIOS 关闭 ACS 或执行 `setpci -s <BDF> ECAP_ACS+0x6.w=0000` 清零重定向位恢复芯片内直通（详见 [SYS-18](./18-ai-node-architecture.md)）。

## 第 4 章 · CXL 内存池化与异构分层内存（Tiered Memory）

单颗 CPU 封装最多引出 `8–12` 条 DDR5 通道，扩容至 `2 TiB` 若靠高价 `128/256 GiB` 3DS TSV 内存条成本翻倍；而在公有云集群中，Azure 统计整机核心售罄时最高有 `25%` 内存因无法跨机调配沦为「搁浅内存（Stranded Memory）」（而 DRAM 可占服务器成本的 `50%`）[[21]](https://doi.org/10.1145/3575693.3578835)。CXL（Compute Express Link）正是为解耦引脚与容量墙而生 [[20]](https://computeexpresslink.org/cxl-specification/)。

### 4.1 复用 PCIe 5.0/6.0 物理层的三子协议：`CXL.io`、`CXL.cache` 与 `CXL.mem`

CXL 完全复用 PCIe 5.0（`32.0 GT/s`）与 6.0（`64.0 GT/s` PAM4）物理层及 `E3.S`/CEM 插槽，在链路层多路复用三条子协议 [[20]](https://computeexpresslink.org/cxl-specification/)：
1. **`CXL.io`**：等价 PCIe，负责设备枚举、配置空间与传统 DMA；
2. **`CXL.cache`**：允许加速器以 `64 B` 缓存行粒度一致性缓存主机内存（配 `CXL.io` 构成 Type 1 网卡，自带显存双向一致构成 Type 2 加速器）；
3. **`CXL.mem`**：允许主机 CPU 直接用 `Load/Store` 指令按 `64 B` 缓存行粒度读写扩展器内的 DDR4/DDR5 内存池（配 `CXL.io` 构成 CXL Type 3 内存扩展器）。单张 `PCIe 5.0 x8` Type 3 卡即可在不占主板 DIMM 槽的前提下扩展单向约 `31.5 GB/s`、`512 GiB–2 TiB` 容量，CXL 2.0 引入基于 Switch 的内存池化，CXL 3.0 进一步标准化多主机头设备（MHD）与动态容量设备（DCD）共享内存池 [[21]](https://doi.org/10.1145/3575693.3578835)。

### 4.2 `250 ns` 延迟定位：填平跨路 DRAM 与微秒级 NVMe 之间的百倍断层

CXL 内存定位于跨路 DRAM 与高速 NVMe 之间的「温数据层（Warm Tier）」：

![CXL.mem 延迟 250 ns，填平跨路内存与闪存断层](assets/06-numa-pcie-iommu/fig-08.svg)

综合 TPP（ASPLOS 2023）给出的各层存储介质延迟区间（主存 `80–140 ns`、CXL 内存 `170–250 ns`、SSD `10–40 μs`）与 Pond（ASPLOS 2023）的池化延迟建模（本地 DRAM `85 ns`、8 路池化 `155 ns`、16 路池化 `180 ns`、32/64 路 `>270 ns`）[[21]](https://doi.org/10.1145/3575693.3578835) [[22]](https://doi.org/10.1145/3582016.3582063)，取一组典型量级示意：本地 Socket DDR5（`Node 0`）基准约 `80 ns`（`1.00x`）；跨 Socket 远端 DDR5（`Node 1`，UPI `1 跳`）约 `140 ns`（`1.75x`）；直连 CXL Type 3 扩展内存（`CPU-less`）约 `250 ns`（`3.13x`，跨级联 Switch 会进一步升高）；而本地 PCIe Gen5 NVMe Swap（`4 KiB`）约 `15000 ns`（`15 μs`，慢 `187.5x`）。`250 ns` 的 `CXL.mem` 让溢出工作集免于坠入慢近两百倍的磁盘换页深渊。

### 4.3 Linux `CPU-less` NUMA 节点暴露与冷热页自动升降级（TPP / MGLRU）

Linux 6.x 复用 NUMA 抽象管理 CXL 分层内存 [[22]](https://doi.org/10.1145/3582016.3582063)：
1. **挂载为 `CPU-less` 节点**：UEFI 经 ACPI CEDT/HMAT 上报延迟属性，`cxl_acpi` 与 `dax_kmem` 将其上线为无 CPU 的远端节点（如双路机器新增 `cpus:` 为空的 `Node 2`）：

```bash
$ cxl list -Mu
[{"memdev":"mem0", "ram_size":"512.00 GiB", "host":"0000:3c:00.0"}]
$ daxctl reconfigure-device --mode=system-ram dax0.0
$ numactl -H | grep -E 'node 2'
node 2 cpus:
node 2 size: 524288 MB
```

2. **冷页下沉（Demotion）与热页提升（Promotion）**：开启 `/sys/kernel/mm/numa/demotion_enabled=1` 后，本地 DDR5 水线告急时 `kswapd0` 直接将老化冷页下沉迁往 `250 ns` 的 CXL `Node 2` 而非刷 Swap；同时内核 `NUMA_BALANCING_MEMORY_TIERING`（即 `kernel.numa_balancing=2`，吸收 Meta TPP ASPLOS 2023 机制）借助缺页提示采样 CXL 页热度并将热页提回本地 DDR5（社区也在结合 MGLRU/DAMON 探索冷热识别）；按 Pond 论文对 158 个负载的评估，可在 `1%–5%` 性能差距内降低 `7%` DRAM 成本，而 TPP 论文在 CXL 1.1 样片上将分层内存与全本地基线的差距收敛到 `<1%`（较默认 Linux 提升最高 `18%`）[[21]](https://doi.org/10.1145/3575693.3578835) [[22]](https://doi.org/10.1145/3582016.3582063)（大模型推理将百 GiB KV Cache 卸载至 CXL 的工程实践见 [`GPU-26｜系统｜CXL：一致性互连与 KV offload 工程化`](https://zyaochen.github.io/zero-to-gpu/26-cxl/)）。

## 第 5 章 · 三起故障复盘

### 5.1 【示意】双路 `256 GiB` 数据库宿主机空闲 `40%` 内存，爆发 MySQL Swap Insanity

- **现象**：（以下按 Jeremy Cole 2010 年剖析的 MySQL Swap Insanity 机制构造现代硬件示意场景；原文以 `64 GB` 内存、`48 GB` InnoDB 缓冲池的双路四核机器为例，实测 `Node 0` 占 `30.45 GB`、`Node 1` 占 `20.75 GB`、`swapcache` 达 `13.81 GB` [[6]](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)。）双路 `256 GiB`（`Node 0/1` 各 `128 GiB`）主机运行单实例 MySQL（`innodb_buffer_pool_size = 160 GiB`）。夜间 `mysqldump` 备份期间 SQL `p99` 从 `3 ms` 升至 `1.8 s`；`free -g` 显示整机仍剩 `104 GiB`（逾 `40%`）空闲，但 `vmstat` 的 `si/so` 持续换入换出，Swap 盘 `util` 达 `100%`。
- **根因**：`mysqld` 未加 `numactl` 启动，主线程首次触页把前 `115 GiB` 缓冲池塞满 `Node 0`；在默认本地优先策略下，备份线程在 `Node 0` 产生的 Page Cache 压穿本地水线，若叠加 `vm.zone_reclaim_mode` 非零优先本地回收与较高 `swappiness`，`kswapd0` 会成批换出 `Node 0` 上的缓冲池匿名页而非释放 `Node 1` 空闲页框与缓存。
- **根治**：将 `vm.zone_reclaim_mode` 保持为 `0`、调低 `vm.swappiness` 止血；在服务启动配置中固化 `numactl --interleave=all`（或较新版本 MySQL 的 `innodb_numa_interleave=ON`），重启后用 `numastat -p` 确认双节点内存接近 `50% : 50%` 均衡。

### 5.2 【示意】裸金属存储网关升级内核激活 IOMMU Strict 模式，烧掉 `28%` CPU

- **现象**：配双口 `100G` 网卡与 `12` 块 NVMe 的裸金属存储节点从 `4.19` 升级至某发行版 `5.15` 内核后，单机读吞吐从 `18.5 GB/s` 跌至 `11.2 GB/s`，`4 KiB` 随机读 `p99` 翻 `6` 倍，`%sys + %soft` 上涨 `28%` [[16]](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg) [[18]](https://docs.kernel.org/admin-guide/kernel-parameters.html)。
- **根因**：该发行版新内核的编译配置或启动参数启用了 `Translated` + `strict mode` IOMMU（注：主线 Linux 5.15+ 在 x86 上默认是 `IOMMU_DEFAULT_DMA_LAZY`，仅在显式配置 `CONFIG_IOMMU_DEFAULT_DMA_STRICT`、`iommu.strict=1` 或 ARM64 等平台下默认进入严格模式）；每秒 `400 万` 次网络与 NVMe `dma_unmap_sg` 使 `64` 个逻辑核争抢失效队列锁，自旋卡在 `qi_submit_sync` 等硬件 IOTLB 刷空。
- **根治**：`perf top` 抓出 `qi_submit_sync` 占 `19.4%`；自有裸金属集群追加 `iommu.passthrough=1` 重启，确认组类型切为 `identity` 后内核 CPU 立降 `27.5%`，`18.5 GB/s` 吞吐恢复。

### 5.3 【示意】转接卡金手指氧化致网卡退化至 `Gen3 x4`，木桶效应拖垮 `64` 卡训练

- **现象**：`64` 卡预训练作业在机房断电重启后单步耗时从 `1.42 s` 恶化至 `3.85 s`，全组 GPU 周期性阻塞在 `ncclAllReduce`，`ethtool` 查网口速率与丢包均正常。
- **根因**：全集群巡检 `lspci -vvv` 抓出 `node-07` 的 `3b:00.0` 网卡额定 `LnkCap: Speed 16GT/s, Width x16`（`31.508 GB/s`），实测变成 `LnkSta: Speed 8GT/s (downgraded), Width x4 (downgraded)`（退化为 `Gen3 x4`，仅剩 `3.938 GB/s` 即 $`1/8`$）[[9]](https://pcisig.com/specifications/pciexpress/) [[10]](https://doi.org/10.1145/3230543.3230560)。Riser 卡金手指微氧化令链路训练自动降宽降速自保，单卡短板拖慢其余 `63` 卡。
- **根治**：清洁金手指更换 Riser 卡恢复 `16GT/s x16 (ok)`，并将 `LnkCap == LnkSta` 校验纳入开机自动污点（Taint）门禁。

## 第 6 章 · Runbook：NUMA 偏斜、PCIe 降速与 IOMMU 开销排障清单

遇到局部换页、外设半速或内核软中断异常冲高时，先按下方决策树十分钟定界，再逐项执行 12 条量化检查：

![按内存偏斜、链路速率与页表热点三路定界拓扑故障](assets/06-numa-pcie-iommu/fig-09.svg)

- [ ] **1. 核查 NUMA 域数量、`SNC/NPS` 切分与距离矩阵**：执行 `numactl -H`。判据：节点数超物理 Socket 数即开启了 `SNC` 或 `NPS2/4`；凡存在 `distances >= 21` 或 `31`，核心服务必须制定亲和策略。
- [ ] **2. 筛查大内存单实例节点偏斜（防 Swap Insanity）**：执行 `numastat -p <pid>`。判据：工作集超单节点容量 `80%` 的单实例在 `Node 0` 占比 `>90%` 且他节点空闲时，启动前置 `numactl --interleave=all`（或开 `innodb_numa_interleave=ON` / `-XX:+UseNUMA`）。
- [ ] **3. 清零危险的 `vm.zone_reclaim_mode`**：执行 `sysctl vm.zone_reclaim_mode`。判据：数据库与混部宿主机必须为 `0`；若为 `1` 立即执行 `sysctl -w vm.zone_reclaim_mode=0`。
- [ ] **4. 量化远端访存占比与 UPI/IF 互连饱和度**：查 `numastat` 的 `numa_foreign` 并跑 `perf stat -e node-loads,node-load-misses -a -- sleep 5`（及 `uncore_upi` / `amd_df` PMU）。判据：绑核服务远端访存（`remote`）占比 `>20%` 时，重对齐 `cpunodebind` 与 `membind`。
- [ ] **5. 审计 AutoNUMA 扫页与乒乓迁移毛刺**：间隔 `10 s` 采 `/proc/vmstat` 中 `numa_pages_migrated`。判据：`>128 GiB` 实例或已配 `interleave=all` 节点若 `numa_pages_migrated > 1000 pages/s` 伴 `p999` 抖动，设 `sysctl -w kernel.numa_balancing=0`。
- [ ] **6. 全量比对 PCIe `LnkCap` 与 `LnkSta` 协商状态**：执行 `lspci -s <BDF> -vvv | egrep 'LnkCap:|LnkSta:'`。判据：凡出现 `downgraded`（如 `Gen5/Gen4 x16` 掉至 `8GT/s` 或 `x4`），立即摘除节点清洁金手指或换 Riser 卡。
- [ ] **7. 校验 TLP `MaxPayloadSize` 与 `MaxReadRequestSize`**：执行 `lspci -s <BDF> -vvv | egrep 'DevCap:|DevCtl:'`。判据：高速卡生效 `MaxPayload >= 256 bytes`、`MaxReadReq >= 512 bytes`；锁在 `128 bytes` 时调 BIOS 或加 `pci=pcie_bus_perf`。
- [ ] **8. 对齐网卡/NVMe 根复合体节点与中断绑核（保 DDIO）**：比对 `/sys/bus/pci/devices/<BDF>/numa_node` 与 `/proc/irq/<IRQ>/smp_affinity_list`。判据：队列中断与收包线程必须绑在 `local_cpulist` 同 Socket 核心，严禁跨路丢掉本地 `L3` DDIO。
- [ ] **9. 检查 PCIe AER 链路重传告警**：执行 `lspci -s <BDF> -vvv | grep -A 5 -E 'UESta:|CESta:'`。判据：`BadTLP`、`BadDLLP` 或 `Replay Timer Timeout` 持续增长时提前换卡换线。
- [ ] **10. 定界 IOMMU 模式与 IOTLB 击落损耗**：查 `dmesg | grep -i iommu`、`/sys/kernel/iommu_groups/*/type` 与 `perf top`。判据：`iotlb_sync` / `qi_submit_sync` 合计 `>15%` 且类型为 `DMA` 时，可信裸金属切 `iommu.passthrough=1`，多租户不可信外设切 `iommu.strict=0`。
- [ ] **11. 排查专用训练节点 PCIe Switch ACS 拦截**：执行 `lspci -vvv | grep ACSCtl:`。判据：单租户 GPUDirect 节点若 Switch 显示 `ReqRedir+ / UpFwd+` 致 P2P 腰斩，在 BIOS 或用 `setpci` 按端口关闭 ACS 重定向。
- [ ] **12. 监控 CXL `CPU-less` 分层内存升降级水线**：执行 `cxl list -HMv`、查 `/sys/kernel/mm/numa/demotion_enabled` 与 `/proc/vmstat` 的 `pgdemote_*`（如 `pgdemote_kswapd`、`pgdemote_direct`）及 `pgpromote_success`。判据：确保 CXL 仅承接冷页且无高频乒乓提升，严禁把低延迟主线程 `membind` 到 `250 ns` 节点。

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：衔接片内 `L1/L2/L3` 延迟阶梯、`64 B` 伪共享与内存控制器 EDAC 纠错。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：深入每节点水线计算、`kswapd` 回收与 `2 MiB / 1 GiB` 大页。
- 📎 [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：在 KVM 下将宿主机物理 NUMA 透传为客户机 `vNUMA` 防止盲目跨跳。
- 📎 [SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)：基于本篇 IOMMU 页表与 `iommu_group` 拆解 SR-IOV 与 VFIO 硬件直通。
- 📎 [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：用 Kubelet `Topology Manager` 自动对齐容器的 CPU、内存与 PCIe 外设节点。
- 📎 [SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)：扩展至 8 卡 HGX 双轨 PCIe Switch 与 NVSwitch 机内拓扑。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总 `numa` 跨跳延迟与 `pcie` 编码带宽公式。
- 📎 [`GPU-26｜系统｜CXL：一致性互连与 KV offload 工程化`](https://zyaochen.github.io/zero-to-gpu/26-cxl/)：详解大模型推理利用 `CXL.mem` 停放与回载百 GiB 级 KV Cache。

## 参考文献

[1] Ulrich Drepper. What Every Programmer Should Know About Memory (Red Hat, 2007) [https://people.freebsd.org/~lstewart/articles/cpumemory.pdf](https://people.freebsd.org/~lstewart/articles/cpumemory.pdf)

[2] Christoph Lameter. NUMA (Non-Uniform Memory Access): An Overview (ACM Queue, Vol. 11, Issue 7, 2013) [https://doi.org/10.1145/2508834.2513149](https://doi.org/10.1145/2508834.2513149)

[3] Intel Corporation. Intel 64 and IA-32 Architectures Optimization Reference Manual Volume 1 (ID 671488, Version 051, 2023) [https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html](https://www.intel.com/content/www/us/en/content-details/671488/intel-64-and-ia-32-architectures-optimization-reference-manual-volume-1.html)

[4] AMD Corporation. AMD EPYC 9004 Series Architecture Overview (Publication 58015, Rev. 1.3, 2023) [https://www.amd.com/content/dam/amd/en/documents/epyc-technical-docs/tuning-guides/58015-epyc-9004-tg-architecture-overview.pdf](https://www.amd.com/content/dam/amd/en/documents/epyc-technical-docs/tuning-guides/58015-epyc-9004-tg-architecture-overview.pdf)

[5] Linux Kernel Organization. NUMA Memory Policy (mempolicy) Documentation (2024) [https://docs.kernel.org/admin-guide/mm/numa_memory_policy.html](https://docs.kernel.org/admin-guide/mm/numa_memory_policy.html)

[6] Jeremy Cole. The MySQL "Swap Insanity" Problem and the Effects of the NUMA Architecture (Jeremy Cole's Blog, 2010) [https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)

[7] Jonathan Corbet. AutoNUMA: the other approach to NUMA scheduling (LWN.net, 2012) [https://lwn.net/Articles/488709/](https://lwn.net/Articles/488709/)

[8] Fabien Gaud, Baptiste Lepers, Justin Funston, Mohammad Dashti, Alexandra Fedorova, Vivien Quéma, Renaud Lachaize & Mark Roth. Challenges of Memory Management on Modern NUMA Systems (Communications of the ACM, 2015) [https://doi.org/10.1145/2814328](https://doi.org/10.1145/2814328)

[9] PCI-SIG. PCI Express Base Specification Revision 6.0.1 (PCI-SIG Consortium, 2022) [https://pcisig.com/specifications/pciexpress/](https://pcisig.com/specifications/pciexpress/)

[10] Rolf Neugebauer, Gianni Antichi, José Fernando Zazo, Yury Audzevich, Sergio López-Buedo & Andrew W. Moore. Understanding PCIe Performance for End Host Networking (ACM SIGCOMM, 2018) [https://doi.org/10.1145/3230543.3230560](https://doi.org/10.1145/3230543.3230560)

[11] Intel Corporation. Intel Data Direct I/O Technology (Intel DDIO): A Primer (Technical Brief, 2012) [https://www.intel.com/content/dam/www/public/us/en/documents/technology-briefs/data-direct-i-o-technology-brief.pdf](https://www.intel.com/content/dam/www/public/us/en/documents/technology-briefs/data-direct-i-o-technology-brief.pdf)

[12] Alireza Farshin, Amir Roozbeh, Gerald Q. Maguire Jr. & Dejan Kostić. Reexamining Direct Cache Access to Optimize I/O Intensive Applications for Multi-hundred-gigabit Networks (USENIX ATC, 2020) [https://www.usenix.org/conference/atc20/presentation/farshin](https://www.usenix.org/conference/atc20/presentation/farshin)

[13] Brice Goglin et al. Hardware Locality (hwloc / lstopo): Portable Abstraction of Hierarchical Topologies (Open MPI / Inria, 2024) [https://www.open-mpi.org/projects/hwloc/](https://www.open-mpi.org/projects/hwloc/)

[14] Linux Kernel Organization. x86 IOMMU Support (Intel VT-d & AMD-Vi) Documentation (2024) [https://docs.kernel.org/arch/x86/iommu.html](https://docs.kernel.org/arch/x86/iommu.html)

[15] Nadav Amit, Muli Ben-Yehuda, Dan Tsafrir & Assaf Schuster. vIOMMU: Efficient IOMMU Emulation (USENIX ATC, 2011) [https://www.usenix.org/legacy/event/atc11/tech/final_files/Amit.pdf](https://www.usenix.org/legacy/event/atc11/tech/final_files/Amit.pdf)

[16] Omer Peleg, Adam Morrison, Benjamin Serebrin & Dan Tsafrir. Utilizing the IOMMU Scalably (USENIX ATC, 2015) [https://www.usenix.org/conference/atc15/technical-session/presentation/peleg](https://www.usenix.org/conference/atc15/technical-session/presentation/peleg)

[17] Alex Markuze, Adam Morrison & Dan Tsafrir. True IOMMU Protection from DMA Attacks: When Copy is Faster than Zero Copy (ACM ASPLOS, 2016) [https://doi.org/10.1145/2872362.2872379](https://doi.org/10.1145/2872362.2872379)

[18] Linux Kernel Organization. Kernel Parameters Documentation: iommu.passthrough & iommu.strict (2024) [https://docs.kernel.org/admin-guide/kernel-parameters.html](https://docs.kernel.org/admin-guide/kernel-parameters.html)

[19] NVIDIA Corporation. NCCL Documentation: GPU Troubleshooting — GPU Direct & PCI Access Control Services (ACS) (NVIDIA Documentation, 2026) [https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#pci-access-control-services-acs)

[20] Compute Express Link Consortium. Compute Express Link (CXL) Specification Revision 3.1 (CXL Consortium, 2023) [https://computeexpresslink.org/cxl-specification/](https://computeexpresslink.org/cxl-specification/)

[21] Huaicheng Li et al. Pond: CXL-Based Memory Pooling Systems for Cloud Platforms (ACM ASPLOS, 2023) [https://doi.org/10.1145/3575693.3578835](https://doi.org/10.1145/3575693.3578835)

[22] Hasan Al Maruf et al. TPP: Transparent Page Placement for CXL-Enabled Tiered-Memory (ACM ASPLOS, 2023) [https://doi.org/10.1145/3582016.3582063](https://doi.org/10.1145/3582016.3582063)

---

上一篇：[SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md) · [目录](./README.md) · 下一篇：[SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)
