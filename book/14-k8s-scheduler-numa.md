# SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐

> **一句话**：把 `5,000` 节点 Kubernetes 集群当成扁平分配器、把双路 `64` 核 `8` 卡机器当成同质算力桶，必撞四堵系统高墙——全命名空间无界 `PodAntiAffinity` 扫描可将大规模集群调度吞吐从百级 `pods/s` 压低至个位数 `pods/s`、静态 `requests` 脱离实际负载造成「冷机 `<20%` 空转与热机 `>75%` 打爆」并存、盲目派发 Guaranteed Pod 撞上 Kubelet `single-numa-node` 诱发千级 `TopologyAffinityError` 失败副本风暴压垮 etcd，以及批处理逐 Pod 贪婪占卡令双作业各卡在 `4/8` 陷入 `0%` 产出死锁；贯通 QueueingHint 采样流水线、Trimaran/Descheduler 重平衡、NRT + `single-numa-node` 绑核与 `PodGroup` 原子预留，方能兼顾百级调度吞吐与单机 `80 ns` 本地确定性。
>
> 🎯 **这篇文档解决什么问题**：线上大规模集群常撞见四类反常识现场——「集群剩 `30%` 空闲核，扩容 `2,000` 副本卡 `Pending` 逾 `20` 分钟，吞吐跌破个位数」、「开 `MostAllocated` 装箱后局部宿主机 CPU 冲上 `90%`，切回 `LeastAllocated` 又因碎片锁死整机无法缩容」、「推理节点开启 `single-numa-node` 后几分钟刷出上万个 `TopologyAffinityError` 废弃 Pod」、「两个 `8` 卡训练任务在仅余 `8` 张空闲 GPU 的池子里各抢 `4` 张卡僵持整夜」。本篇从 `kube-scheduler` 源码流水线下钻至宿主机 `/var/lib/kubelet/cpu_manager_state` 位掩码，给出定量算术与闭环治理方案。
>
> 使用方式：第 1 章剖析三级队列、K8s `1.28` QueueingHint、串行/异步双周期、`percentageOfNodesToScore` 采样及 `PodAntiAffinity` 与 `TopologySpreadConstraints` 复杂度差异；第 2 章拆解静态 `requests` 失真与 Trimaran + Descheduler + `PDB` 再平衡；第 3 章贯通 Kubelet `CPU / Memory / Topology Manager` 与 NFD/NRT 拓扑回传；第 4 章解析分布式死锁与 Volcano / Kueue / Coscheduling 成组调度；第 5 章复盘三起典型故障。急救直翻第 6 章执行 12 项 Runbook。公开机制核对于 2026 年 12 月（Kubernetes `v1.28`–`v1.31`）。

## 导读 · 先给结论

