# SYS-00｜索引｜SRE-System：地图、篇目与阅读路径

> 🎯 **这本书解决什么问题**：SRE 遇到的系统级故障横跨五个世代——单机 Linux 内核的调度毛刺、Direct Reclaim 内存回收与脏页回写冻结，多路服务器 NUMA 跨跳、PCIe 降速与 KVM 双层页表开销，容器运行时的 PID 1 僵尸、CFS 周期节流与 OverlayFS/PLEG 卡死，Kubernetes 集群里的 `WorkingSet` 误驱逐、混部 L3 Cache 冲刷与 CSI 挂载锁死，直到万卡 AI 集群里的锁页内存风暴、百 GB Checkpoint 卡盘、GPU 降频慢节点与静默数据损坏（SDC）。单看现象各异，仔细分析全在回答同样的四个底层问题。本书把从单机 OS 到云原生与 AI 基础设施的系统知识串成一套完整工程体系，每篇配齐内核机制、定量算例、公开故障复盘和一份可直接执行的排障清单。
>
> 使用方式：想系统打通底层原理，从 SYS-01 按顺序读；带着线上告警或容量评审问题来的，直接按下面的症状路径跳读，或先翻 SYS-21（排障清单与公开系统故障总表）和 SYS-22（七组系统算术公式与复算脚本）。文中公开数据核对于 2026 年 12 月。

## 一句话主张

从单机 Linux 内核到 KVM 虚拟化、容器运行时、Kubernetes 混部集群，再到万卡 AI 异构服务器，计算基础设施换了五轮，SRE 始终死守四个系统维度：算执行与调度（时间片给谁、何时被抢占或卡在不可中断睡眠与锁队列）、管地址与容量（虚拟地址怎样映射到物理页与显存、页表/TLB/回收水线何时触发抖动或 OOM）、控持久化与吞吐（一次读写跨过 VFS、页缓存、块层与 NVMe/并行存储要付多少延迟与写放大）、建隔离与保护机制（把故障与噪声邻居关进 cgroups、微虚机与硬件拓扑边界，并用 eBPF 和硬件遥测提前摘除亚健康节点）。

![计算基础设施换了五轮，SRE 始终死守四个系统维度](assets/00-overview/fig-01.svg)

| 维度 | 回答的核心问题 | 典型指标与工具 | 首次重点展开 |
|---|---|---|---|
| 执行与调度 | 指令在流水线跑多快、线程何时上核、为何 CPU 不满却出现长尾毛刺或 D 状态卡死 | IPC/CPI、Runqueue、EEVDF、`nr_throttled`、Futex/RCU、`perf`/`offcputime` | SYS-01、SYS-02、SYS-05、SYS-11 |
| 地址与容量 | 虚拟内存、页缓存、大页、NUMA 远端与 GPU 锁页内存怎样分配与回收 | RSS/PSS/WorkingSet、TLB miss、Direct Reclaim、`oom_score_adj`、Pinned Memory | SYS-03、SYS-06、SYS-15、SYS-18 |
| 持久化与吞吐 | 读写穿过页缓存、`io_uring`、块层、NVMe 与分布式存储时瓶颈落在哪一跳 | `dirty_ratio`、`iostat` 队列深度、NVMe WAF、OverlayFS 层数、GDS、Checkpoint 耗时 | SYS-04、SYS-12、SYS-17、SYS-19 |
| 隔离与保护机制 | 容器、微虚机、在离线混部与异构 GPU 节点怎样阻断连带受波及并自动隔离硬件故障 | Namespace、cgroups v2 PSI、Firecracker/Kata、RDT L3/MBA、DCGM Xid/ECC/SDC | SYS-07、SYS-10、SYS-13、SYS-16、SYS-20 |

## 篇目

全书共 23 篇（21 篇正文分单机内核、硬件与虚拟化、容器运行时、集群与混部、AI 系统五层，外加 SYS-21、SYS-22 两篇索引卷），合计约 79 万字符、208 张配图（含总览 2 张与各篇 8–9 张）。每篇末尾附一份可检验的 Runbook 清单，23 篇共 277 项检查（其中正文 21 篇为 253 项），SYS-21 按值班定界顺序重排并汇总系统级故障案例库；SYS-22 收录七组核心系统工程公式，配套标准库脚本 `tools/arith.py`（20 个公式子命令 + `run NN/all` 逐章脚本）可逐条复算。

