# SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因

> **一句话**：调度器只依据静态 `requests` 完成装箱承诺，节点侧 `kubelet` 与 Linux 内核才掌管物理内存与 CPU 的实时生死裁决——脱离 `Node Allocatable` 切片硬墙、`oom_score_adj` 比例公式、`WorkingSet` 热缓存口径与同步/异步双路清理机制，既解释不了为何一台 `512 GiB` 节点上申请 `4 GiB` 的核心微服务会在整机 OOM 中拿到 `992` 的高危分值先于重型批处理陪葬，也分不清容器究竟死于自身撞墙、邻居连坐、页缓存误驱逐，抑或存活探针超时补发的 `SIGKILL (137)`。
>
> 🎯 **这篇文档解决什么问题**：继 `SYS-14` 讲清 Pod 如何经打分与 NUMA 对齐落到节点后，运行期最频发、最易误判的事故集中在内存治理与异常退出归因：明明配了 `--kube-reserved`，业务容器上涨时 `sshd` 与 `containerd` 依旧失联；Grafana 里 `container_memory_working_set_bytes` 长期贴着 `limits.memory` 走，扩容后依然贴顶甚至触发 `Evicted`；Pod 报 `Exit Code 137`，研发坚称堆内存仅用四成绝无泄漏；多进程容器单个子 Worker 被杀后主进程假活黑洞流量。本篇从 Kubelet 源码、cAdvisor 统计与 Linux `mm/oom_kill.c` 出发，建立可复算、可定界的节点资源治理体系。
>
> 使用方式：第 1 章拆解 `Node Allocatable` 容量方程、systemd 切片与 `--enforce-node-allocatable` 失配后果；第 2 章推导三类 QoS Class 向 `cpu.weight` 与 `oom_score_adj` 的映射，揭示大内存节点分值退化与 `PodPriority` 脱钩陷阱；第 3 章复算 `WorkingSet`、`RSS` 与冷热页缓存差异；第 4 章对比 Kubelet `10 s` 异步驱逐与内核毫秒级同步 OOM，拆解 `Exit Code 137` 三重真凶及 `1.28+` Swap 与 `memory.oom.group=1`（`1.32` 新增 `singleProcessOOMKill` 开关）演进；第 5 章复盘三起典型故障。线上排障可直接跳至第 6 章执行 12 项量化 Runbook。公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **只设 `--kube-reserved` 而不配齐 `--enforce-node-allocatable=pods,kube-reserved,system-reserved`，预留仅停留在调度数字扣减，物理内存毫无硬隔离**。`Capacity = Allocatable + kube-reserved + system-reserved + eviction-hard` 必须落实为 systemd 顶层 Slice 的 `memory.max` 硬上限 [[1]](https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/)；漏配强制参数时 `kubepods.slice` 上限悬空为 `max`，未封顶 `Burstable` 容器突增即可抽干整机空闲页，将 `sshd`、`containerd` 与 `kubelet` 拖入全局直接回收活锁。
- **`Burstable` 的 `oom_score_adj` 以整机内存为分母按申请占比倒扣，在 `512 GiB` 大内存节点上近乎丧失区分度**。按公式 $`\min(\max(3, 1000 - \lfloor 1000 \times \text{Req} / \text{Cap} \rfloor), 999)`$ [[4]](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/qos/policy.go)，在可用 `MemTotal` 为 `500 GiB` 的 `512 GiB` 机器上，申请 `4 GiB` 的核心微服务仅占 `0.8%`，分值高达 `992`，与申请 `512 MiB` 的批处理（`999` 分）同样脆弱；叠加除 `system-node-critical` 外 K8s 默认不把 `PodPriority` 映射进 `Burstable` 的 `oom_score_adj` [[8]](https://github.com/kubernetes/kubernetes/issues/131169)，核心在线服务必须配齐 `requests == limits` 升入 `Guaranteed`（固定 `-997`）才能获得免死保护。
- **Kubelet 与监控采信的 `WorkingSet` 等于 `usage - inactive_file`，把全部 `active_file` 热页缓存算作不可瞬丢负载**。`128.0 GiB` 节点已用 `118.0 GiB`、冷文件缓存 `inactive_file = 14.0 GiB`、热文件缓存 `active_file = 40.0 GiB` 时，`WorkingSet` 高达 `104.0 GiB`，`memory.available` 为 `24.0 GiB`，距 `4.0 GiB` 硬驱逐线剩 `+20.0 GiB` 余量 [[9]](https://github.com/google/cadvisor/blob/master/lib/container/libcontainer/handler.go)。`tar` 归档、日志采集或模型权重重读刷热 `active_file` 后，即便匿名堆 `anon` 平稳不变，也会推高 `WorkingSet` 触发误驱逐。
- **Kubelet `Evicted` 与内核 `OOMKilled` 响应周期相差三个数量级，`10 s` 异步轮询拦不住毫秒级内存尖峰**。`eviction_manager` 默认按 `housekeeping-interval=10s` 轮询 cAdvisor [[11]](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/eviction/eviction_manager.go)，仅能优雅清理分钟级爬升；若进程在 `80 ms` 内并发缺页击穿 `memory.max` 或整机水位，内核缺页慢路径以 `0 s` 延迟同步调用 `out_of_memory()` 直发 `SIGKILL (9)`，Kubelet 事后仅能回填 `OOMKilled`。
- **`Exit Code 137` 仅代表死于信号 `9`（`128 + 9`），须联查 `lastState.terminated.reason` 与 `dmesg` 拆清三重真凶**。除子容器撞 `memory.max` 与父级 Slice/整机 OOM 连坐外，大量 `Exit Code 137` 的 `reason` 实为 `Error`——根源是 GC 停顿卡住 `livenessProbe`，Kubelet 发 `SIGTERM` 等满 `30 s` 宽限期未退后补发 `SIGKILL` [[19]](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/) [[23]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)；多进程容器半死黑洞则需靠 K8s `1.28` 起在 cgroup v2 节点默认启用的 `memory.oom.group=1` 原子清理（`1.32` 新增 `singleProcessOOMKill` 回退开关）[[16]](https://github.com/kubernetes/kubernetes/pull/117793)。

围绕全书四个核心维度：执行与调度拆解 QoS 到 `cpu.weight` 的非均匀映射及 GC/节流诱发探针强杀的时序耦合；地址与容量贯通 `Node Allocatable`、`oom_score_adj`、`WorkingSet` 双 LRU 口径与 `LimitedSwap`；持久化与吞吐解析日志备份刷热页缓存及 `nodefs`/`imagefs`/inode 磁盘压力驱逐；隔离与护栏落地顶层 Slice 硬墙、`memory.oom.group=1` 与 12 项排障 Runbook。底层 cgroups v2 机制见 `SYS-11`，硬件级缓存与带宽隔离见 `SYS-16`。

| 章节 | 回答的线上问题 | 核心源码与内核接口 | 首选排障命令 |
|---|---|---|---|
| 第 1 章 · Node Allocatable | 为何配了 `kube-reserved` 仍保不住 `sshd` 与 `kubelet`？ | `kubepods.slice`、`memory.max` | `kubectl describe node`、`cat memory.max` |
| 第 2 章 · QoS 与 OOM 分值 | 为何 `512 GiB` 机上 `4 GiB` 核心服务 `oom_score_adj` 达 `992`？ | `policy.go`、`/proc/<pid>/oom_score_adj` | `cat /proc/<pid>/oom_score_adj` |
| 第 3 章 · WorkingSet 口径 | 为何堆内存平稳，读大文件却让 `working_set` 贴顶被驱逐？ | `cAdvisor handler.go`、`active_file` | `grep -E 'anon|file' memory.stat` |
| 第 4 章 · 驱逐与 137 归因 | `Evicted` 与三类 `Exit Code 137` 在内核与 Kubelet 如何分流？ | `eviction_manager.go`、`memory.oom.group` | `kubectl get pod -o yaml`、`dmesg -T` |
| 第 5–6 章 · 复盘与 Runbook | 误驱逐、半死黑洞与探针雪崩如何十分钟定界止损？ | 三起典型故障 + 12 项量化清单 | 综合诊断流水线 |

---

## 第 1 章 · 节点可分配容量（`Node Allocatable`）与三档预留护栏

单台物理机接入集群的第一步，是在业务负载与宿主操作系统之间划出物理隔离带 [[1]](https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/)。线上「单个业务 Pod 内存上涨把整台宿主机拖成 `NotReady` 失联孤岛」的事故，根源多在于混淆了「调度器数字扣减」与「cgroup 物理硬墙」。

### 1.1 容量四分法方程：`Capacity` 如何扣减出 `Allocatable`

按 SIG-Node `Node Allocatable` 规范 [[2]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/node-allocatable.md)，Kubelet 探知硬件总容量 `Capacity` 后扣除三块安全垫，才向 API Server 上报可供业务 Pod 调度的 `Allocatable`：

$$\text{Allocatable} = \text{Capacity} - \text{kube-reserved} - \text{system-reserved} - \text{eviction-threshold}$$

以标称 `128.0 GiB` 内存的生产节点为例：
1. **`kube-reserved`（`4.0 GiB`）**：供 `kubelet`、`containerd`、CNI 插件与节点监控守护进程消耗；随单机 Pod 密度（`110` 升至 `250`）阶梯上调。
2. **`system-reserved`（`1.0 GiB`）**：供 `systemd`、`sshd`、`systemd-journald`、`udev`、`chronyd` 等宿主 OS 守护进程使用。
3. **`eviction-threshold`（`eviction-hard`，`4.0 GiB`）**：留给 Kubelet 压力驱逐器的预警缓冲垫（`memory.available<4Gi`），赶在内核全局 `kswapd` 活锁前异步清场 [[10]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。
4. **`Node Allocatable`（`119.0 GiB`）**：净可用池（$`128.0 - 4.0 - 1.0 - 4.0 = 119.0\text{ GiB}`$），调度器 `NodeResourcesFit` 不允许整机 Pod 的 `requests.memory` 总和越过 `119.0 GiB`。

![未锁死 kubepods.slice 硬顶，业务突发直接挤死守护进程](assets/15-kubelet-qos-eviction/fig-01.svg)

### 1.2 systemd cgroup 切片结构与 `--enforce-node-allocatable` 漏配灾难

在 cgroups v2 统一树与 `--cgroup-driver=systemd` 标准配置下 [[6]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，Kubelet 将节点进程装入 `/sys/fs/cgroup/` 下三棵并列顶层 Slice（需用 `systemd` 驱动而非 `cgroupfs`，否则 `systemctl daemon-reload` 会按 Unit 快照覆写并冲掉容器配额）：

```text
/sys/fs/cgroup/ (cgroup2fs)
├── kubepods.slice/                          # 全部 Pod 总牢笼 (memory.max 锁死 119.0 GiB)
│   ├── kubepods-pod<UID>.slice/             # Guaranteed Pod 直挂子组 (oom_score_adj = -997)
│   ├── kubepods-burstable.slice/            # Burstable Pod 共享超售池
│   └── kubepods-besteffort.slice/           # BestEffort Pod 最低优池 (oom_score_adj = 1000)
├── kube-reserved.slice/ (或 runtime.slice)  # kubelet + containerd (-999, 预留 4.0 GiB)
└── system.slice/                            # sshd + systemd-journald (预留 1.0 GiB)
```

生产环境的关键配置隐患是 `--enforce-node-allocatable` 默认仅含 `pods`，甚至在部分自建脚本中被置空 [[1]](https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/)：

- **漏配 `pods` 封顶（`enforceNodeAllocatable: []`）**：`kube-reserved` 只改了 API 对象数字，内核 `/sys/fs/cgroup/kubepods.slice/memory.max` 仍是无上限的 `max`。一旦未设 `limits`（或大 `limits`）的 `Burstable` Pod 堆内存失控膨胀，会直接吞光预留给守护进程与驱逐垫的全部 `9.0 GiB` 物理页。尽管 `kubelet` 与 `containerd` 的 `oom_score_adj` 为 `-999`，`system.slice` 下的 `sshd` 会话子进程与 `journald` 却常为 `0` 分而先遭内核 OOM 击杀；更严重的是，在 OOM 触发前数秒内，整机所有内存分配（含 `kubelet` 发心跳、`containerd` 响应 PLEG、`sshd` fork 登录 Shell）全部卡死在同步 Direct Reclaim 自旋锁上，节点失联超过 `node-monitor-grace-period`（历史默认 `40 s`，K8s `1.32+` 默认 `50 s`）后沦为 `NotReady` 孤岛。
- **漏配 `kube-reserved` 与 `system-reserved` 封顶**：即便锁住了 `kubepods.slice` 的 `119.0 GiB`，若 `containerd` 流式日志缓冲或节点监控组件自身发生内存泄漏，无上限的守护切片照样会吃穿整机物理内存。

生产加固需在 `KubeletConfiguration` 中配齐三项隔离（预先启用对应 systemd `.slice` 单元）：

```yaml
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
cgroupDriver: systemd
kubeReserved: {cpu: "1000m", memory: "4Gi", ephemeral-storage: "10Gi"}
systemReserved: {cpu: "500m", memory: "1Gi", ephemeral-storage: "5Gi"}
evictionHard:
  memory.available: "4Gi"
  nodefs.available: "10%"
  nodefs.inodesFree: "5%"
  imagefs.available: "15%"
  pid.available: "10%"
kubeReservedCgroup: "/kube-reserved.slice"
systemReservedCgroup: "/system.slice"
enforceNodeAllocatable: ["pods", "kube-reserved", "system-reserved"]
```

落盘后核验 `/sys/fs/cgroup/kubepods.slice/memory.max` 精确返回 `127775277056`（`119.0 GiB`），业务容器泄漏被限制在 `kubepods.slice` 内，不影响 `sshd` 与 `kubelet`。

---

## 第 2 章 · 三类 QoS Class 如何编译进内核 `cpu.weight` 与 `oom_score_adj`

Pod Spec 中没有手动指定 `qosClass` 的字段。Kubelet 在 `GetPodQOS` 中完全依据所有容器（含常规 `initContainers`）`requests` 与 `limits` 的对称性自动推导三级 QoS [[3]](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/)，并编译为 systemd 切片路径、`cpu.weight` 与 `/proc/<pid>/oom_score_adj`。

### 2.1 三级 QoS 判定法则与 `cpu.weight` 对数二次映射

1. **`Guaranteed`**：每个容器均显式设置了 CPU 和内存的 `requests` 与 `limits`，且严格满足 `requests.cpu == limits.cpu` 及 `requests.memory == limits.memory`（任一 Sidecar 漏设即降级为 `Burstable`）。
2. **`BestEffort`**：所有容器均未设置任何 CPU 或内存的 `requests` 与 `limits`。
3. **`Burstable`**：其余全部情况（如仅设 `requests.cpu` 规避节流，或 `limits.memory > requests.memory`）。

![三级 QoS 将 Pod 规格编译为内核权重、硬墙与 OOM 分值](assets/15-kubelet-qos-eviction/fig-02.svg)

在 CPU 争抢路径上，cgroups v1 将每核折算为 `1024` `cpu.shares`（区间 `[2, 262144]`），而 cgroups v2 将 `cpu.weight` 收窄至 `[1, 10000]`（默认 `100`）。`KEP-2254` 最初采用的线性公式 `1 + ((x - 2) * 9999) / 262142` 令 `1` 核（`shares=1024`）仅得权重 `39`，小规格容器比例严重失真；OCI 运行时库 `opencontainers/cgroups`（`runc`）于 2025 年在容器层改用对数二次曲线并向上取整平滑转换（`ConvertCPUSharesToCgroupV2Value`）[[5]](https://github.com/opencontainers/cgroups/blob/main/utils.go)：

$$\text{cpu.weight} = \left\lceil 10^{\left(\frac{(\log_2(\text{cpuShares}))^2 + 125\log_2(\text{cpuShares})}{612} - \frac{7}{34}\right)} \right\rceil$$

由此容器层 `BestEffort`（`shares=2`）映射为最低权重 `1`，`1` 核（`shares=1024`）精准对应 `100`，`256` 核打满 `10000`（注：kubelet 自身 `pkg/kubelet/cm/cgroup_manager_linux.go` 的 `getCPUWeight` 为 Pod/QoS 切片仍沿用线性公式，`1` 核切片权重为 `39`）。因全部 `BestEffort` 容器被圈禁在二级子组 `kubepods-besteffort.slice`（顶层 `cpu.weight = 1`）内，即便 `100` 个 `BestEffort` 容器死循环跑满 CPU，在顶层与单个直挂 `kubepods.slice` 的 `1` 核 `Guaranteed` Pod 切片（线性权重 `39`）争抢时也仅分走约 `2.5%` 时间片（若按容器层二次权重 `100` 计则不足 `1%`）。

### 2.2 `oom_score_adj` 公式拆解与 `512 GiB` 节点的 `992` 分反直觉陷阱

Linux 内核 `mm/oom_kill.c` 中的 `oom_badness()` 将进程实际物理占用（RSS + 页表 + Swap）与折算为页数的 `/proc/<pid>/oom_score_adj`（`[-1000, 1000]`，其中 `-1000` 直接免疫）相加且不在 `1000` 处截断上限（`/proc/<pid>/oom_score` 导出区间为 `[0, 2000]`），挑最高分进程发送 `SIGKILL` [[7]](https://docs.kernel.org/filesystems/proc.html)。Kubelet 在 `pkg/kubelet/qos/policy.go` 中硬编码了三级偏置公式 [[4]](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/qos/policy.go)：

```go
const (
    KubeletOOMScoreAdj    = -999 // kubelet / containerd / kube-proxy
    guaranteedOOMScoreAdj = -997 // Guaranteed 与 system-node-critical 关键 Pod 均为 -997（Pod Sandbox pause 容器为 -998）
    besteffortOOMScoreAdj = 1000 // BestEffort 容器无视实际 RSS，直接顶格 1000
)
// Burstable 容器：按 requests.memory 占整机物理内存 Capacity 的千分比倒扣，钳位在 [3, 999]
oomScoreAdjust := min(max(3, 1000 - (1000 * memoryRequestBytes) / machineMemoryCapacityBytes), 999)
```

写成数学公式即：

$$\text{oom\_score\_adj}_{\text{Burstable}} = \min\!\left(\max\!\left(3,\; 1000 - \left\lfloor \frac{1000 \times \text{memoryRequestBytes}}{\text{machineMemoryCapacityBytes}} \right\rfloor\right),\; 999\right)$$

在早期 `16 GiB` 小节点上，申请 `4 GiB` 占整机 `25%`，可得 `750` 分的保护。但在当代标配 `512 GiB` 内存的大规格混部节点上，分母膨胀酿成了严峻的大基数坍缩陷阱。扣除 BIOS、`crashkernel` 与内核 `vmemmap` 页表描述符（`8 GiB`）后，宿主机可用 `MemTotal`（`machineMemoryCapacityBytes`）典型值为 `500 GiB`，逐一核算各规格负载分值：

- **`BestEffort`（未设规格，`0 MiB`）**：固定 `1000` 分，整机缺页首杀；
- **边缘批处理 `Burstable`（`512 MiB`）**：占 `0.1%`，得 `999` 分（仅比 `BestEffort` 低 `1` 分）；
- **核心交易微服务 `Burstable`（申请 `4 GiB`）**：仅占整机 `0.8%`，$`1000 - \lfloor 1000 \times 4 / 500 \rfloor = 992`$，拿到高达 `992` 分（即便按理想 `512 GiB` 整除亦高达 `993` 分）。
- **重型中间件 `Burstable`（`32 GiB`）**：得 `936` 分；分布式缓存（`128 GiB`）得 `744` 分；独占半台机器（`250 GiB`）才降至 `500` 分。

![512 GiB 节点上申请 4 GiB 的核心服务，OOM 分值高达 992](assets/15-kubelet-qos-eviction/fig-03.svg)

一旦节点无 `BestEffort` Pod 且触发 `kubepods.slice` 或整机级 OOM，已跑满 `8 GiB`（占整机千分之 `16`）的核心微服务等效总分达 $`992 + 16 = 1008`$（`oom_badness()` 不在 `1000` 处截断），反而高于实际仅用 `512 MiB` 的边缘批处理（$`999 + 1 = 1000`$），会在整机 OOM 中先于批处理被选中击杀。更深的巨坑在于：除 `system-node-critical` 会直接赋予 `-997` 外，Kubernetes 默认不把其他 `PodPriority`（`PriorityClass`）映射进 `Burstable` 的 `oom_score_adj` [[8]](https://github.com/kubernetes/kubernetes/issues/131169)——高优先级仅在调度抢占与 Kubelet 用户态驱逐时有效，内核 OOM Killer 对其完全失明。因此，在大内存节点保护在线核心服务的关键原则是：配齐 CPU 与内存 `requests == limits` 升入 `Guaranteed`（锁死 `-997`），并开启 cgroups v2 `MemoryQoS`（`KEP-2570`）以 `memory.min`/`memory.low` 护住承诺物理页 [[18]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos)。

---

## 第 3 章 · K8s 监控最大迷思：`container_memory_working_set_bytes` vs `rss` vs `cache`

Prometheus 与 Grafana 标准容器大盘默认展示 `container_memory_working_set_bytes` 而非 `container_memory_rss`。线上大量「无泄漏却内存贴顶报警」与「堆平稳却惨遭 Kubelet 驱逐」的悬案，多源于对 `WorkingSet` 口径的误判 [[13]](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/)。

### 3.1 cAdvisor 源码分析：为何将全部 `active_file` 算进 `WorkingSet`？

在 cgroups v2 下，cAdvisor 的 `lib/container/libcontainer/handler.go`（`setMemoryStats`）从容器 `memory.current` 与 `memory.stat` 提取四项指标 [[9]](https://github.com/google/cadvisor/blob/master/lib/container/libcontainer/handler.go)：

```go
ret.Memory.Usage = cgroupStats.MemoryStats.Usage.Usage       // memory.current 总物理页
ret.Memory.RSS   = cgroupStats.MemoryStats.Stats["anon"]     // 进程堆、栈、匿名 mmap
ret.Memory.Cache = cgroupStats.MemoryStats.Stats["file"]     // Page Cache + tmpfs/shmem
// 关键逻辑：WorkingSet 仅从总用量扣除「非活跃冷文件页 inactive_file」！
ret.Memory.WorkingSet = max(0, ret.Memory.Usage - cgroupStats.MemoryStats.Stats["inactive_file"])
```

写成物理页恒等式：

$$\text{WorkingSet} = \text{Usage} - \texttt{inactive\_file} = \texttt{anon} + \mathbf{\texttt{active\_file}} + \texttt{kernel}\;(\texttt{slab} + \texttt{pagetables} + \texttt{sock})$$

回顾 `SYS-03` 的双 LRU 链表动力学 [[14]](https://lwn.net/Articles/815342/)：首次 `read()`/`write()` 生成的文件缓存页挂入冷链表 `inactive_file`，缺页时可微秒级无损丢弃；一旦该页在回收前被第二次访问，内核即调用 `mark_page_accessed()` 将其晋升入热链表 `active_file`。Kubelet 据此作出保守假设：`inactive_file` 等效于空闲内存，而强拆 `active_file` 会引发高频硬缺页抖动，故将其全额计入难以快速释放的 `WorkingSet` [[10]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。

### 3.2 算例复算：`128.0 GiB` 节点的 `104.0 GiB` WorkingSet 与 `+20.0 GiB` 驱逐余量

调用配套复算脚本 `tools/arith.py evict 128 118 14 4` 核验一台 `128.0 GiB` 节点的驱逐水位：

```bash
$ python3 tools/arith.py evict 128 118 14 4
WorkingSet 104.0 GiB, available 24.0 GiB, margin +20.0 GiB
```

该节点已用 `Usage = 118.0 GiB`（表面物理空闲仅 `10.0 GiB`），根 `memory.stat` 拆出 `anon + slab = 64.0 GiB`、热文件缓存 `active_file = 40.0 GiB`、冷文件缓存 `inactive_file = 14.0 GiB`，硬驱逐线 `eviction-hard` 设为 `4.0 GiB`。Kubelet 三步判定算式为：
1. **节点工作集**：$`\text{WorkingSet} = 118.0 - 14.0 = 104.0\text{ GiB}`$（把 `40.0 GiB` 热缓存悉数保留）；
2. **可用内存**：$`\text{memory.available} = 128.0 - 104.0 = 24.0\text{ GiB}`$（等价于空闲 `10.0 + 14.0 = 24.0 GiB`）；
3. **驱逐安全余量**：$`\text{Margin} = 24.0 - 4.0 = +20.0\text{ GiB}`$。

![104.0 GiB WorkingSet 把热页缓存全算作不可回收负载](assets/15-kubelet-qos-eviction/fig-04.svg)

### 3.3 为何 `tar` 或加载大模型权重让监控贴顶？五秒鉴别真内存泄漏

只要容器内持续读写磁盘，Linux VFS 就会利用 `memory.max` 限额内的全部富余空间缓存文件页。当 `tar` 打包归档、Fluentd 紧随应用 `write()` 之后立即 `read()` 同一块新写日志页（写建页 + 读二次触碰直接升入 `active_file`），或训练框架多轮扫描本地 Safetensors 权重时，`active_file` 会把 `WorkingSet` 顶到 `limits.memory` 的 `98%` 以上——即便把 Limit 翻倍，新空间仍会被更多文件缓存填满 [[13]](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/)。

这里潜藏着内核与 Kubelet 的关键认知差异：内核深知干净文件页可随时降级回收，不会因为纯磁盘 Page Cache 满载而触发 `OOMKilled`；但用户态 Kubelet 驱逐器与内存 HPA 只看 `WorkingSet` 数字，会把攒满 `active_file` 的无辜 `Burstable` 容器当成超额恶霸优先 `Evicted`。排障时直接读取容器 `memory.stat` 即可一锤定音：

```bash
awk '/^(anon|shmem|active_file|inactive_file|slab) / {printf "%-16s %8.2f MiB\n", $1, $2/1048576}' \
  /sys/fs/cgroup/kubepods.slice/.../cri-containerd-<CID>.scope/memory.stat
```

- **`anon` 或 `shmem`（含 `/dev/shm` 内存盘）逼近 `memory.max`**：不可回收页持续膨胀，属真内存泄漏，触顶必遭内核 `OOMKilled`；
- **`anon` 低企平稳、`active_file` 占总用量六成以上**：属热页缓存膨胀，对批处理流改用 `O_DIRECT`、`posix_fadvise(..., POSIX_FADV_DONTNEED)` 读后即弃缓存，或设置 `memory.high` 强制内核提前老化回收文件页。

---

## 第 4 章 · 两种截然不同的「被杀」现场：Kubelet `Evicted` vs 内核 `OOMKilled`

值班现场常把 `Pod Status: Evicted` 与 `OOMKilled (Exit Code 137)` 混称为「爆内存挂了」。实则二者分处用户态轮询协程与内核缺页异常慢路径，度量口径与时间分辨率相差三个数量级 [[10]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) [[12]](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/oom-events)。

![Kubelet 异步驱逐看 WorkingSet，内核同步 OOM 只看物理极限](assets/15-kubelet-qos-eviction/fig-05.svg)

### 4.1 Kubelet 节点压力驱逐：五维信号、排序规则与 `10 s` 轮询盲区

Kubelet 在 `eviction_manager.go` 的 `synchronize()` 循环中默认按 `10 s` 周期（内部 `evictionMonitoringPeriod`，文档称 `housekeeping-interval`）轮询五项常用不可压缩资源信号 [[11]](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/eviction/eviction_manager.go)：
- **内存信号**：`memory.available`（默认硬水线 `< 100Mi`，生产常设 `1Gi`–`4Gi`），越线打上 `MemoryPressure`（`NoSchedule`）污点；
- **存储与元数据信号**：根盘 `nodefs.available<10%`、根盘 inode `nodefs.inodesFree<5%`、容器镜像盘 `imagefs.available<15%`，越线打上 `DiskPressure` 污点；
- **进程槽信号**：`pid.available`（无内置默认硬水线，生产常配如 `<10%`），防御 Fork 炸弹耗尽全局 `pid_max`，越线打上 `PIDPressure` 污点。

`eviction-soft` 允许配置持续观察期（如 `1m30s`）与优雅停机上限，而一旦跌破 `eviction-hard` 则以 `0 s` 宽限期立即强杀驱逐 [[10]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。挑选牺牲 Pod 时，`rankMemoryPressure` 严格按两档排序：第一顺位为全部 `BestEffort` Pod 及 `WorkingSet > requests.memory` 的超额 `Burstable` Pod（先杀低 `PodPriority`，同优先级按超用字节数 $`\text{WorkingSet} - \text{requests.memory}`$ 从大到小清理）；最后兜底才轮到未超额 `Burstable` 与 `Guaranteed` Pod。

为何配了 `eviction-hard=4Gi` 仍频发内核 `OOMKilled`？根因是 `10 s` 异步采样拦不住毫秒级内存尖峰：`t = 0.0 s` 轮询测得 `available = 16 GiB > 4 GiB` 后休眠 `10 s`；`t = 3.2 s` 时某容器在 `80 ms` 内并发缺页狂吞 `18 GiB` 匿名页，CPU 在内核缺页慢路径尝试 Direct Reclaim 失败后，以 `0 s` 延迟同步调用 `out_of_memory()` 直发 `SIGKILL (9)`，容器 `memory.events` 的 `oom_kill` 计数 `+1`；直到 `t = 10.0 s` Kubelet 苏醒，仅能收尸回填 `OOMKilled` 与退出码 `137`。

![10 s 异步轮询拦不住 80 ms 内存尖峰直撞内核同步 OOM](assets/15-kubelet-qos-eviction/fig-06.svg)

### 4.2 `Exit Code 137` 三重真凶归因树：自杀、连坐与探针超时假象

按 shell 约定，`137 = 128 + 9（SIGKILL）` 仅表示容器 `PID 1` 被信号 `9` 强杀 [[22]](https://man7.org/linux/man-pages/man1/bash.1.html)，绝不自动等价于容器自身内存泄漏。排障需交叉比对 Pod `lastState.terminated.reason` 与宿主机 `dmesg -T`：

![同为 Exit Code 137，按 reason 与 dmesg 三步锁死真凶](assets/15-kubelet-qos-eviction/fig-07.svg)

1. **真凶一：子容器撞上自身 `memory.max`（自杀型 OOM）**。`reason: OOMKilled`，容器 `memory.events` 中 `oom_kill > 0`，`dmesg` 显示 `constraint=CONSTRAINT_MEMCG` 且 `oom_memcg` 与 `task_memcg` 指向同一个 `.../cri-containerd-<CID>.scope`（`limit of /kubepods/.../cri-containerd`）。常见诱因为 JVM 堆外 Direct Memory/Metaspace 失算、glibc Arena 碎片，或往 `/dev/shm` 写入大文件（`tmpfs` 计入不可丢弃的 `shmem`）。
2. **真凶二：父级 Slice 满载或宿主机枯竭（连坐型 OOM）**。容器自身死前用量远低于 `limits.memory` 且子组 `oom_kill == 0`，但 `dmesg` 显示 `oom_memcg=/kubepods.slice`（`limit of /kubepods.slice`，多个 `Burstable` 同时突增撞上 `Allocatable` 顶层硬墙）或 `constraint=CONSTRAINT_NONE`（整机物理页耗尽），高 `oom_score_adj`（如 `992`）的无辜容器被抽中陪葬。
3. **真凶三：`livenessProbe` 连续超时后优雅停机卡死（零 OOM 假象）**。`exitCode: 137` 但 `reason: Error`，`dmesg` 零 OOM 日志，`kubectl describe pod` 报 `Liveness probe failed`。链路为：长 GC 或 CPU 节流令 HTTP 探针连续超时 → Kubelet 发 `SIGTERM` 启动默认 `30 s` 宽限期 → 进程因 `PID 1` 未转发信号或排空长连接超时未退 → 运行时补发 `SIGKILL (9)` 定格为 `137` [[19]](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/) [[23]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。

### 4.3 现代演进：K8s `1.28+` `LimitedSwap` 与 `memory.oom.group=1`

- **受限交换区 `LimitedSwap`（`KEP-2400`）** [[17]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2400-node-swap)：依托 cgroups v2 `memory.swap.max`，对 `Guaranteed` 与 `BestEffort` 保持 `0` Swap 确保确定性低延迟，仅允许 `Burstable` 容器按内存申请占比 $`\lfloor (\text{Req} / \text{NodeTotal}) \times \text{SwapAvail} \rfloor`$ 卸载冷匿名页，既释放 DRAM 又杜绝全局磁盘换页风暴。
- **整组原子清理 `memory.oom.group=1`（K8s `1.28` 起在 cgroup v2 节点默认开启）** [[15]](https://lwn.net/Articles/761118/) [[16]](https://github.com/kubernetes/kubernetes/pull/117793)：旧版默认 `memory.oom.group = 0`，在多进程容器 OOM 时仅点杀单个子 Worker，残留 `PID 1` Master 假活黑洞流量；K8s `1.28` 起 kubelet 在 cgroup v2 节点上默认将容器 cgroup 设为 `memory.oom.group = 1`（`1.32` 增加 kubelet 配置 `singleProcessOOMKill`，设为 `true` 可退回逐进程查杀），一旦触发 cgroup OOM 即由内核向组内全体任务原子广播 `SIGKILL`，触发干净重建。

![oom.group=1 将单进程暗杀升级为整容器原子同生共死](assets/15-kubelet-qos-eviction/fig-08.svg)

---

## 第 5 章 · 典型故障复盘：页缓存误驱逐、半死黑洞与探针级联雪崩

以下复盘云原生集群中三起有代表性的典型故障模式 [[13]](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/) [[16]](https://github.com/kubernetes/kubernetes/pull/117793) [[20]](https://k8s.af/) [[21]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，串联指标表象与内核根因。

### 5.1 【示意】事故一：备份 `tar` 与日志采集刷爆 `40.0 GiB` `active_file`，触发核心服务被误驱逐

某在线检索服务（`Burstable`，`requests=32Gi, limits=48Gi`，匿名堆稳定在 `30 GiB`）部署在 `128.0 GiB` 混部节点上，每日凌晨 `02:00` 准时因 `Reason: Evicted` 重启，检索 P99 从 `12 ms` 劣化至 `480 ms`。溯源发现：凌晨归档 `tar -czf` 与日志采集器先后扫描宿主机历史大日志，短窗口双重访问将逾 `40.0 GiB` 干净日志页从 `inactive_file` 晋升入 `active_file` [[14]](https://lwn.net/Articles/815342/) [[21]](https://docs.kernel.org/admin-guide/cgroup-v2.html)；整机 `memory.available` 跌破 `4.0 GiB` 硬水线，而检索服务因 `mmap` 索引自带 `11 GiB` `active_file`（总 `WorkingSet = 41 GiB`，超申请额 `9 GiB`），被 Kubelet 当作头号超额负载误杀驱逐。根治：将核心检索升为 `Guaranteed`（`requests=limits=48Gi`），给日志与备份任务锁死 `limits.memory: 2Gi`、`memory.high: 1536Mi` 并启用 `POSIX_FADV_DONTNEED`。

### 5.2 【示意】事故二：多 Worker 容器 `memory.oom.group=0` 单点暗杀，残留 Master 黑洞 `25%` 流量

某图像推理服务以 Shell 脚本拉起主管进程与 `4` 个 Python Worker 共享监听端口，运行在 `memory.oom.group = 0` 节点上。畸形大图请求打入后，上游网关持续出现 `25%` 的 `504` 超时，但 Pod 始终显示 `1/1 Running` 且 `RESTARTS = 0`。查宿主机 `dmesg` 发现其中一个 Python Worker 触碰 `16 GiB` `memory.max` 被内核单独点杀，而轻量 `PID 1` 存活且独立健康检查线程照常返回 `200 OK`，内部共享内存锁因暴毙未释放导致队列局部死锁 [[16]](https://github.com/kubernetes/kubernetes/pull/117793)。根治：开启 Kubelet `singleProcessOOMKill: false`（`memory.oom.group = 1`），并用 `exec` 让进程管理器直任 `PID 1` 联动退出。

### 5.3 【示意】事故三：`1.8 s` GC 停顿叠 `1 s` 敏感探针，在零 OOM 下酿成 `93 s` 全集群 `Exit 137` 雪崩

某 `20` 副本 Java API 网关在晚高峰突发全集群连环重启，告警刷屏 `Exit Code 137`；值班将 `limits.memory` 从 `8Gi` 翻倍至 `16Gi` 后两分钟内再次全灭 [[20]](https://k8s.af/)。查 `dmesg` 无任何 OOM 记录，Pod `lastState.terminated.reason` 实为 `Error`。复盘 `5.3` 节时间线（`0`–`93 s`）：
1. **`0`–`15 s`**：Helm 模板误配 `livenessProbe` 的 `timeoutSeconds: 1`（`1 s` 超时）、`periodSeconds: 5`、`failureThreshold: 3`；促销脉冲引发 `1.8 s` GC 停顿，连续 `3` 次探针超时；
2. **`15`–`45 s`**：`t = 15 s` Kubelet 发 `SIGTERM` 摘流，Shutdown Hook 排空慢请求阻塞满 `30 s` 宽限期，`t = 45 s` 被补发 `SIGKILL` 报出 `137`；
3. **`45`–`93 s`**：摘流流量压向幸存副本推高并发，在 `60` s 后引发连锁探针超时，`93 s` 内全集群雪崩归零。根治：过载摘流只走 `readinessProbe`，放宽 `livenessProbe` 超时至 `5s`、周期 `10s`、阈值 `6` 并增配 `startupProbe` [[19]](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)。

![1.8 s GC 停顿叠 1 s 探针超时，93 s 内酿成 Exit 137 雪崩](assets/15-kubelet-qos-eviction/fig-09.svg)

---

## 第 6 章 · Runbook：Pod `OOMKilled` / `Exit 137` 与节点压力驱逐排障清单

遇到容器报 `Exit 137`、监控 `WorkingSet` 贴顶、Pod 批量 `Evicted` 或节点失联 `NotReady` 时，按以下 12 项量化清单 十分钟定界止损：

- [ ] **1. 核查终止元数据拆清真 OOM 与假 `Exit 137`**：执行 `kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。判定阈值：`exitCode == 137` 且 `reason == "OOMKilled"` 走第 2–5 项内核 OOM 分支；`reason == "Error"` 通常不是容器自身撞限 OOM（多为探针超时强杀或外部 `SIGKILL`），但仍建议核对第 2–3 项的 `dmesg` 与 `memory.events` 排除子进程点杀或 OOM 状态竞态后，再转第 6 项排查探针超时。
- [ ] **2. 检索宿主机 `dmesg` 区分容器自杀与父级连坐**：执行 `dmesg -T | grep -E -C 2 'oom-kill|Killed process'`。判定阈值：`oom_memcg` 与 `task_memcg` 同为容器 `.scope` 属自身撞 `limits.memory`；`oom_memcg` 为 `/kubepods.slice` 或 `CONSTRAINT_NONE` 属节点超卖或整机枯竭连坐。
- [ ] **3. 读取容器 `memory.events` 核验越界与回收节流**：执行 `cat /sys/fs/cgroup/kubepods.slice/.../cri-containerd-<CID>.scope/memory.events`。判定阈值：`oom_kill > 0` 确认子组内击杀；`high` 每秒百次以上激增说明踩中 `memory.high` 同步回收减速带致延迟毛刺。处置动作：按需扩容 `limits.memory` 或排查内存泄漏。
- [ ] **4. 拆解 `memory.stat` 剥离匿名堆真泄漏与 `active_file` 缓存**：执行 `awk '/^(anon|shmem|active_file|inactive_file|slab_unreclaimable) / {printf "%-20s %8.2f MiB\n", $1, $2/1048576}' memory.stat`。判定阈值：`anon + shmem > 0.85 * limits` 且单调上涨为真泄漏（重点查 `/dev/shm` 与堆外内存）；`active_file > 50%` 且 `anon` 平稳为热缓存膨胀。处置动作：真泄漏抓 `pprof`/`jmap` 并设 `emptyDir.sizeLimit`；缓存虚高启用 `POSIX_FADV_DONTNEED` 或 `O_DIRECT`。
- [ ] **5. 审计大内存节点核心服务 QoS 与 `oom_score_adj`**：执行 `head -n 1 /proc/<pid>/oom_score /proc/<pid>/oom_score_adj`。判定阈值：`>= 256 GiB` 节点上在线核心服务处于 `Burstable` 且 `oom_score_adj > 900`（如 `512 GiB` 机 `4 GiB` 服务达 `992`）。处置动作：对齐 CPU 与内存 `requests == limits` 升入 `Guaranteed`（锁死 `-997`）。
- [ ] **6. 排查 `livenessProbe` 敏感误杀与 `30 s` 停机超时**：执行 `kubectl describe pod <pod> -n <ns>` 比对 `Liveness probe failed` 与 `Killing` 间隔。判定阈值：`timeoutSeconds <= 1`、探针耦合下游存储，或收 `SIGTERM` 后拖满 `terminationGracePeriodSeconds`（`30 s`）被强杀。处置动作：慢请求摘流改走 `readinessProbe`，`livenessProbe` 超时放宽至 `>= 5 s` 并修复 `PID 1` 信号处理。
- [ ] **7. 核验 `Node Allocatable` 三棵顶层 Slice 硬上限落盘**：执行 `cat /sys/fs/cgroup/kubepods.slice/memory.max` 对照节点 `Allocatable`。判定阈值：返回 `max`，或 `enforceNodeAllocatable` 漏配 `pods,kube-reserved,system-reserved`。处置动作：补齐三项强制参数与 `/kube-reserved.slice`、`/system.slice` 硬隔离，保底 `sshd` 与 `kubelet` 存活。
- [ ] **8. 复算节点 `WorkingSet` 驱逐余量与 `MemoryPressure` 污点**：执行 `kubectl describe node <node>` 查 `Conditions`/`Events`，并用 `python3 tools/arith.py evict <Total> <Used> <InactiveFile> <Hard>` 复算。判定阈值：余量 `< 4.0 GiB` 或节点挂有 `MemoryPressure`。处置动作：限制超用 `requests` 最多的批处理/日志容器缓存上限，合理上调 `eviction-hard`。
- [ ] **9. 排查 `nodefs`/`imagefs` 容量与 inode 耗尽驱逐**：遭遇 `DiskPressure` 驱逐时执行 `df -h / /var/lib/kubelet /var/lib/containerd` 与 `df -i /`。判定阈值：`nodefs < 10%`、`imagefs < 15%` 或 `inodesFree < 5%`。处置动作：给业务 Pod 强制声明 `ephemeral-storage` 的 `limits`，校验镜像 GC 阈值 `imageGCHighThresholdPercent`。
- [ ] **10. 校验多进程容器 `memory.oom.group` 原子清理策略**：检查多进程容器 cgroup 下 `cat memory.oom.group`。判定阈值：值为 `0` 且存在多个业务子 Worker，有单点暗杀留半残黑洞风险。处置动作：K8s `1.28+` 的 cgroup v2 节点默认即为 `1`；`1.32+` 确认 kubelet 未设 `singleProcessOOMKill: true`。
- [ ] **11. 观测 `memory.pressure` PSI 提前拦截直接回收活锁**：执行 `cat /proc/pressure/memory`。判定阈值：`full avg10 > 5.00` 或 `some avg60 > 20.00`，表明线程已陷入同步回收颠簸。处置动作：联动 `systemd-oomd` 提前摘除离线批处理 Slice，压降混部水位。
- [ ] **12. 审计节点 Swap 配置与 `LimitedSwap` 边界**：执行 `swapon --show` 对照 Kubelet `memorySwap.swapBehavior`。判定阈值：存在未纳管的野生 Swap，或 `Guaranteed` 容器 `memory.swap.max != 0`。处置动作：传统节点执行 `swapoff -a`；启用 `KEP-2400` 节点严格限制仅 `Burstable` 负载按比例使用 Swap。

---

## 延伸阅读

- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：深入 `kswapd` 水位、双 LRU 老化算法与 `mm/oom_kill.c` 的 `oom_badness` 源码细节。
- 📎 [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：解释容器 `PID 1` 未转发 `SIGTERM` 如何拖满 `30 s` 宽限期并升级为 `SIGKILL (Exit 137)`。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：补齐底层 `memory.{min,low,high,max}` 水线语义、CFS 节流毛刺与 Dying `mem_cgroup` 回收开销。
- 📎 [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：追踪 `imagefs`/`nodefs` 分层存储及 PLEG 超时如何把内存活锁节点标为 `NotReady`。
- 📎 [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：对照入场侧 `NodeResourcesFit` 装箱与 `single-numa-node` 绑定引发的单 NUMA 局部 OOM。
- 📎 [SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md)：在容量配额之上补齐 Intel RDT / AMD QoS 对 LLC 与内存带宽的硬件级隔离。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总 `tools/arith.py evict` 等全书容量与性能复算模型的适用边界。

## 参考文献

[1] Kubernetes Documentation. Reserve Compute Resources for System Daemons — Node Allocatable (2024) [https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/](https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/)

[2] Tim St. Clair & Vishh Kannan (Kubernetes SIG-Node). Node Allocatable Resources (Kubernetes Design Proposals Archive, 2017) [https://github.com/kubernetes/design-proposals-archive/blob/main/node/node-allocatable.md](https://github.com/kubernetes/design-proposals-archive/blob/main/node/node-allocatable.md)

[3] Kubernetes Documentation. Pod Quality of Service Classes (2024) [https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/)

[4] Kubernetes SIG-Node. pkg/kubelet/qos/policy.go — GetContainerOOMScoreAdjust Implementation (Kubernetes Source Tree, 2024) [https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/qos/policy.go](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/qos/policy.go)

[5] Open Container Initiative (opencontainers/cgroups). utils.go — ConvertCPUSharesToCgroupV2Value Quadratic Conversion (GitHub, 2025) [https://github.com/opencontainers/cgroups/blob/main/utils.go](https://github.com/opencontainers/cgroups/blob/main/utils.go)

[6] Tejun Heo & Linux Kernel Organization. Control Group v2 Documentation (Documentation/admin-guide/cgroup-v2.rst, 2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[7] Linux Kernel Organization. Documentation for /proc/<pid>/oom_score_adj and procfs (Documentation/filesystems/proc.rst, 2024) [https://docs.kernel.org/filesystems/proc.html](https://docs.kernel.org/filesystems/proc.html)

[8] Kubernetes SIG-Node. Issue #131169: kubelet: oom_score_adj for Burstable pods ignores PriorityClass, causing premature kill of high-priority pods (GitHub, 2025) [https://github.com/kubernetes/kubernetes/issues/131169](https://github.com/kubernetes/kubernetes/issues/131169)

[9] Google cAdvisor Authors. lib/container/libcontainer/handler.go — setMemoryStats & WorkingSet Calculation (GitHub, 2024) [https://github.com/google/cadvisor/blob/master/lib/container/libcontainer/handler.go](https://github.com/google/cadvisor/blob/master/lib/container/libcontainer/handler.go)

[10] Kubernetes Documentation. Node-pressure Eviction — Signals, Thresholds, and Pod Selection (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

[11] Kubernetes SIG-Node. pkg/kubelet/eviction/eviction_manager.go — synchronize (ranking helpers in helpers.go) (Kubernetes Source Tree, 2024) [https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/eviction/eviction_manager.go](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/eviction/eviction_manager.go)

[12] Google Cloud Documentation. Troubleshoot OOM events (Google Kubernetes Engine) [https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/oom-events](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/oom-events)

[13] Kubernetes Documentation. Resource metrics pipeline — memory is reported as the working set [https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/)

[14] Jonathan Corbet. Working-set protection for anonymous pages (LWN.net, 2020) [https://lwn.net/Articles/815342/](https://lwn.net/Articles/815342/)

[15] Jonathan Corbet. Teaching the OOM killer about control groups (LWN.net, 2018) [https://lwn.net/Articles/761118/](https://lwn.net/Articles/761118/)

[16] Kubernetes Authors. kubelet: use the cgroup aware OOM killer if available (kubernetes/kubernetes#117793, v1.28, 2023; the singleProcessOOMKill opt-out followed in #126096, v1.32) [https://github.com/kubernetes/kubernetes/pull/117793](https://github.com/kubernetes/kubernetes/pull/117793)

[17] Elana Hashman, Ike Ma & Kubernetes SIG-Node. KEP-2400: Node memory swap support (`LimitedSwap` Mode, 2024) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2400-node-swap](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2400-node-swap)

[18] Kubernetes SIG-Node. KEP-2570: Support Memory QoS with cgroups v2 (`memory.min` & `memory.high`, 2023) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos)

[19] Kubernetes Documentation. Configure Liveness, Readiness and Startup Probes (2024) [https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)

[20] Henning Jacobs. Kubernetes Failure Stories (k8s.af) [https://k8s.af/](https://k8s.af/)

[21] Linux Kernel Organization. Control Group v2 — Memory controller (page cache charging, memory.stat) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[22] GNU Bash. bash(1) — EXIT STATUS: a command killed by fatal signal N exits with 128+N (Linux manual page) [https://man7.org/linux/man-pages/man1/bash.1.html](https://man7.org/linux/man-pages/man1/bash.1.html)

[23] Kubernetes Documentation. Termination of Pods [https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)

---

上一篇：[SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md) · [目录](./README.md) · 下一篇：[SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md)