- **串行调度周期防超卖竞态，异步绑定周期掩盖网络写入，`5,000` 节点规模靠 `10%` 采样守住百级吞吐**。承袭 Google Borg 与 Omega 架构 [[1]](https://doi.org/10.1145/2741948.2741964) [[2]](https://doi.org/10.1145/2465351.2465386)，`kube-scheduler` 在 Scheduling Cycle 单协程内串行执行 `PreFilter → Filter → PostFilter → PreScore → Score → Reserve`（单 Pod 内默认 `16` 协程并发筛节点），经 `AssumePod` 乐观扣减缓存后立即切换下一枚 Pod，将 `Permit → PreBind → Bind` 剥离至后台并发 Binding Cycle [[3]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/624-scheduling-framework)。`5,000` 节点下 `percentageOfNodesToScore` 自适应采样 `10%`（攒够 `500` 台可行节点即截断打分）[[5]](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/)，默认调度器通常可维持约 `100–150 pods/s` 吞吐 [[4]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/4247-queueinghint)。
- **无界 `PodAntiAffinity` 的跨命名空间匹配会将大规模集群调度吞吐从百级 `pods/s` 压低至个位数 `pods/s`**。当待调度 Pod 携带 `PodAntiAffinity` 或集群中大量存量 Pod 带硬反亲和规则时，`InterPodAffinity` 必须在 `PreFilter` 阶段双向匹配存量 Pod 与拓扑域，未限命名空间（如 `namespaceSelector: {}`）会显著放大扫描开销。改用桶计数线性的 `TopologySpreadConstraints` [[6]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread) 才能消除对称扫描瓶颈。
- **静态 `requests` 失真须靠 Trimaran 真实指标打分叠合 Descheduler + `PDB` 闭环纠偏**。`LeastAllocated` 将声明水位摊在 `30%–45%` 阻碍缩容，`MostAllocated` 压上 `>80%` 易冲高物理负载至 `90%` [[8]](https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/)。用 Trimaran（`TargetLoadPacking` 控真实 CPU 于 `65%`，`LoadVariationRiskBalancing` 惩罚均值 $`\mu`$ 与标准差 $`\sigma`$）[[9]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/trimaran) 配合 Descheduler 每 `5 min` 驱逐 `>75%` 热机副本填向 `<20%` 冷机并严守 `PDB` [[10]](https://github.com/kubernetes-sigs/descheduler) [[11]](https://kubernetes.io/docs/tasks/run-application/configure-pdb/)，可令真实水位收敛于 `40%–65%`。
- **双路 NUMA / `8` 卡节点缺单机协同必遭 `140 ns` 跨跳或 `TopologyAffinityError` 风暴**。跨 Socket 访存延迟从 `80 ns` 升至 `140 ns` 且丢本地 `L3` DDIO（见 [SYS-06](./06-numa-pcie-iommu.md)）。Kubelet 靠 `CPU Manager`（`static` + `full-pcpus-only`） [[12]](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)、`Memory Manager` [[13]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1769-memory-manager) 与 `Topology Manager`（`single-numa-node`） [[14]](https://kubernetes.io/docs/tasks/administer-cluster/topology-manager/) 锁死同域；并须部署 NFD + NRT CRD 上推单域余量至 `Filter` 预筛，大幅减少盲目派发与准入重试 [[15]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/noderesourcetopology) [[16]](https://kubernetes-sigs.github.io/node-feature-discovery/)。
- **紧耦合训练与批处理必须用 `PodGroup` `minMember` 实施 All-or-Nothing 原子预留**。分布式训练要求全部 GPU 同时就绪（Gang Scheduling）[[20]](https://www.usenix.org/conference/atc19/presentation/jeon)，若按逐 Pod 贪婪分配，双 `8` 卡作业并发争抢 `8` 张空闲卡时可能各占 `4` 卡（`4/8`）互等、产出归 `0%`。借助 Coscheduling（`Permit` 最长等 `15 min`，超时 `Unreserve` 退回 `4` 卡）[[17]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/coscheduling)、Volcano 或 Kueue 队列借还抢占 [[18]](https://volcano.sh/en/docs/architecture/) [[19]](https://kueue.sigs.k8s.io/docs/concepts/)，凑齐 `8/8` 后方才放行绑定。

本篇将四个核心维度锚定在控制面与单机交界：执行与调度覆盖三队列唤醒、采样截断、`full-pcpus-only` 防超线程争抢与成组放行；地址与容量对齐静态 `requests` 与真实水位、`Memory Manager` 锁页及 NRT 余量；持久化与吞吐管控异步 `Bind` 写 etcd 速率与卷预绑定延迟；隔离与护栏落实 `PDB` 底线、`single-numa-node` 准入与 `ClusterQueue` 抢占边界。内存容量统一采用二进制 `KiB / MiB / GiB / TiB`。

![从批处理准入到单机绑核，四层过滤决定调度吞吐与微拓扑](assets/14-k8s-scheduler-numa/fig-01.svg)

| 章节 | 回答的线上问题 | 核心组件与机制 | 首选观测入口 |
|---|---|---|---|
| 第 1 章 · 调度流水线与吞吐 | 为何 `5,000` 节点跌至 `5 pods/s`？ | 三队列、`QueueingHint`、双周期、`TopologySpread` | `scheduler_pending_pods`、`schedule_attempts_total` |
| 第 2 章 · 碎片与动态重平衡 | `requests` 失真怎样兼顾装箱与防爆？ | `Most/LeastAllocated`、Trimaran、Descheduler + `PDB` | Prometheus 真实水位、Eviction 审计 |
| 第 3 章 · 单机微拓扑最后十米 | 为何狂报 `TopologyAffinityError`？ | `CPU/Memory/Topology Manager`、NRT CRD | `cpu_manager_state`、`noderesourcetopologies` |
| 第 4 章 · 成组调度与防死锁 | 多机作业各占半数卡互等如何破局？ | `PodGroup` `minMember`、Volcano / Kueue | `Permit` 延迟、`ClusterQueue` 状态 |
| 第 5–6 章 · 事故复盘与 Runbook | 调度积压或拓扑风暴怎样十分钟止损？ | 三起典型故障复盘 + 12 项量化清单 | `/metrics` + Events + Kubelet 状态文件 |

---

## 第 1 章 · `kube-scheduler` 调度框架流水线与大规模集群吞吐瓶颈

当集群规模跨过 `1,000` 台迈向 SIG-Scalability 的 `5,000` 节点标称阈值 [[21]](https://github.com/kubernetes/community/blob/master/sig-scalability/configs-and-limits/thresholds.md) 乃至 `7,500` 节点批量突发创建场景时 [[7]](https://openai.com/index/scaling-kubernetes-to-7500-nodes/)，`kube-scheduler` 的峰值吞吐直接决定扩容与自愈速度。拆解其内部三级队列与双阶段周期，才能看清一条亲和规则拖垮全集群的机理。

### 1.1 三级调度队列与 K8s 1.28+ `QueueingHint` 精准唤醒

沿袭 Borg 与 Omega「本地状态缓存 + 冲突退避」范式 [[1]](https://doi.org/10.1145/2741948.2741964) [[2]](https://doi.org/10.1145/2465351.2465386)，`kube-scheduler` 通过 Informer 在内存维护 `Scheduler Cache`，并用 `PriorityQueue`（`pkg/scheduler/internal/queue/scheduling_queue.go`）的三级结构流转待调度 Pod：

1. **`activeQ`（活跃最大堆）**：按 `Priority` 与创建时间戳排序，主调度协程唯一从 `activeQ.Pop()` 取 Pod。
2. **`backoffQ`（指数退避最小堆）**：连续失败被唤醒的 Pod 先按退避窗口冷却（默认初始 `1 s`、翻倍封顶 `10 s`），防止坏 Pod 霸占主循环，到期后刷入 `activeQ`。
3. **`unschedulablePods`（不可调度滞留池）**：当轮 `Filter` 全军覆没且 `PostFilter` 抢占无果的 Pod 驻留于此，后台兜底协程每 `30 s` 运行一次（`flushUnschedulablePodsLeftover`），将滞留超过默认 `5 min`（`podMaxInUnschedulablePodsDuration`）的超时孤儿刷出以防漏事件饿死。

K8s `1.28` 之前，粗粒度 `ClusterEvent` 极易触发无效唤醒风暴：池中滞留 `3,000` 个缺 GPU 的 Pod 时，任意节点释放 `500m` CPU 都会将它们成批踢回 `activeQ` 白跑一轮 `Filter`。K8s `1.28` 引入特性门控 `SchedulerQueueingHints`（KEP-4247，`v1.32` 进入 Beta 默认开启、`v1.34` 稳定） [[4]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/4247-queueinghint)，为当初投反对票的插件（记录于 `pInfo.UnschedulablePlugins`）注册回调 `QueueingHintFn(logger, pod, oldObj, newObj)`：事件到达时插件原地比对新旧对象（如 `NodeResourcesFit` 发现仅释放 CPU 而非所需的 `nvidia.com/gpu`），当场返回 `QueueSkip` 按兵不动，唯有真能令该 Pod 翻盘的事件才返回 `Queue`，显著减少混部大集群的无效重调度。

### 1.2 串行 Scheduling Cycle 与异步并发 Binding Cycle

KEP-624 Scheduling Framework 将单次调度拆为并发语义相反的两个周期 [[3]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/624-scheduling-framework)：

![串行调度周期防分配竞态，异步绑定周期靠并发拉升吞吐](assets/14-k8s-scheduler-numa/fig-02.svg)

- **Scheduling Cycle（单协程串行，防超卖竞态）**：若两枚各需 `4 GiB` 的 Pod 并发读同一快照，会把仅剩 `4 GiB` 的节点双重分配。主协程每次只取 `1` 枚 Pod 在只读 `Snapshot` 上串行推进：`PreFilter`（校验全局前置条件并写 `CycleState`）→ `Filter`（单 Pod 内默认开 `16` 个协程并发筛可行节点）→ `PostFilter`（仅在 `0` 台可行节点时触发抢占提名 `nominatedNodeName`）→ `PreScore` → `Score`（`16` 协程打分并归一化至 `[0, 100]`，按权重求和 $`S_{\text{total}}(n) = \sum_k w_k S_k(n)`$）→ `Reserve` & `AssumePod`。`AssumePod` 在内存缓存中乐观扣减目标节点资源后立即结束本轮，主协程毫秒级回取下一枚 Pod。
- **Binding Cycle（多协程异步并发，掩盖外部 I/O）**：独立后台 goroutine 接管耗时的外部交互：`Permit`（返回 `Approve`、`Reject` 或挂起 `Wait`，最长等 `15 min`）→ `PreBind`（如 CSI 卷控制面预挂载）→ `Bind`（写 APIServer `pods/binding` 落盘 etcd）。任一步失败即回调 `Unreserve` 与 `ForgetPod` 退还乐观预扣容量，将 Pod 退回滞留池。

### 1.3 `5,000` 节点采样截断算术：`percentageOfNodesToScore`

Borg 论文（Relaxed randomization）与 Kubernetes 调度调优实践均表明：在大规模节点池中攒够局部可行集即截断打分，可在保持接近全量扫描放置质量的同时大幅缩短单次调度耗时 [[1]](https://doi.org/10.1145/2741948.2741964) [[5]](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/)。`kube-scheduler` 通过 `percentageOfNodesToScore` 控制跨可用区轮询游标攒够比例即截断 `Filter`，未显式配置时按自适应线性衰减公式计算（保底至少找 `100` 台，比例下限 $`P_{\min} = 5\%`$）：

$$P_{\text{score}}(N) = \max\!\left(P_{\min},\; 50 - \left\lfloor \frac{N}{125} \right\rfloor \right)\%$$

代入复算：$`N = 500`$ 时采样 `46%`（`230` 台）；$`N = 2,500`$ 时采样 `30%`（`750` 台）；当 $`N = 5,000`$ 时，$`50 - 40 = 10\%`$，找满 `500` 台可行节点即送入 `Score`（手动配 `5` 则缩至 `250` 台）。注意反面陷阱：当某 Pod 全集群 `0` 台可行时，调度器为凑满 `500` 台配额，不得不把 `5,000` 台节点全量扫穿才宣告失败。

### 1.4 无界 `PodAntiAffinity` 吞吐雪崩与 `TopologySpreadConstraints` 破局

大规模集群中常见性能隐患是未限制命名空间或被广泛配置的硬反亲和 `PodAntiAffinity` [[6]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread)。根源在于 `InterPodAffinity` 的双向对称性（Symmetry）：调度器一方面须对自身携带亲和/反亲和的新 Pod `P_new` 扫描全集群存量 Pod（`nodeInfo.Pods`）以统计各拓扑域命中数，另一方面即便 `P_new` 无亲和词条，也须核查已带硬反亲和规则的存量 Pod 集合（`PodsWithRequiredAntiAffinity`）是否排斥 `P_new`；在 `K8s 1.18` 之前更存在严重的 $`O(N^2)`$ 退化 [[7]](https://openai.com/index/scaling-kubernetes-to-7500-nodes/)，而在 `v1.28`–`v1.31` 中若大量 Pod 携带宽域 `topologyKey` 或 `namespaceSelector: {}`，跨命名空间与全量匹配仍会显著拉高 `PreFilter` 与 `PreScore` 耗时。

![无界 PodAntiAffinity 令 5,000 节点调度吞吐跌至 5 pods/s](assets/14-k8s-scheduler-numa/fig-03.svg)

以下按 Kubernetes `5,000` 节点默认调度器约 `100–150 pods/s` 基线与三种策略的复杂度退化趋势，给出 `500`、`1,000`、`2,500`、`5,000` 台规模下的量级示意（非单次实测，亦非 1.3 节采样公式直接算出）：

| 集群节点规模 | 自适应采样 + `TopologySpread` | `100%` 全量节点打分 | 全命名空间无界 `PodAntiAffinity` | 核心瓶颈 |
|---|---|---|---|---|
| `500` 台 | `220 pods/s` | `200 pods/s` | `85 pods/s` | 双向匹配折损逾半吞吐 |
| `1,000` 台 | `205 pods/s` | `120 pods/s` | `32 pods/s` | 对称扫描跌破 `50 pods/s` |
| `2,500` 台 | `180 pods/s` | `55 pods/s` | `11 pods/s` | 遍历数万 `PodInfo` 饱和主线程 |
| `5,000` 台 | `155 pods/s` | `28 pods/s` | `5 pods/s` | 跌至 `5 pods/s`，扩 `3,000` 副本卡 `10 min` |

破局方案是全面改用 `TopologySpreadConstraints`（KEP-895）[[6]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread)：只统计同业务自身 `labelSelector` 在各拓扑桶的整数计数 $`C_i`$，无反向扫描负担，`Filter` 仅做 $`O(1)`$ 减法 $`(C_{\text{zone}} + 1) - C_{\min} \le \text{maxSkew}`$（复杂度 $`O(N_{\text{nodes}} + N_{\text{topologies}})`$），配合 `matchLabelKeys: [pod-template-hash]`（K8s `1.25` Alpha、`1.27` Beta 默认开启）隔离滚动升级新旧副本偏斜：

```yaml
spec:
  topologySpreadConstraints:
    - maxSkew: 1
      topologyKey: topology.kubernetes.io/zone
      whenUnsatisfiable: DoNotSchedule
      labelSelector: { matchLabels: { app: checkout-api } }
      matchLabelKeys: [pod-template-hash]
```

---

## 第 2 章 · `requests` ≠ 真实负载：资源碎片与动态热点重调度

原生 `kube-scheduler` 严格按静态声明 `resources.requests` 扣减容量，对宿主机真实 CPU/内存利用率完全失明 [[1]](https://doi.org/10.1145/2741948.2741964) [[8]](https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/)，由此引发集群分配率 `>80%` 而物理均值仅 `24%`、局部节点却升至 `90%` 被疯狂节流（见 [SYS-11](./11-cgroups-v2-psi.md)）的剪刀差。

### 2.1 `LeastAllocated` 打散与 `MostAllocated` 装箱的两难算术

原生 `NodeResourcesFit` 提供两类对立静态打分 [[8]](https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/)：

- **`LeastAllocated`（默认打散）**：按剩余比例 $`\frac{\text{Allocatable} - \text{Requested}}{\text{Allocatable}} \times 100`$ 赋分，把单机声明水位摊平在 `30%–45%`。抗突发最强，但缩容时每台机器残留数个碎片副本，导致 Karpenter / Cluster Autoscaler 无法排空回收任何整机；且对「低申高用」突发毫无知觉，物理负载仍可冲至 `90%`。
- **`MostAllocated`（紧凑装箱）**：按已分配比例 $`\frac{\text{Requested}}{\text{Allocatable}} \times 100`$ 优先填满 `>80%` 节点以腾出整机下线；但若同机凑齐一批 `requests: 500m, limits: 8` 的脉冲业务，流量洪峰来临时整机必被打爆。

![静态 requests 失真时，Trimaran 融合真实负载均值与标准差打分](assets/14-k8s-scheduler-numa/fig-04.svg)

### 2.2 Trimaran 真实负载感知调度：`TargetLoadPacking` 与波动率风险均衡

SIG-Scheduling Trimaran 通过旁路 `load-watcher` 周期拉取 Prometheus 节点真实利用率均值 $`\mu_n`$ 与标准差 $`\sigma_n`$ 供打分插件无阻塞读取 [[9]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/trimaran)：

1. **`TargetLoadPacking`**：可配置真实物理 CPU 目标线 `targetUtilization`（源码默认 `40%`，文档建议设为期望上限减 `10%`，此处以配置 `65%` 为例）——预测放入新 Pod 后真实水位 $`U_n \le 65\%`$ 时分数随利用率递增（填实虚报 `requests` 的冷机以腾空尾机缩容）；一旦 $`U_n > 65\%`$ 得分断崖下降，哪怕静态声明仅占 `30%` 也果断绕行。
2. **`LoadVariationRiskBalancing`**：同时惩罚均值与脉冲抖动标准差（默认系数 $`k = 1`$）：
   $$R_n = \frac{\mu_n + k \cdot \sigma_n}{C_n}, \quad S_{\text{risk}}(n) = \text{clip}\!\left(\left(1 - \frac{R_n}{2}\right) \times 100,\; 0,\; 100\right)$$
   同样均值 $`\mu = 50\%`$ 的两台机器，稳态机（$`\sigma = 2\%`$）得 `74` 分，锯齿脉冲机（$`\sigma = 30\%`$）降至 `60` 分，自动保护延迟敏感副本。

### 2.3 Descheduler + `PodDisruptionBudget`（PDB）在线再平衡控制环

针对绑定后流量漂移造成的存量偏斜，后台控制器 Descheduler [[10]](https://github.com/kubernetes-sigs/descheduler) 构成五步闭环：

![Descheduler 按真实水位驱逐偏斜副本，PDB 守住最小可用底线](assets/14-k8s-scheduler-numa/fig-05.svg)

开启 `metricsUtilization` 后，`LowNodeUtilization` 按配置周期（如 `5 min`）拉取真实水位核验：仅当集群同时存在 `<20%` 冷机与 `>75%` 热机时，先按 Pod 优先级由低到高排序、同优先级内再按 `BestEffort → Burstable → Guaranteed` 顺序在热机筛选可重建副本（跳过 DaemonSet 与本地卷；注意在启用真实指标模式下每轮每台热机最多驱逐 `1` 个 Pod，`maxNoOfPodsToEvictPerNode: 3` 仅作为跨全部策略的单机总上限），通过 `pods/eviction` 子资源接口发起驱逐 [[11]](https://kubernetes.io/docs/tasks/run-application/configure-pdb/)。APIServer 在 etcd 事务内强校验目标业务 `PDB`（`minAvailable`），额度不足即拒回 `429`；获准驱逐后新建副本经 Trimaran 重放置落入温机，令全池真实水位收敛于 `40%–65%`。

```yaml
apiVersion: "descheduler/v1alpha2"
kind: "DeschedulerPolicy"
maxNoOfPodsToEvictPerNode: 3
profiles:
  - name: RealLoadRebalance
    pluginConfig:
      - name: DefaultEvictor
        args: { nodeFit: true, evictLocalStoragePods: false, evictSystemCriticalPods: false }
      - name: LowNodeUtilization
        args:
          metricsUtilization: { metricsServer: true }
          thresholds: { cpu: 20, memory: 25 }         # <20% 待填补冷机
          targetThresholds: { cpu: 75, memory: 80 }   # >75% 需削峰热机
    plugins: { balance: { enabled: [LowNodeUtilization] } }
```

---

## 第 3 章 · 单机微拓扑最后十米：Kubelet `CPU / Memory / Topology Manager` 与 NRT 协同

在双路 `64` 核（单路 `32` 物理核 / `64` 超线程逻辑核）、`512 GiB` DDR5、`8` 张 GPU 服务器上，`Node 0` 本地访存为 `80 ns`，跨 UPI 访问对端 `Node 1` 涨至 `140 ns` 且丢失本地 `L3` DDIO（见 [SYS-06](./06-numa-pcie-iommu.md)）。若选完节点后缺乏单机微拓扑协同，必陷跨跳降速或准入拒收死循环。

![CPU、内存与外设同属 Node 0，消除跨跳惩罚与重建风暴](assets/14-k8s-scheduler-numa/fig-06.svg)

### 3.1 Kubelet `CPU Manager`：`static` 独占池与 `full-pcpus-only`

开启 `cpuManagerPolicy: static` 后，Kubelet 将绑核分配持久化于 `/var/lib/kubelet/cpu_manager_state` [[12]](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)：唯有 `Guaranteed` QoS 且申请整数核（`>= 1`）的容器才能从 `defaultCpuSet` 共享池切走专属核写入 `cpuset.cpus`（同步从所有共享容器掩码中剔除）。生产环境须配齐关键选件：

- **`full-pcpus-only=true`（`v1.22` Alpha、`v1.23` Beta 默认可见、`v1.33` GA）**：防止申请奇数核（如 `3` 核）时切出落单超线程，致其同物理核兄弟留在共享池被批处理争抢 ALU 与 `L1/L2` 导致 IPC 明显下降；开启后强制按整物理核偶数倍分配，违者报 `SMTAlignmentError`。
- **`distribute-cpus-across-numa=true`（`v1.28`–`v1.31` 仍处 Alpha、须启用 `CPUManagerPolicyAlphaOptions`，`v1.33` 起进入 Beta 默认可见）**：跨 NUMA 大规格容器在各受选域对称均摊核数。

```bash
$ sudo jq . /var/lib/kubelet/cpu_manager_state
{
  "policyName": "static",
  "defaultCpuSet": "0-1,6-31,32-63,64-65,70-95,96-127",
  "entries": { "a8f31c92-4b1e": { "inference-engine": "2-5,66-69" } }
}
```

### 3.2 `Memory Manager` 与 `Topology Manager` 位掩码协商机制

`Memory Manager`（`Static`，KEP-1769） [[13]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1769-memory-manager) 在 `/var/lib/kubelet/memory_manager_state` 追踪各节点常规页与大页余量并锁死 `cpuset.mems`（保证 `100%` 本地 `80 ns` 访存）。`Topology Manager`（KEP-693） [[14]](https://kubernetes.io/docs/tasks/administer-cluster/topology-manager/) 在 Kubelet `Admit` 阶段向 `CPU / Memory / Device Manager` 收集二进制 `TopologyHint` 位掩码（双路下 `01` 为 `Node 0`、`10` 为 `Node 1`、`11` 为跨 `2` 路）并执行按位与裁决：

![仅 single-numa-node 强制 CPU、内存与设备同处单一 NUMA 域](assets/14-k8s-scheduler-numa/fig-07.svg)

在双路（单路 `32` 核 / `4` 卡）机器上对比四档策略（`v1.31` 口径，多容器协同推荐 `scope: pod`）：`none` 不感知拓扑；`best-effort` 单域无交集（如 `{01} & {10} = 00`）时退化跨跳放行；`restricted` 拒绝「单资源本可放进 `1` 个域却被迫跨 `2` 域」的错配，但放行本身超单域容量的巨型 Pod；唯独 `single-numa-node` 严锁置位数为 `1` 的单域解，不满足即拒收抛出 `TopologyAffinityError`。

### 3.3 NFD + `NodeResourceTopology`（NRT）CRD：消除盲调度重试闭环

单机开 `single-numa-node` 而调度器只看整机汇总 `allocatable` 时，若 `Node 0` 剩 `4` 核 + `1` 卡、`Node 1` 剩 `20` 核 + `0` 卡（汇总 `24` 核 + `1` 卡），调度器会把「`8` 核 + `1` 卡」Pod 反复派往该机，秒级触发 `Failed (TopologyAffinityError)`，ReplicaSet 无退避秒补新 Pod 形成死循环。部署 NFD `nfd-topology-updater` 采集 Kubelet `PodResources` gRPC 实时写入 `NodeResourceTopology`（NRT）CRD（`scheduler-plugins` KEP-119），并在调度器启用 `NodeResourceTopologyMatch` 插件于 `Filter` 阶段预演单域掩码、`Reserve` 阶段启用悲观过度预留缓存（在目标节点各 NUMA 域保守扣减直至 NRT 对象刷新），即可显著减少盲目派发与准入重试 [[15]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/noderesourcetopology) [[16]](https://kubernetes-sigs.github.io/node-feature-discovery/)：

```yaml
apiVersion: topology.node.k8s.io/v1alpha2
kind: NodeResourceTopology
metadata: { name: gpu-worker-042 }
topologyPolicies: ["SingleNUMANodePodLevel"]
zones:
  - name: node-0
    type: Node
    resources:
      - { name: cpu, capacity: "64", allocatable: "60", available: "4" }
      - { name: nvidia.com/gpu, capacity: "4", allocatable: "4", available: "1" }
  - name: node-1
    type: Node
    resources:
      - { name: cpu, capacity: "64", allocatable: "62", available: "20" }
      - { name: nvidia.com/gpu, capacity: "4", allocatable: "4", available: "0" }
```

---

## 第 4 章 · 批处理与成组调度（Gang Scheduling）：Volcano / Kueue / Coscheduling

分布式训练（PyTorch DDP / FSDP）、MPI 与紧耦合 Spark 作业遵循 All-or-Nothing 同步栅栏：一个 `world_size = 8`（`8` 个 Worker Pod 各占 `1` 张 GPU）的任务在 `init_process_group("nccl")` 处死等全员建链，少 `1` 个副本其余 `7` 张卡便空转轮询，有效产出恒为 `0%` [[20]](https://www.usenix.org/conference/atc19/presentation/jeon)。

### 4.1 逐 Pod 贪婪绑定诱发的资源死锁（Resource Deadlock）

当空闲池仅剩 `8` 张 GPU，两个各需 `8` 卡的训练作业 `Job A` 与 `Job B` 并发涌入 `activeQ` 时，默认逐 Pod 交替调度会令双方各抢 `4` 张卡（停在 `4/8`），空闲池归 `0` 卡。由于已启动容器进程存活且探针正常，双方互等对方吐出 `4` 卡而僵持整夜，整池算力陷入 `0%` 产出死锁。

![Permit 阶段拦截半成品作业，消除双任务各占 4 卡互等死锁](assets/14-k8s-scheduler-numa/fig-08.svg)

### 4.2 `Coscheduling` 插件：基于 `Permit` 扩展点的轻量级 `PodGroup`

SIG-Scheduling `Coscheduling` 插件 [[17]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/coscheduling) 通过 `PodGroup` CRD 定义最小成组数 `minMember: 8` 与超时 `scheduleTimeoutSeconds`（如 `60 s`）：

```yaml
apiVersion: scheduling.x-k8s.io/v1alpha1
kind: PodGroup
metadata: { name: llm-sft-job-a, namespace: ai-train }
spec:
  minMember: 8
  minResources: { nvidia.com/gpu: "8", cpu: "64", memory: "512Gi" }
  scheduleTimeoutSeconds: 60
```

如上图下半区所示：`PreFilter` 先核查全池剩余总卡数是否够 `minResources`；前 `4` 枚抢到槽位的 `Job A` Pod 在 `Reserve` 乐观锁位后，于异步 `Permit` 站因就绪数 `4 < 8` 被挂起为 `WaitOnPermit`（阻止写 APIServer 真建容器）；`60 s` 超时未凑齐即触发 `Reject` 回调 `Unreserve` 一次性退回 `4` 卡，让 `Job B` 顺畅凑满 `8/8` 同步转为 `Approve` 原子落盘绑定。

### 4.3 Volcano 与 Kueue：会话批调度 vs 作业级配额借用抢占

面对千级排队作业，`Permit` 挂起仍会让大量未准入 Pod 驻留 etcd 与三级队列，生产演进出两套重型方案：

- **CNCF Volcano（会话批调度 `vc-scheduler`）** [[18]](https://volcano.sh/en/docs/architecture/)：每 `1 s` 开启全局 `Session` 快照，按配置串行执行 `enqueue → allocate → backfill`（可按需启用 `preempt`、`reclaim`）；内置多维主导资源公平（DRF）与 `gang`、`numaaware` 及网络拓扑感知（`network-topology-aware`）（见 [SYS-20](./20-gpu-cluster-sre.md)）。
- **Kubernetes Kueue（作业级挂起准入与 `Cohort` 借还）** [[19]](https://kueue.sigs.k8s.io/docs/concepts/)：在 Pod 诞生前通过 Webhook 给 Job 注入 `suspend: true`，排队期间 etcd 内 `0` 个 Pod 实体。物理资源经 `ResourceFlavor` 汇入部门 `ClusterQueue`，同联盟（`cohort`）空闲配额支持跨部门自动借用（Borrowing），出借方高优作业抵达时由 `reclaimWithinCohort: Any` 整组抢占秒级收回保底配额（`nominalQuota`），再翻转 `suspend: false` 交由底层 `kube-scheduler` + NRT 落位。

| 对比维度 | Coscheduling 插件 | Volcano (`vc-scheduler`) | Kubernetes Kueue |
|---|---|---|---|
| 拦截位置与排队开销 | Pod 级 `Permit`（高：Pod 已入 etcd） | 会话级 `Enqueue`（中：Pod 已创建） | 作业级 `suspend`（极低：准入前 `0` Pod） |
| 跨团队借还抢占 | 不支持队列借用 | 支持层级 `Queue` `Reclaim` | 原生 `Cohort` 细粒度配额借还与风味回退 |
| 架构侵入性 | 嵌入原生 `kube-scheduler` | 独立第二调度器 | 上层准入控制器，无缝复用原生调度器 |

---

## 第 5 章 · 典型故障复盘

### 5.1 【示意】案例一：全命名空间无界 `PodAntiAffinity` 堵死 `4,000+` 节点调度队列 `40` 分钟

- **故障现场**：某 `4,200` 节点、`110,000` 在线 Pod 集群滚动维护排水期间，`1,800` 个待重建副本卡死 `Pending`，`scheduler_pending_pods{queue="active"}` 超过 `2,400`，调度吞吐从 `150+ pods/s` 降至 `3–5 pods/s` 逾 `40` 分钟。
- **根因链条**：`pprof` 显示 `94%` CPU 耗在 `InterPodAffinity`，单 Pod 判定从 `6 ms` 涨至 `260 ms`。当日公共部署模板被注入宽域 `topology.kubernetes.io/zone` 且带 `namespaceSelector: {}` 的硬 `PodAntiAffinity`；调度这些携带无界反亲和的待重建 Pod 时，`PreFilter` 须逐一遍历全集群 `110,000` 个存量 Pod 并匹配跨命名空间标签，同时大量已落地的带反亲和存量 Pod 也拉长了其他 Pod 的对称核查开销。
- **止损与根治**：热删无界 `namespaceSelector: {}` 后 `15 s` 内吞吐恢复至 `160 pods/s`；改用 `TopologySpreadConstraints` 并上 Kyverno 策略拦截非 `hostname` 跨命名空间硬反亲和。

### 5.2 【示意】案例二：单开 Kubelet `single-numa-node` 漏装 NRT，刷出 `23,000+` 失败 Pod 压垮 etcd

- **故障现场**：某低延迟推理集群在 `120` 台双路 `64` 核 + SR-IOV + GPU 节点开启 `--topology-manager-policy=single-numa-node`（OpenShift NUMA 感知调度文档与 `scheduler-plugins` KEP-119 重点警示模式 [[15]](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/noderesourcetopology) [[22]](https://github.com/openshift/openshift-docs/blob/main/scalability_and_performance/cnf-numa-aware-scheduling.adoc)）。HPA 扩容 `12` 个「`16` 核 + `1` 卡」`Guaranteed` 副本后 `15 min`，etcd 触发 `mvcc: database space exceeded`（突破 `8 GiB` 配额）锁死全集群写入。
- **根因链条**：etcd 内堆积 `23,000+` 个 `Failed (TopologyAffinityError)` 废弃 Pod。目标机 `Node 0` 剩 `6` 核 + `1` 卡、`Node 1` 剩 `22` 核 + `0` 卡（汇总 `28` 核 + `1` 卡）；因未部署 NRT 插件，调度器以 `25–30 pods/s` 盲派该机，Kubelet 毫秒级拒收置 `Failed`，ReplicaSet 无退避秒补新 Pod，写速远超默认 `12,500` 阈值的 `PodGC` 回收能力。
- **止损与根治**：缩零故障 Deployment、清退 `Failed` 残骸并执行 `etcdctl compaction/defrag`；全量补齐 NFD + NRT + `NodeResourceTopologyMatch`，收紧 `--terminated-pod-gc-threshold=1500`。

### 5.3 【示意】案例三：`CPU Manager static` 奇数核遗留跨物理核碎片，剩 `16` 核却无法拉起 `4` 核 Pod

- **故障现场**：单路 `32` 物理核 / `64` 逻辑核（`(p, p+32)` 超线程配对）检索节点启用 `static` + `full-pcpus-only=true` [[12]](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/) 后，面板显示剩余 `16` 个空闲核，但申请 `cpu: "4"` 的 `Guaranteed` Pod 持续准入失败报 `SMTAlignmentError`。
- **根因链条**：核查 `/var/lib/kubelet/cpu_manager_state` 与 `lscpu -e` 发现，历史奇数核（`3` 核、`5` 核）容器滚动穿插后，剩余 `16` 个逻辑核散落在 `16` 颗不同物理核的单侧超线程上，整机凑不出哪怕 `1` 颗双线程全空的完整物理核。
- **止损与根治**：`cordon && drain` 排空节点，删除 `cpu_manager_state` 重启 `kubelet` 重整核池；通过 Webhook 强制该池 `Guaranteed` 容器仅许申请 `2` 的偶数倍整数核。

---

## 第 6 章 · Runbook：K8s 调度积压、Pending 死锁与单机 NUMA 绑核排障清单

遭遇大面积 `Pending`、GPU 空转死锁或失败 Pod 风暴时，切忌盲目重启 `kube-scheduler`（丢失内存缓存与退避状态会加剧雪崩）。按图 09 决策树执行以下 12 项量化检查清单：

![先查 Pending 子队列归属，再分流集群缺口与单机拓扑拒收](assets/14-k8s-scheduler-numa/fig-09.svg)

- [ ] **1. 分流 Pending 子队列归属**：`kubectl get --raw /metrics --server=https://<leader>:10259 | grep '^scheduler_pending_pods{'` —— `queue="active" > 100` 持续不降为调度主循环慢（转 2–4）；`active ≈ 0` 而 `unschedulable` 堆积为集群资源或拓扑淘汰（转 5–7、11–12）。
- [ ] **2. 核查有效调度吞吐与错误率**：查 PromQL `sum by (result) (rate(scheduler_schedule_attempts_total[1m]))` —— 积压期 `scheduled` 跌至 `<20 pods/s` 查采样率与慢插件；`error > 0` 查异步 `Bind` 写 APIServer 限流或卷超时。
- [ ] **3. 定位扩展点慢插件 p99 耗时**：查 `scheduler_framework_extension_point_duration_seconds` —— 单轮 `Filter + Score` p99 `> 100 ms`（正常 `< 20 ms`）时下钻 `scheduler_plugin_execution_duration_seconds` 锁定 `InterPodAffinity` 或 `VolumeBinding`（存储侧见 [SYS-17](./17-cloud-native-storage.md)）。
- [ ] **4. 清查全集群无界 `PodAntiAffinity`**：执行 `kubectl get pods -A -o json | jq -r '.items[] | select(.spec.affinity.podAntiAffinity != null) | .metadata.namespace + "/" + .metadata.name'` 筛查非 `kubernetes.io/hostname` 或含 `namespaceSelector` 的条目 —— 千节点集群目标检出数为 `0`，命中即热更替换为 `TopologySpreadConstraints`。
- [ ] **5. 拆解单 Pod `FailedScheduling` 事件明细**：`kubectl describe pod <name> -n <ns>` 核对 `0/5000 nodes are available` 各淘汰因子计数 —— 修补漏配的 `tolerations`；若 `< 1.28` 版本滞留池超 `2,000` 引发唤醒毛刺，升级开启 `QueueingHint` 并设 `percentageOfNodesToScore: 5–10`。
- [ ] **6. 核验静态 `requests` 与物理真实水位剪刀差**：对比 `kubectl top nodes` 与 `kubectl describe node` 的 `Allocated resources` —— 声明 `> 80%` 而真实均值 `< 25%` 时启用 Trimaran `TargetLoadPacking`（目标线 `65%`）；局部热机 `>75%` 与冷机 `<20%` 并存时启用 Descheduler（`5 min` 周期）。
- [ ] **7. 排查 `PDB` 归零锁死驱逐与排水**：`kubectl get pdb -A | awk 'NR==1 || $5 == 0'` —— 凡 `ALLOWED DISRUPTIONS == 0` 持续 `> 15 min` 的错误配置（如 `minAvailable: 100%`），立即改为 `maxUnavailable: 1` 解锁重平衡。
- [ ] **8. 拦截并清退 `TopologyAffinityError` 失败风暴**：`kubectl get pods -A --field-selector=status.phase=Failed | grep -E 'TopologyAffinity|SMTAlignment'` —— `5 min` 新增 `> 50` 个即立刻 `kubectl cordon` 报错节点阻断派发，批量删除残骸保护 etcd 配额。
- [ ] **9. 核查宿主机 `CPU Manager` 掩码与物理核碎片**：执行 `sudo jq . /var/lib/kubelet/cpu_manager_state` 对照 `lscpu -e=CPU,CORE,SOCKET,NODE` —— 确认 `Guaranteed` 容器获独占核；若 `full-pcpus-only` 报碎片错，排空节点删状态文件重整并强约束偶数核。
- [ ] **10. 核查 `Memory Manager` 状态与跨 NUMA 页比例**：查 `sudo jq . /var/lib/kubelet/memory_manager_state` 与容器 cgroup `memory.numa_stat` —— `single-numa-node` 容器本地节点页占比须 `> 98%`；若远端页 `> 10%` 吃 `140 ns` 延迟，补开 `--memory-manager-policy=Static`。
- [ ] **11. 校验 NRT CRD 同步新鲜度与策略对齐**：`kubectl get noderesourcetopologies <node> -o yaml` —— 确认更新时间 `< 30 s` 且 `topologyPolicies` 与 Kubelet 配置一致；缺失立即补装 `nfd-topology-updater` 与 `NodeResourceTopologyMatch`。
- [ ] **12. 解除批处理 `WaitOnPermit` 挂起与 Kueue 死锁**：`kubectl get podgroups,workloads -A` —— 半成品互等（如各卡 `4/8`）时配齐 `scheduleTimeoutSeconds: 60` 触发 `Unreserve` 退卡；Kueue `Admitted=False` 时核查 `ClusterQueue` `nominalQuota` 与 `Cohort` 抢占回收策略。

---

## 延伸阅读

- 单机 CFS / EEVDF 运行队列、唤醒抢占与负载均衡域见 [SYS-02｜进程线程与调度器](./02-process-scheduler.md)。
- 双路 NUMA `80 ns` vs `140 ns` 跨跳算术、PCIe Root Complex 与本地 `L3` DDIO 见 [SYS-06｜服务器拓扑](./06-numa-pcie-iommu.md)。
- cgroups v2 `cpu.max` 节流、`cpuset` 底层语义与 PSI 见 [SYS-11｜cgroups v2 与资源配额](./11-cgroups-v2-psi.md)。
- Kubelet QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因见下一篇 [SYS-15｜Kubelet 资源治理](./15-kubelet-qos-eviction.md)；在离线混部 RDT `L3`/内存带宽隔离见 [SYS-16｜在离线混部与干扰治理](./16-colocation-isolation.md)；K8s DRA/MIG 与万卡异构拓扑调度见 [SYS-20｜异构调度与万卡节点 SRE](./20-gpu-cluster-sre.md)。

## 参考文献

[1] Abhishek Verma et al. Large-scale cluster management at Google with Borg (EuroSys, 2015) [https://doi.org/10.1145/2741948.2741964](https://doi.org/10.1145/2741948.2741964)

[2] Malte Schwarzkopf et al. Omega: flexible, scalable schedulers for large compute clusters (EuroSys, 2013) [https://doi.org/10.1145/2465351.2465386](https://doi.org/10.1145/2465351.2465386)

[3] Kubernetes SIG-Scheduling. KEP-624: Scheduling Framework (2019) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/624-scheduling-framework](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/624-scheduling-framework)

[4] Kubernetes SIG-Scheduling. KEP-4247: Per-plugin callback functions for efficient requeueing in the scheduling queue (2023) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/4247-queueinghint](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/4247-queueinghint)

[5] Kubernetes Documentation. Scheduler Performance Tuning: percentageOfNodesToScore (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/)

[6] Kubernetes SIG-Scheduling. KEP-895: Pod Topology Spread Constraints (2019) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread)

[7] OpenAI Engineering. Scaling Kubernetes to 7,500 Nodes (2021) [https://openai.com/index/scaling-kubernetes-to-7500-nodes/](https://openai.com/index/scaling-kubernetes-to-7500-nodes/)

[8] Kubernetes Documentation. Resource Bin Packing (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/](https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/)

[9] Kubernetes SIG-Scheduling. Trimaran: Real Load Aware Scheduling Plugins (2024) [https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/trimaran](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/trimaran)

[10] Kubernetes SIG-Scheduling. Descheduler for Kubernetes (2024) [https://github.com/kubernetes-sigs/descheduler](https://github.com/kubernetes-sigs/descheduler)

[11] Kubernetes Documentation. Specifying a Disruption Budget for your Application (2024) [https://kubernetes.io/docs/tasks/run-application/configure-pdb/](https://kubernetes.io/docs/tasks/run-application/configure-pdb/)

[12] Kubernetes SIG-Node. Control CPU Management Policies on the Node (2024) [https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)

[13] Kubernetes SIG-Node. KEP-1769: Memory Manager (2021) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1769-memory-manager](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1769-memory-manager)

[14] Kubernetes Documentation. Control Topology Management Policies on a node (2024) [https://kubernetes.io/docs/tasks/administer-cluster/topology-manager/](https://kubernetes.io/docs/tasks/administer-cluster/topology-manager/)

[15] Kubernetes SIG-Scheduling. KEP-119: Topology Aware Scheduler Plugin Based on NodeResourceTopology CRD (2023) [https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/noderesourcetopology](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/noderesourcetopology)

[16] Kubernetes SIG-Node. Node Feature Discovery & Topology Updater (2024) [https://kubernetes-sigs.github.io/node-feature-discovery/](https://kubernetes-sigs.github.io/node-feature-discovery/)

[17] Kubernetes SIG-Scheduling. Coscheduling Plugin & PodGroup Specification (2024) [https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/coscheduling](https://github.com/kubernetes-sigs/scheduler-plugins/tree/master/pkg/coscheduling)

[18] CNCF Volcano Project. Volcano Batch & Gang Scheduling Architecture (2024) [https://volcano.sh/en/docs/architecture/](https://volcano.sh/en/docs/architecture/)

[19] Kubernetes SIG-Scheduling. Kueue: Job Queueing, Cohort Borrowing & Preemption (2024) [https://kueue.sigs.k8s.io/docs/concepts/](https://kueue.sigs.k8s.io/docs/concepts/)

[20] Myeongjae Jeon et al. Analysis of Large-Scale Multi-Tenant GPU Clusters for DNN Training Workloads (USENIX ATC, 2019) [https://www.usenix.org/conference/atc19/presentation/jeon](https://www.usenix.org/conference/atc19/presentation/jeon)

[21] Kubernetes SIG-Scalability. Kubernetes Scalability thresholds [https://github.com/kubernetes/community/blob/master/sig-scalability/configs-and-limits/thresholds.md](https://github.com/kubernetes/community/blob/master/sig-scalability/configs-and-limits/thresholds.md)

[22] OpenShift Documentation. Scheduling NUMA-aware workloads [https://github.com/openshift/openshift-docs/blob/main/scalability_and_performance/cnf-numa-aware-scheduling.adoc](https://github.com/openshift/openshift-docs/blob/main/scalability_and_performance/cnf-numa-aware-scheduling.adoc)

---

上一篇：[SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md) · [目录](./README.md) · 下一篇：[SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)