| # | 层 | 篇目 | 图 | 字符 |
|---|---|---|---|---|
| 01 | 内核 | [CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md) | 9 | 3.2 万 |
| 02 | 内核 | [进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md) | 9 | 3.2 万 |
| 03 | 内核 | [虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md) | 9 | 3.4 万 |
| 04 | 内核 | [文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md) | 9 | 3.4 万 |
| 05 | 内核 | [系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md) | 9 | 3.2 万 |
| 06 | 硬件与虚拟化 | [服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md) | 9 | 3.6 万 |
| 07 | 硬件与虚拟化 | [计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md) | 9 | 3.4 万 |
| 08 | 硬件与虚拟化 | [I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md) | 9 | 3.3 万 |
| 09 | 硬件与虚拟化 | [启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md) | 9 | 3.5 万 |
| 10 | 容器运行时 | [Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md) | 9 | 3.4 万 |
| 11 | 容器运行时 | [cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md) | 9 | 3.4 万 |
| 12 | 容器运行时 | [镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md) | 9 | 3.2 万 |
| 13 | 容器运行时 | [强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md) | 9 | 3.4 万 |
| 14 | 集群与混部 | [Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md) | 9 | 3.1 万 |
| 15 | 集群与混部 | [Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md) | 9 | 3.3 万 |
| 16 | 集群与混部 | [在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md) | 9 | 3.6 万 |
| 17 | 集群与混部 | [云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md) | 9 | 3.4 万 |
| 18 | AI 系统 | [AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md) | 9 | 3.4 万 |
| 19 | AI 系统 | [AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md) | 9 | 3.5 万 |
| 20 | AI 系统 | [异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md) | 9 | 3.4 万 |
| 23 | 硬件与虚拟化 | [万台宿主机 OS 与内核大版本原地升级：驱逐预算、kexec 切换与无感灰度回滚](./23-fleet-kernel-os-upgrades.md) | 8 | 3.7 万 |
| 21 | 索引 | [系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md) | 9 | 4.0 万 |
| 22 | 索引 | [系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md) | 9 | 3.7 万 |

## 阅读路径

![按线上症状五分钟定位到对应篇目与排障清单](assets/00-overview/fig-02.svg)

| 你手上的问题 | 先读 | 再读 |
|---|---|---|
| 监控看容器或主机平均 CPU 不到 30%，业务 P99 延迟却周期性上升百毫秒 | SYS-02、SYS-11 | SYS-01、SYS-07 |
| 主机 Load Average 冲上百但 CPU 空闲，大量进程卡在 `D` 状态杀不掉 | SYS-02、SYS-04 | SYS-17、SYS-21 第 3 章 |
| 频繁触发 `Exit Code 137`、`OOMKilled` 或 Kubelet `Evicted`，分不清真泄漏还是缓存 | SYS-03、SYS-15 | SYS-06、SYS-11 |
| 大内存机器偶发几十秒 I/O 冻结，或 NVMe SSD 尾延迟与磨损异常 | SYS-04、SYS-17 | SYS-22 第 3–4 章 |
| 想在生产安全抓取内核态锁竞争、系统调用热点或阻塞栈，不敢敲 `strace` | SYS-05 | SYS-01、SYS-02 |
| 云主机 `%st` 偏高、大内存虚机热迁移不收敛，或在评估 SR-IOV / DPU 裸金属 | SYS-06、SYS-07 | SYS-08、SYS-22 第 5 章 |
| 节点报 `PLEG is not healthy`、容器停不掉（30 秒强杀）、僵尸进程满溢 | SYS-10、SYS-12 | SYS-09、SYS-15 |
| 要给多租户平台或 AI 代码执行 Agent 选安全沙箱（gVisor vs Kata vs Firecracker） | SYS-13 | SYS-07、SYS-10 |
| 推进 K8s 在离线混部，担心批处理冲刷在线服务 L3 Cache 和内存带宽 | SYS-14、SYS-16 | SYS-11、SYS-15 |
| 接手万卡 GPU 集群，遇到锁页内存 OOM、Checkpoint 卡死、`Xid 79/48` 或慢卡降频 | SYS-18、SYS-19 | SYS-20、SYS-22 第 6–7 章 |
| 推进万台物理机 Linux OS / 内核大版本原地升级，核算 PDB 并发、`kexec`/热迁移与 A/B 回退窗口 | SYS-23、SYS-09 | SYS-07、SYS-15 |
| 值班被叫醒需要在 5 分钟内完成单机与节点定界，或设计系统混沌演练 | SYS-21 | 对应篇目的最后一章 |

## 与我其他系列的分工

| 主题 | 在这里 | 在别处 |
|---|---|---|
| 可靠性目标、度量、事故、变更与 Agent 完整链路 | 只落到主机、内核、容器与异构节点的具体资源水线与自愈控制环 | [SRE-RunBook](https://zyaochen.github.io/sre-runbook/) |
| 协议栈、Clos 机房、骨干多活、云原生 eBPF 与万卡 RDMA 网络 | 只讲单机软中断抢占、PCIe Root Complex 拓扑与主机存储通路，网络面直接外链 | [SRE-Network](https://zyaochen.github.io/sre-network/) |
| B+Tree/LSM 引擎、Raft/etcd 共识、数据库多活、缓存/流存储与 AI 数据基础设施 | SYS-04、SYS-17、SYS-19 只讲 VFS、脏页回写、`io_uring`、NVMe 块层、CSI 挂载与 Checkpoint 落盘通路 | [SRE-Data](https://zyaochen.github.io/sre-data/) |
| PKI/mTLS 证书防雪崩、零信任与 KMS/Vault、内核 eBPF 安全、供应链与 GPU 机密计算 | SYS-09、SYS-10、SYS-13 只讲安全启动链路、Namespace 隔离边界与 seccomp/微虚机沙箱机制 | [SRE-Security](https://zyaochen.github.io/sre-security/) |
| 直方图与 OTel 采集背压、TSDB 高基数治理、列式日志/尾部采样、持续剖析与 FinOps | SYS-05、SYS-11、SYS-20 只讲单机 `perf`/eBPF 动态追踪、PSI 压力信号与硬件 Xid/ECC 遥测 | [SRE-Observability](https://zyaochen.github.io/sre-observability/) |
| 限流、弃载、重试、熔断、自动扩缩、配置推送、渐进发布、功率封顶与全局切流的运行时控制 | SYS-15、SYS-16、SYS-20 只讲节点侧驱逐、混部压制与降频信号，集群级扩缩、限流和训练作业控制环外链 | [SRE-Control](https://zyaochen.github.io/sre-control/) |
| 供电链、UPS 与柴发、制冷与热余量、物理故障域、硬件故障率与维修完整链路 | SYS-01、SYS-20 只讲 MCE、Xid、ECC 与静默损坏的主机侧信号，机群故障率、维修完整链路与机房供电制冷外链 | [SRE-Facility](https://zyaochen.github.io/sre-facility/) |
| GPU 算力池化、万卡训练编排、在线推理显存、模型网关与 Agent 防失控 | SYS-18–20 聚焦单节点驱动、内存、存储 I/O 与硬件自愈，多机 AI 平台编排外链 | [SRE-AI Infra](https://zyaochen.github.io/sre-ai-infra/) |
| JVM/Go/Python/Node.js 内存与 GC、进程内并发、客户端 SDK、消息幂等与在线真实取证 | SYS-02、SYS-03、SYS-11 讲 Linux 内核调度与 cgroup 机制，语言运行时与进程内诊断外链 | [SRE-Runtime](https://zyaochen.github.io/sre-runtime/) |
| IaC 状态与漂移、CI/CD 交付流水线、多集群多租户治理、混沌工程与区域级冷启动 | SYS-12、SYS-15 聚焦单机容器运行时与节点级驱逐，集群交付与控制面平台外链 | [SRE-Platform](https://zyaochen.github.io/sre-platform/) |
| 全球多 CDN 编排、多级 HTTP 缓存与源站护盾、V8 Isolate 边缘计算与端侧弱网韧性 | SYS-01..20 聚焦机房内 Linux 内核、虚拟化与 K8s 节点，机房外边缘分发与客户端韧性外链 | [SRE-Edge](https://zyaochen.github.io/sre-edge/) |
| CUDA 编程模型、Tensor Core、GEMM/FlashAttention 算子内核与 NCCL 源码 | SYS-18 至 SYS-20 专讲内核驱动、锁页内存、GDS 存储、Checkpoint、DRA 调度与硬件 Xid/SDC 运维 | [从 0 开始 GPU 优化](https://zyaochen.github.io/zero-to-gpu/) |
| vLLM / SGLang / llama.cpp 推理引擎内部页表、调度器与投机解码实现 | SYS-18、SYS-19 从操作系统与存储基础设施核算 Pinned Memory 与 KV Cache 卸载带宽 | [从 0 开始 vLLM](https://zyaochen.github.io/zero-to-vllm/)、[从 0 开始 SGLang](https://zyaochen.github.io/zero-to-sglang/) |
| 分布式算法演进史、22 起跨层大停机逐分钟解剖、50 道开放架构推演题与 TLA+/DES 形式化仿真 | 本书聚焦一线值班排障、定量算术与 Runbook，协议理论、跨层全栈事故、评审推演与形式化仿真外链五卷编外体系 | [分布式算法演进录](https://zyaochen.github.io/distributed-algorithms/)、[世界级生产事故解剖录](https://zyaochen.github.io/outage-anatomy/)、[SRE 架构评审与故障推演](https://zyaochen.github.io/sre-review-drills/)、[可靠性形式化验证与故障仿真](https://zyaochen.github.io/reliability-verification/)、[生产故障现场取证与排障实录](https://zyaochen.github.io/sre-debugging-labs/) |

## 限制

- **事实与数字全部来自公开资料**：处理器与总线规范（Intel/AMD/ARM、PCI-SIG、NVMe、UEFI、OCI）、SOSP / OSDI / EuroSys / FAST / NSDI 论文、Linux 内核与 Kubernetes 官方文档，以及公开发布的故障复盘报告；每处事实带内联引用，可直接核查。
- **算例是理论模型与示意参数**：可由仓库内的 `tools/arith.py` 逐条复算，正文已写明适用前提与失效边界，不替代目标硬件上的真实压测。
- **排障与调优命令上线前需演练**：不同 Linux 发行版内核版本、文件系统、容器运行时与 GPU 固件的行为和阈值存在差异，涉及 `sysctl`、cgroups 水线、块设备、热补丁与 GPU 重置的写操作请先在实验环境验证。
