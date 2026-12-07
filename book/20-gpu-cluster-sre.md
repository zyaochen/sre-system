# SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏

> **一句话**：单机 `99.9%` 可用的 GPU 服务器在 `16,384` 卡同步训练集群里会把平均无故障间隔压缩到 `3.09 h`——治住异构集群要守住四道防线：用 K8s 1.32+ `DRA` 结构化参数与硬件 `MIG` 终结静态 `Device Plugin` 的拓扑盲分与 `Time-Slicing` 显存连坐，按 `Xid` 矩阵将业务越界（`Xid 13 / 31`）与致命硬件异常（`Xid 64 / 79 / 95`）严格分流，盯紧 HBM3 `Row Remapper` 的 `Pending` 重置窗口，并用 `DCGM` 节流位图叠加调度间歇 `5 分钟` 黄金确定性 GEMM 哈希巡检揪出降频慢卡与零报错的静默数据损坏（SDC）。
>
> 🎯 **这篇文档解决什么问题**：线上异构集群常撞上四类反常识现场——「Pod 同时申请 GPU 与 `400G` RDMA 网卡，静态 `Device Plugin` 却跨 Socket 盲分跌入 `SYS` 慢路径，或开 `Time-Slicing` 后因单容器显存泄漏连坐打崩同卡全部服务」、「万卡预训练每 `3` 小时中断一次，面对 `NVRM: Xid` 分不清该通知算法修越界算子还是拆机换卡，甚至遇到 `Xid 95` 未遏制错误或 `Row Remap Pending` 时因监控句柄占卡导致 `nvidia-smi -r` 重置失败、离线坏页无法由备用行回收」、「千卡训练零报错、零丢包，单步耗时却膨胀 `40%`，原因竟是 `1` 张冷板微堵慢卡从 `1980 MHz` 降频至 `1320 MHz` 拖住全员」、「训练数日后 `Loss` 突飙 `NaN`，整群零 `Xid`、零 `ECC`，回滚快照仍反复复现」。本篇不重讲机内 PCIe/BAR1 与驱动栈（见 [SYS-18](./18-ai-node-architecture.md)）、GPUDirect Storage 与异步快照（见 [SYS-19](./19-ai-storage-checkpoint.md)），也不重讲跨机慢链路隔离（见 [`SRE-Network` NET-20](https://zyaochen.github.io/sre-network/20-gpu-fabric-sre/)）与核函数调优（见 [`从 0 开始 GPU 优化`](https://zyaochen.github.io/zero-to-gpu/)），专注拆解 K8s 异构编排、硬件 RAS、慢卡/SDC 防御与节点自愈闭环。
>
> 使用方式：第 1 章剖析静态 `Device Plugin` 到 K8s 1.32+ `DRA`（`KEP-4381`）的演进，对比 `Time-Slicing`、CNCF `HAMi`（`LD_PRELOAD`）与硬件 `MIG` 三条切分路线；第 2 章基于 Meta `Llama 3` `16,384` 卡 `54 天` `419 次` 中断实证，拆解 `Xid` 分级矩阵与 HBM3 动态行重映射；第 3 章推演万卡同步屏障下的降频木桶算术与 SDC 四级防御；第 4 章设计 `NPD + dcgm-exporter + Health Controller` 三级自愈状态机；第 5 章复盘三起典型故障。线上排障可直翻第 6 章执行 13 项量化 Runbook。文中数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **静态 `Device Plugin` 把 GPU 降维成无拓扑整数，K8s 1.32+ `DRA` 借 `ResourceSlice` 与 CEL 在中心调度期锁死同 Switch 亲和，单卡多租户强隔离需靠硬件 `MIG`**。传统 `Device Plugin` 仅上报 `nvidia.com/gpu: 8` 整数计数 [[3]](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/)，看不见哪张卡与哪张 `400G` RNIC 同处一颗 PCIe Switch（`PIX`）。`KEP-4381`（K8s 1.30–1.31 Alpha、1.32 Beta、1.34 GA 的结构化参数 `DRA`）将 `8×GPU` 与 `8×RNIC` 的容量及 Switch ID 暴露至 `ResourceSlice`，由 `kube-scheduler` 求值 CEL 表达式原生联合绑定 [[1]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/4381-dra-structured-parameters) [[2]](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/)。单卡共享上，`Time-Slicing` 零显存与零故障隔离且承受时间片上下文切换开销 [[7]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html)；CNCF `HAMi` 靠 `LD_PRELOAD` 劫持 `cuMemAlloc` 做 `1 MiB` 软配额却防不住 L2 争抢与整卡重置 [[8]](https://github.com/Project-HAMi/HAMi)；单卡切分中仅硬件 MIG 物理切出最多 `7` 个独立实例（`最多 7 个物理实例`），提供独立 SM、L2、内存控制器与独立硬件故障域 [[9]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)。
- **万卡训练 `58.7%` 的意外中断源于 GPU 与 HBM 异常，`Xid` 须剥离算子越界与硬件损毁，`Row Remap Pending` 须趁维护窗重置生效**。`Llama 3` `405B` 在 `16,384 张` H100 上训练 `54 天` 发生 `419 次` 意外中断（折算集群 `MTBF ≈ 3.09 h`），表 5 中 6 项 GPU 类故障共 `268` 次（实占 `64.0%`，含通用 GPU 故障 `148` 次占 `35.3%`、HBM3 `72` 次占 `17.2%`、SRAM `19` 次占 `4.5%`、GPU 系统处理器 `17` 次及 SDC/热传感各 `6` 次；原文因将 `148/419` 误印为 `30.1%` 而汇总写出 `58.7%`）[[10]](https://arxiv.org/abs/2407.21783)。`Xid 13 / 31 / 43` 属业务算子越界免换卡；`Xid 48 / 63 / 64 / 74 / 79 / 94 / 95 / 119 / 120` 则对应双比特 ECC、冗余耗尽、NVLink 误码、PCIe 掉卡（全返 `0xFF`）与 GSP 死锁 [[12]](https://docs.nvidia.com/deploy/xid-errors/index.html)。HBM3 置位 `Pending: Yes`（`Xid 63`）后驱动先动态下线坏页保运行，但须在维护窗排空句柄执行 `nvidia-smi -r` 方能激活每 Bank 最多 `8 行` 不可纠正错误备用行并回收离线页，而未遏制 `Xid 95` 则必须立即重置整卡 [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。
- **同步屏障下 `1 张` 降频慢卡可拖垮 `9,999 张` 好卡，零报错 SDC 须靠四级巡检与 `AllReduce` 前哨兵拦截**。`10,000 张` H100 中只要 `1 张` 因散热或 PSU 刹车从 `1980 MHz` 跌至 `1320 MHz` 或 `900 MHz`（`1980→900 MHz`），按本文同步屏障算例单步耗时即从 `1.50 s` 涨至 `2.10 s`（慢 `40%`）或 `2.94 s`（慢 `96%`），须借 DCGM 时钟节流位图秒级定界 [[15]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html)。针对零 `Xid`/零 `ECC` 的静默数据损坏（SDC）[[10]](https://arxiv.org/abs/2407.21783) [[18]](https://arxiv.org/abs/2102.11245)，须布设「准入 `dcgmi diag -r 3/4` → 间歇 `5 分钟` 黄金 GEMM `SHA-256` 比对 → `AllReduce` 前分 Rank `Grad Norm` 哨兵 [[17]](https://arxiv.org/abs/2410.21680) → 污点摘除与热回滚」闭环。
- **自愈控制环按「热重置、`24 h` 限 `1 次` 冷重启、直转 RMA」三级收敛**。融合 `NPD` 与 `dcgm-exporter` [[16]](https://github.com/NVIDIA/dcgm-exporter) [[21]](https://github.com/kubernetes/node-problem-detector)，对 `Pending` 空闲重置并跑 `dcgmi diag -r 2` 解封；按工程阈值对首次 `Xid 79 / 119` 限 `24 h` 内 `1 次` IPMI 冷重启，对 `Xid 64`、复现掉卡、持续 `< 1320 MHz` 及 SDC 永久隔离转 RMA，并联动编排层自动驱逐坏节点与弹性续训 [[20]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng) [[22]](https://github.com/NVIDIA/nvidia-resiliency-ext)。

本篇锚定全书四维度：执行与调度穿透 `DRA` CEL 求解、`Time-Slicing` 抢占气泡与万卡同步木桶等待；地址与容量拆解 `HAMi` `cuMemAlloc` 拦截、`MIG` 内存通道硬切分及 HBM3 `Row Remapper` 免除 `2 MiB` 大页碎裂；持久化与吞吐衔接 InfoROM 非易失记录与污染前健康快照回滚；隔离与护栏界定 `MIG` 错误域、`Xid 94/95` 遏制边界、SDC 门禁与三级自愈状态机。容量用二进制 `MiB / GiB`，吞吐用十进制 `GB/s`。

![万卡 GPU 节点靠四层防线拦截硬件退化与静默算错](assets/20-gpu-cluster-sre/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与遥测接口 | 收敛动作 |
|---|---|---|---|
| 第 1 章 · K8s 异构调度 | 为何 `Device Plugin` 总分出跨路慢组合？单卡切分怎么选？ | `DRA`（`ResourceSlice`/CEL）、CDI、`HAMi`、`MIG` | 切 `DRA` 联合绑定，多租户强开 `MIG` |
| 第 2 章 · Xid 与行重映射 | 报 `Xid` 该杀进程还是换卡？`Pending: Yes` 有何风险？ | `dmesg NVRM: Xid`、HBM3 ECC、`Row Remapper` | 分流 `Xid 13/31` 与 `64/79/95`，空闲重置 |
| 第 3 章 · 慢卡与 SDC | 零报错为何单步慢 `40%` 或 `Loss` 突飙 `NaN`？ | `CLOCK_THROTTLE_REASONS`、`dcgmi diag`、黄金 GEMM | 摘除 `< 1320 MHz` 慢卡，拦在同步前 |
| 第 4–6 章 · 自愈与 Runbook | 每 `3.09 h` 中断如何免人工风暴并在十分钟内止损？ | `NPD` + 三级自愈机 + 3 起复盘 + 13 项 Runbook | 热重置 → 限次冷重启 → 自动 RMA |

---

## 第 1 章 · Kubernetes 异构设备管理演进：从静态 `Device Plugin` 到 K8s 1.32+ `DRA` 与 `MIG` 硬切分

AI 训练服务器内的 `8×GPU` 与 `8×RNIC` 分挂在 `4` 颗 PCIe Switch 子树下（见 [SYS-18](./18-ai-node-architecture.md)）。若编排层像管普通 CPU 一样抹平设备拓扑与内部容量属性，`900 GB/s` 的 NVLink 与 `55–58 GB/s` 的 `PIX` 直通在调度落盘那一刻就会退化为跨路拥塞。

### 1.1 静态 `Device Plugin` 的三大结构性盲区

Kubernetes 1.10 引入的 `Device Plugin`（`v1beta1` gRPC：`ListAndWatch` 与 `Allocate`）将加速器抽象为 `Node.status.allocatable` 里的整数计数器（如 `nvidia.com/gpu: 8`）[[3]](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/)，在大规模异构生产中暴露出三道硬伤：

1. **中心调度拓扑失明（先盲分、后拒收）**：`kube-scheduler` 只知节点剩 `4` 张卡，看不见它们是同属 `Socket 0` 还是散落四颗 Switch。Pod 盲目 `Bind` 到节点后，才由 `kubelet` `Topology Manager`（见 [SYS-14](./14-k8s-scheduler-numa.md)）做事后准入校验；一旦不满足 `single-numa-node`，当场拒收报 `Topology Affinity Error`，诱发控制器重建风暴。
2. **无法跨驱动联合分配 `GPU + 400G RNIC`**：GPU 插件与 RDMA 插件各自独立响应 `Allocate()`，常将 `Socket 0` 的 `GPU 0` 与 `Socket 1` 的 `mlx5_4` 塞进同一容器，使 GPUDirect RDMA 跌入 `15–22 GB/s` 的跨 UPI `SYS` 慢路径（见 [SYS-18](./18-ai-node-architecture.md)）。
3. **不支持参数化切分与安全共享**：整数计数只允许申请整卡，无法原生表达「显存 `>= 20 GiB` 且架构为 Hopper」，更无法在容器间按需切分并隔离单卡显存。

### 1.2 K8s 1.32+ `DRA`（`KEP-4381` 结构化参数）与 GPU Operator 协同

为根治标量计数器的缺陷，Kubernetes 推出 DRA（Dynamic Resource Allocation，`resource.k8s.io/v1beta1`）。告别 1.26–1.29 早期 Alpha 阶段调度器与外部控制器异步往返的高延迟后，经 K8s 1.30–1.31 Alpha 演进、1.32 晋升 Beta（`v1beta1`）并在 1.34 GA（`v1`）的 `KEP-4381`（Structured Parameters）将设备拓扑与容量标准化为原生字段，让 `kube-scheduler` 在内存缓存中毫秒级独立完成协同求解 [[1]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/4381-dra-structured-parameters) [[2]](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/)。

![DRA 在中心调度期完成 CEL 筛选与同 Switch 拓扑绑定](assets/20-gpu-cluster-sre/fig-02.svg)

配合 NVIDIA GPU Operator [[6]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html) 与 `dra-driver-nvidia-gpu`（原 `k8s-dra-driver-gpu`）[[5]](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu)，`DRA` 核心链路分四步闭环：

1. **`ResourceSlice` 暴露真实硬件画像**：节点 DRA 插件扫描 NVML 与 PCIe 树，向 API Server 上报全机 `8×GPU` 与 `8×RNIC` 的型号、容量（`80 GiB`）、标准拓扑属性 `resource.kubernetes.io/numaNode`、`resource.kubernetes.io/pcieRoot`（及自定义 Switch 拓扑标签）。
2. **`DeviceClass` 收敛平台级模板**：管理员预设 `gpu.nvidia.com` 等设备类及厂商专属 `OpaqueDeviceConfiguration`（`spec.config[].opaque`）。
3. **`ResourceClaim` 执行 CEL 筛选与跨设备对齐**：作业用 CEL（Common Expression Language）过滤 `HBM >= 80 GiB`，并用 `constraints[].matchAttribute: "resource.kubernetes.io/pcieRoot"`（或双方驱动统一注入的自定义 Switch 属性）锁死 GPU 与 `400G` RNIC 的本地拓扑亲和。
4. **中心绑定与节点 CDI 注入**：`kube-scheduler` `DynamicResources` 插件将分配结果写入 `ResourceClaim.status.allocation`；目标节点 `kubelet` 调用 `NodePrepareResources` 生成 CDI（Container Device Interface） JSON 规范 [[4]](https://github.com/cncf-tags/container-device-interface)，由 `containerd` 精准挂载 `/dev/nvidia*`、RDMA 字符设备与驱动库。

```yaml
apiVersion: resource.k8s.io/v1beta1
kind: ResourceClaimTemplate
metadata:
  name: rail-aligned-gpu-nic
spec:
  spec:
    devices:
      requests:
      - name: train-gpu
        deviceClassName: gpu.nvidia.com
        selectors:
        - cel:
            expression: >-
              device.attributes["gpu.nvidia.com"].productName.contains("H100") &&
              device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0
      - name: rdma-nic
        deviceClassName: rdma.networking.k8s.io
        selectors:
        - cel:
            expression: device.attributes["rdma.networking.k8s.io"].linkSpeed == "400Gbps"
      constraints:
      - requests: ["train-gpu", "rdma-nic"]
        matchAttribute: "resource.kubernetes.io/pcieRoot"   # 强制同 PCIe Root Complex（若双端插件注入自定义 Switch 属性可收紧至 PIX）
```

```bash
$ kubectl get resourceslices --field-selector spec.nodeName=gpu-node-042
$ kubectl get resourceclaims -n ai-train -o custom-columns=\
NAME:.metadata.name,DEVICES:.status.allocation.devices.results[*].device
NAME                   DEVICES
llama-worker-0-claim   gpu-0,mlx5-0
```

底层宿主交付由 GPU Operator 以 DaemonSet 流水线编排 `driver-container`（免宿主机编译加载 `nvidia.ko / nvidia-uvm.ko / nvidia-peermem.ko`）、`nvidia-container-toolkit`（CDI 配置）、`dra-driver-nvidia-gpu`、`mig-manager` 与 `dcgm-exporter` [[6]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)，实现驱动原子滚动升级。

### 1.3 GPU 切分三路线生死对比：`Time-Slicing` vs `HAMi`（`LD_PRELOAD`）vs 硬件 `MIG`

在线小模型推理与开发容器共享单张 `H100 (80 GiB)` 时，三条切分路线在显存隔离、缓存争抢与爆炸半径上差异悬殊 [[7]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html) [[8]](https://github.com/Project-HAMi/HAMi) [[9]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)：

![Time-Slicing 零显存隔离，MIG 切出 7 个独立硬件故障域](assets/20-gpu-cluster-sre/fig-03.svg)

1. **路线 ①：`Time-Slicing`（驱动时间片轮转）**
   通过配置任意整数 `replicas`（如文档示例中的 `4` 份）将 `1` 张物理卡注册为多份虚拟配额 [[7]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html)。无任何显存与故障隔离：任一容器显存泄漏吃光 `80 GiB` HBM，同卡其余容器 `cudaMalloc` 集体报 OOM 一崩全崩；且跨 Context 时间片抢占会引入额外上下文切换开销，不适合多租户强隔离生产环境。
2. **路线 ②：用户态 API 劫持虚拟化（CNCF `HAMi` / `vcuda`）**
   面向无 MIG 的中端卡或超细切分场景，HAMi 向容器注入 `LD_PRELOAD=/usr/local/vgpu/libvgpu.so` [[8]](https://github.com/Project-HAMi/HAMi)：在用户态劫持 `cuMemAlloc_v2` 校验共享内存配额表（支持 `1 MiB` 步长软限），并劫持 `cuLaunchKernel` 插入时间片休眠限流算力。但其局限同样刚性：静态直调 `ioctl` 可绕过 `LD_PRELOAD`；多容器仍混用同一片 L2 缓存与内存控制器；遇到硬件级双比特 ECC 触发整卡 Reset 时依旧全卡连坐。
3. **路线 ③：硬件 `MIG`（Multi-Instance GPU，多租户强隔离首选）**
   `A100/H100` 在硅片层把计算阵列、L2 切片、Crossbar 通路与 HBM 内存控制器物理硬分区，单卡可切出最多 `7` 个独立实例（`最多 7 个物理实例`，如 `7 × 1g.10gb`）[[9]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html) [[13]](https://developer.nvidia.com/blog/nvidia-hopper-architecture-in-depth/)。每个实例独享物理带宽（零噪声邻居，对照 CPU RDT 见 [SYS-16](./16-colocation-isolation.md)）与独立硬件故障域——某实例触发非法访存被硬件栅栏就地锁死，其余 `6` 个实例零抖动。重切分区需在空闲态通过 `mig-manager` 或命令执行：

```bash
$ sudo nvidia-smi -i 0 -mig 1
$ sudo nvidia-smi mig -cgi 19,19,19,19,19,19,19 -C -i 0   # 创建 7 个 1g.10gb 独立硬件实例
$ nvidia-smi -L | head -n 4
GPU 0: NVIDIA H100 80GB HBM3 (UUID: GPU-8f21c4...)
  MIG 1g.10gb     Device  0: (UUID: MIG-41a9e0...)
  MIG 1g.10gb     Device  1: (UUID: MIG-72b8d1...)
```

---

## 第 2 章 · 万卡硬件故障实证与 `Xid` / HBM ECC / `Row-Remapping` 自愈机制

单张 GPU 年故障率仅 `1%–2%`，但当集合通信将 `16,384 张` H100 捆绑成「单卡掉线、全员停摆」的串联系统时，硬件异常便从低概率偶发演变为每数小时必至的稳态冲击。

### 2.1 Meta `Llama 3` 万卡训练 `54 天` `419 次` 中断实证与 `MTBF` 算术

按全书串联系统公式（`tools/arith.py mtbf`，见 [SYS-19](./19-ai-storage-checkpoint.md)、[SYS-22](./22-system-arithmetic.md)），`2,048` 台 `8` 卡节点（`16,384 张` H100）在单节点综合 $`\text{MTBF}_{\text{node}} \approx 6,328\text{ h}`$ 下的集群平均无故障间隔为：

$$\text{MTBF}_{\text{cluster}} = \frac{\text{MTBF}_{\text{node}}}{N} = \frac{6,328\text{ h}}{2,048} \approx 3.09\text{ h}$$

Meta `Llama 3` `405B` 报告（`Grattafiori, Dubey et al., arXiv:2407.21783` `§3.3.4`）公开实证 [[10]](https://arxiv.org/abs/2407.21783)：连续 `54 天` 预训练共发生 `419 次` 意外中断（另含 `47` 次计划维护，按 `54 × 24 / 419` 折算集群 `MTBF ≈ 3.09 h`）；仰仗自动化诊断重启与高效分布式 Checkpointing，有效训练时长占比仍保持 `> 90%`。

![Llama 3 万卡训练 419 次意外中断中 64.0% 源于 GPU 子系统](assets/20-gpu-cluster-sre/fig-04.svg)

这 `419 次` 意外中断按原文表 5 的真实拆解如上图所示 [[10]](https://arxiv.org/abs/2407.21783)：前六大单项依次为通用 GPU 故障（`Faulty GPU`）`148` 次（实占 `35.3%`，原文表内误印为 `30.1%`）、GPU HBM3 显存 `72` 次（`17.2%`）、软件 Bug `54` 次（`12.9%`）、网络交换机/线缆 `35` 次（`8.4%`）、主机非计划维护 `32` 次（`7.6%`）、GPU 片上 SRAM `19` 次（`4.5%`）；其余 `12` 项长尾共 `59` 次，含 GPU 系统处理器 `17` 次（`4.1%`）、主机 NIC `7` 次（`1.7%`）、NCCL 看门狗超时 `7` 次（`1.7%`）、GPU 静默数据损坏 `6` 次（`1.4%`）、GPU 热界面/传感器 `6` 次（`1.4%`），以及 SSD/PSU 各 `3` 次与机箱/IO 扩展板/外部依赖/CPU/主存各 `2` 次。全部 `6` 项 GPU 分类合计 `268` 次（实占 `64.0%`；原文正文因直接累加表内含错印 `30.1%` 的六个百分比而写成 `58.7%`）。

### 2.2 NVIDIA `Xid` 错误码排障分类矩阵

GPU 硬件、GSP 固件或 `nvidia.ko` 检出异常时，会向 `/dev/kmsg` 写入 `NVRM: Xid (PCI:0000:9b:00): 79, pid=184920, ...` 日志 [[12]](https://docs.nvidia.com/deploy/xid-errors/index.html)。自动化排障必须严格区分「业务越界」与「硬件损毁」[[12]](https://docs.nvidia.com/deploy/xid-errors/index.html)：

![Xid 13/31 归因业务算子越界，Xid 64/79/95 须立即隔离节点](assets/20-gpu-cluster-sre/fig-05.svg)

- **业务软件越界类（`Xid 13 / 31 / 43`：硬件完好，不要盲目换卡）**
  - **`Xid 13 / 43`**：`Xid 13`（Graphics/Compute Engine Exception）系用户自定义 Triton/CUDA 核函数执行非法指令或越界，驱动随后中止通道刷出结果码 `Xid 43`（Stopped Processing）。只要不伴随硬件类 Xid 或 ECC 计数增长，绝大多数源于核函数代码缺陷（仅极少数由驱动或硬件边缘故障触发），应保留节点在线并推 `compute-sanitizer` 报告给研发排查。
  - **`Xid 31`（GPU Memory Page Fault）**：GPU MMU 捕获非法指针解引用（如词表索引负数越界）。独占或 `MIG` 下仅违规进程退出；但若共用 CUDA MPS，Fatal Fault 会连坐杀死同卡全部客户端（见 [SYS-18](./18-ai-node-architecture.md)）。
- **关键硬件 / 互联 / 固件类（`Xid 48 / 63 / 64 / 74 / 79 / 94 / 95 / 119 / 120`：秒级 `Cordon` 隔离）**
  - **`Xid 48 / 63` 与 `Xid 64`**：`Xid 48` 为显存双比特不可纠正翻转（DBE）；成功登记 InfoROM 待替换表报 `Xid 63`（需重置生效）；单 Bank `8 行` 冗余耗尽则报 `Xid 64`（Row Remapping Failure），须永久隔离直转 RMA [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。
  - **`Xid 74`（NVLink Error）**：NVLink SerDes 或 NVSwitch 链路帧校验超限，集合通信卡死，须隔离压测检修。
  - **`Xid 79`（Fallen off the bus）**：PCIe 掉卡顽疾。CPU 读配置空间全返 `0xFF`（对比 CPU MCE 见 [SYS-01](./01-cpu-cache-hw.md)），诱因含供电瞬态塌陷、Retimer 失锁或金手指虚焊。此时带内 `nvidia-smi -r` 通常因配置空间失联而失败，须调带外 BMC 执行 `1 次` 断电冷重启；复现则转 RMA。
  - **`Xid 94 / 95`（Contained vs Uncontained ECC）**：自 Ampere（`A100`）引入并延续至 Hopper 的 RAS 错误遏制分级 [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。`Xid 94` 将毒化数据锁在单一上下文内，其余 `MIG` 实例无恙；`Xid 95` 表示毒化扩散至共享页表或 NVLink 单元，整卡锁入 `Requires Reset` 团灭关联容器，须立即排空重置整卡。
  - **`Xid 119 / 120`（GSP Timeout / Error）**：板载 RISC-V GSP 固件死锁，常致宿主机 `nvidia-smi` 卡入不可中断 `D` 状态（见 [SYS-02](./02-process-scheduler.md)），需重置或冷重启并升级固件。

### 2.3 HBM3 动态行重映射（`Row Remapping`）：警惕 `Pending: Yes` 关键窗口

旧架构（Turing 及更早的 Volta/Pascal）依赖软件动态页退役（`Dynamic Page Retirement`，上限 `64` 页）：当发生双比特不可纠正错误（DBE）或同一地址累计两次单比特错误（SBE）时，驱动在下一次初始化时下线整张 `4 KiB` 或 `64 KiB` 物理页并在地址空间留下软件可见空洞 [[14]](https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html)（主存大页碎片对照见 [SYS-03](./03-virtual-memory-oom.md)）。`A100/H100` 升级为内存控制器硅片级 `Row Remapper` [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)：每个 HBM Bank 预留 `8 行` 备用物理行（`≤8 行`），检出 `DBE ≥ 1`（`Xid 48 / 94`）或高频单比特错误时直接在行译码层透明重定向，零容量损失且 `2 MiB` 大页零碎裂。

线上需准确把握 `Pending: Yes` 窗口期的两阶段协同机制：运行期检出已遏制双比特 ECC（`Xid 94`）并写入 InfoROM（`Xid 63`）后，驱动立即通过 `Dynamic Page Offlining` 将含坏点的物理页标记为不可用，确保当前与新启动的 CUDA 负载均不再分配该坏页；与此同时硬件将 `Row Remap Pending` 置为 `Yes`，待维护窗排空所有进程句柄并执行 `nvidia-smi -r` 后，HBM 控制器才用备用物理行完成硬件级替换并回收离线页（虚机热迁入前亦须先完成重置）[[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。若遇到未遏制错误（`Xid 95`）整卡会直接锁入 `Requires Reset`；而当单 Bank 耗尽 `8 行` 不可纠正错误备用行、同一已映射行二次报错或全卡累计达 `512` 次不可纠正重映射时，置位 `Remapping Failure`（`Xid 64`）直转 RMA [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。

![HBM 行重映射先动态下线坏页，再靠空闲 GPU Reset 永久生效](assets/20-gpu-cluster-sre/fig-06.svg)

```bash
$ nvidia-smi -i 2 -q -d ROW_REMAPPER | grep -E "Uncorrectable|Pending|Remapping Failure|None"
        Uncorrectable Error               : 1
        Pending                           : Yes
        Remapping Failure Occurred        : No
            None                          : 0 bank(s)   # None > 0 表示已有 Bank 耗尽全部 8 行冗余

# 排空容器并暂停占用句柄服务后执行秒级热重置，确认恢复 Pending: No 并回收离线页
$ kubectl cordon gpu-node-019 && kubectl drain gpu-node-019 --ignore-daemonsets --delete-emptydir-data
$ sudo systemctl stop nvidia-dcgm && sudo nvidia-smi -r -i 2
```

---

## 第 3 章 · 万卡集群隐形风险：降频慢卡木桶效应与静默数据损坏（SDC）

比直接崩溃的 `Xid` 更凶险的是不抛退出码的灰犀牛故障：拖慢全群的降频慢卡与静默污染权重的 SDC。

### 3.1 万卡同步屏障木桶算术：`1 张` 慢卡如何拖垮 `9,999 张` 健康卡？

混合并行每步反向传播末尾均有全局同步屏障（`AllReduce`，网络侧慢链路见 [`SRE-Network` NET-20](https://zyaochen.github.io/sre-network/20-gpu-fabric-sre/)）。设 `10,000 张` H100 满血运行于 $`f_{\text{base}} = 1980\text{ MHz}`$，单步计算 $`T_{\text{comp}} = 1.20\text{ s}`$、暴露通信 $`T_{\text{comm}} = 0.30\text{ s}`$，则 `9,999 张` 健康卡基线耗时为 `1.50 s`（`1.5 s`）。当仅 `1 张` 卡因液冷微堵、硅脂干裂或 PSU 功耗刹车降频至 $`f_{\text{slow}}`$ 时，其余 `9,999 张` 卡被迫在 `ncclDevKernel_AllReduce` 自旋空等（`GPU-Util` 虚高 `100%`）：

$$T_{\text{step}}(f_{\text{slow}}) = 1.20\text{ s} \times \frac{1980}{f_{\text{slow}}} + 0.30\text{ s}$$

按四档频率复算（下图纵轴上限 `3.5` `s`）：`1980 MHz` 为 `1.50 s`（`1.5`）；轻度功耗节流 `1650 MHz` 升至 `1.74 s`（`+16%`）；风道/冷板过热软降频 `1320 MHz` 恶化至 `2.10 s`（`2.1`，拖慢 `40%`）；重度热保护或硬件刹车跌至 `900 MHz` 时升至 `2.94 s`（拖慢 `96%`）。

![单卡热降频至 900 MHz 可将万卡同步单步耗时从 1.50 s 拖至 2.94 s](assets/20-gpu-cluster-sre/fig-07.svg)

线上须通过 `DCGM_FI_DEV_CLOCK_THROTTLE_REASONS` 位图与 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE` 秒级定界 [[15]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html) [[16]](https://github.com/NVIDIA/dcgm-exporter)：`0x01`（`GpuIdle`）与偶发 `0x04`（`SwPowerCap`）属常态；而 `0x08`（`HwSlowdown`，高温或供电异常触发硬件时钟分频 `>= 2x`，即降至 `<= 50%`）、`0x20`（`SwThermalSlowdown`，核心或 HBM 触及型号额定最高工作温度触发软件热降频）、`0x40`（`HwThermalSlowdown`）及 `0x80`（`HwPowerBrakeSlowdown`，外部电源告警拉低电源刹车信号）一旦在训练期激活，须立即摘除慢节点：

```bash
$ nvidia-smi -i 3 -q -d PERFORMANCE,TEMPERATURE,CLOCK | grep -E "Slowdown|Current Temp|Graphics\s+:"
        HW Slowdown                       : Not Active
        SW Thermal Slowdown               : Active
        HW Power Brake Slowdown           : Not Active
        GPU Current Temp                  : 86 C
        Memory Current Temp               : 96 C
        Graphics                          : 1245 MHz
```

### 3.2 静默数据损坏（SDC）机理与四级纵深防御闭环

Google 与 Meta 的大规模硅片研究证实，先进制程芯片的组合算术逻辑存在逃过出厂测试的边缘缺陷 [[18]](https://arxiv.org/abs/2102.11245) [[19]](https://doi.org/10.1145/3458336.3465297)；Meta 在 `Llama 3` 预训练表 5 中亦记录到 `6` 次归类于 GPU 的静默数据损坏（SDC）中断 [[10]](https://arxiv.org/abs/2407.21783)，而其大规模机器学习集群可靠性报告（`Kokolis et al., arXiv:2410.21680`）亦指出工程上常通过监控模型收敛期的梯度或激活突变来防范 SDC [[17]](https://arxiv.org/abs/2410.21680)。因 ECC 仅覆盖 HBM/L2/寄存器存储而不校验脉动乘加门电路，单颗劣质 SM 在 `700 W` 瞬态负载电压跌落（`Vdroop`）下算出的 `1` 个 `NaN` 或偏差值，经 1 次 `AllReduce` 即传染全部 `16,384 张` GPU 权重，盲目回滚只会陷入无限重炸循环。

![四级纵深防御在 AllReduce 扩散前拦截静默数据损坏](assets/20-gpu-cluster-sre/fig-08.svg)

工程上必须构筑四级机械防线 [[15]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html) [[17]](https://arxiv.org/abs/2410.21680) [[20]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)：

1. **准入深度烤机（`dcgmi diag -r 3/4`）**：上架与返修必跑 `dcgmi diag -r 3`（Hopper 官方标称 `4` 卡系统 `< 10` 分钟、`8` 卡系统 `< 35` 分钟）及含 `pulse_test` 脉冲跳变负载的 `-r 4`，借高低功耗瞬态切换诱发 `Vdroop` 筛出边缘坏芯。
2. **调度间歇 `5 分钟` 黄金确定性 GEMM 巡检（Prologue / Epilogue）**：每次大作业启动前在 `InitContainer` 锁死确定性算法，全机 `8` 卡并发执行 `5 分钟` 多精度（`BF16/FP16/FP8`）脉冲矩阵乘，将输出 `SHA-256` 摘要与黄金真值比对；`1 bit` 失配即打 `sre.ai/sdc-suspect=true:NoSchedule` 污点拦截。
3. **`AllReduce` 前分 Rank 梯度范数哨兵**：赶在跨机同步之前通过训练钩子校验各 Rank 本地梯度范数 $`\|\nabla W_r\|_2`$（如 `isfinite()` 及偏离同组中位数 `< 10x`，梯度突变监控思路见 [[17]](https://arxiv.org/abs/2410.21680)），在毒化扩散前指认源头 `Rank -> Node -> GPU` 并交由容错训练扩展执行热重启 [[22]](https://github.com/NVIDIA/nvidia-resiliency-ext)。
4. **秒级摘除与热快照恢复**：自动 `cordon` 毒化节点、切入预热备机并回滚至污染前最近健康 Checkpoint（见 [SYS-19](./19-ai-storage-checkpoint.md)），嫌疑卡送离线多频点扫频台定罪退换（RMA）。

```python
import os, time, hashlib, torch
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")  # CUDA >= 10.2 确定性 cuBLAS 必需
torch.backends.cuda.matmul.allow_tf32 = False
torch.use_deterministic_algorithms(True)

def verify_golden_gemm(dev_id: int, golden_sha256: str, bursts: int = 15, inner: int = 20):
    dev, g = torch.device(f"cuda:{dev_id}"), torch.Generator("cpu").manual_seed(20261203)
    a = torch.randn((8192, 8192), dtype=torch.bfloat16, generator=g).to(dev)
    b = torch.randn((8192, 8192), dtype=torch.bfloat16, generator=g).to(dev)
    for b_idx in range(bursts):
        for _ in range(inner):
            c = torch.matmul(a, b)
        torch.cuda.synchronize(dev)
        digest = hashlib.sha256(c.cpu().view(torch.uint8).numpy().tobytes()).hexdigest()
        if not torch.isfinite(c).all() or digest != golden_sha256:
            raise RuntimeError(f"SDC mismatch on GPU {dev_id} burst {b_idx}: {digest}")
        time.sleep(0.02)  # 满载突发后短暂静默，制造功耗跳变脉冲诱发 Vdroop
```

---

## 第 4 章 · 节点自愈自动化控制环：从 `NPD` / `DCGM` 感知到三级恢复状态机

在集群 `MTBF 3.09 h` 的万卡规模下，人工看告警处置每次中断耗时逾 `30` 分钟，必将算力有效率拖垮。生产底座须将硬件排障编码为全自动控制环 [[20]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng) [[21]](https://github.com/kubernetes/node-problem-detector) [[22]](https://github.com/NVIDIA/nvidia-resiliency-ext)。

### 4.1 双通道感知融合：`Node Problem Detector` + `dcgm-exporter` + 看门狗

当发生 `Xid 79` 掉卡或 `Xid 119 / 120` GSP 死锁时，基于 NVML 轮询的采集器自身会卡进内核 `D` 状态；而慢性热降频（`1980→900 MHz`）与 `Row Remap Pending` 又往往不刷关键内核日志。节点侧须并行运行两条感知流：

1. **`NPD` 实时解析 `/dev/kmsg`** [[21]](https://github.com/kubernetes/node-problem-detector)：对 `Xid 13 / 31 / 43`（以及已遏制/待择机重置的 `Xid 63 / 94`）发送瞬态 `Event` 供业务认领或排期维护；对 `Xid 48 / 64 / 74 / 79 / 95 / 119 / 120` 等硬件异常立即将问题态 `NodeCondition` `GPUHardwareProblem` 从默认 `False` 置为 `True`，联动外部控制器秒级封锁节点。
2. **`dcgm-exporter` 遥测与 NVML 看门狗** [[16]](https://github.com/NVIDIA/dcgm-exporter)：每 `5–10 s` 采集 `ROW_REMAP_PENDING`、`ROW_REMAP_FAILURE`、`CLOCK_THROTTLE_REASONS` 与 NVLink CRC 计数；独立进程级看门狗若检出 `nvidia-smi` 子进程超时 `> 15 s` 挂死 `D` 态，立即上报 `NVMLHang`。

```json
{
  "plugin": "kmsg",
  "logPath": "/dev/kmsg",
  "source": "gpu-kmsg-monitor",
  "conditions": [
    {
      "type": "GPUHardwareProblem",
      "reason": "GPUHardwareHealthy",
      "message": "No fatal GPU Xid detected"
    }
  ],
  "rules": [
    {
      "type": "permanent",
      "condition": "GPUHardwareProblem",
      "reason": "FatalGPUXidDetected",
      "pattern": "NVRM: Xid \\(PCI:[^)]+\\): (48|64|74|79|95|119|120),"
    },
    {
      "type": "temporary",
      "reason": "ContainedOrUserXidEvent",
      "pattern": "NVRM: Xid \\(PCI:[^)]+\\): (13|31|43|63|94),"
    }
  ]
}
```

### 4.2 三级自动恢复与熔断状态机：热重置、限次冷重启与硬件 RMA

节点被自动 `cordon` 后，健康控制器按故障可逆性执行三级分流，既免除盲目拆机，又防止坏卡无限重启回流生产池 [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html) [[12]](https://docs.nvidia.com/deploy/xid-errors/index.html) [[20]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)：

![自愈控制环按 GPU 热重置、整机冷重启与硬件 RMA 三级分流](assets/20-gpu-cluster-sre/fig-09.svg)

1. **软件越界原位消化（`Xid 13 / 31 / 43`）**：保持节点在线免 `Cordon`（硬件 `MIG` 下异租户无感）；仅在开启共享 CUDA MPS 时联动滚动重启同组推理副本清理脏上下文。
2. **Level 1 · 软件热重置自愈（`nvidia-smi -r`，针对 `Xid 48/63/95` 与 `Row Remap Pending`）**：只要 `Remapping Failure == No`，待训练协调器切入热备节点或推理 Pod `drain` 排空后，停监控句柄执行 `nvidia-smi -r`（`3–8 s`）激活备用物理行；随后自动跑通 `dcgmi diag -r 2` 与 `5 分钟` 黄金 GEMM，核验 `Pending: No` 后自动 `uncordon` 归池。
3. **Level 2 · `24 h` 限 `1 次` 带外冷重启（针对首次 `Xid 79 / 119`）**：PCIe 掉卡（全返 `0xFF`）或 GSP 挂死时，控制器调 BMC IPMI 执行 `chassis power cycle` 重训 PCIe 链路，并在 Node Annotation 打时间戳；若 `24 h` 内第 `2` 次复现掉卡（超 `1 次` 预算），立即熔断重启升级至 Level 3。
4. **Level 3 · 永久隔离与自动 RMA（针对 `Xid 64/74`、持续降频 `< 1320 MHz` 与 SDC）**：命中备用行耗尽（`Xid 64`）、NVLink 持续误码（`Xid 74`）、二次掉卡、满载频率持续 `< 1320 MHz` 或黄金 GEMM 哈希失配时，锁死 `NoExecute` 污点，自动执行 `nvidia-bug-report.sh` 归档黑盒日志并按 PCIe BDF 物理槽位派发硬件 RMA 工单；返修后须通过 `dcgmi diag -r 4` 方可销单。

---

## 第 5 章 · 典型故障复盘：静默数据损坏毒化梯度、单卡热降频木桶效应与 `Pending` 漏重置风暴

### 5.1 【示意】案例一：`1 / 16,384` 张 GPU 静默算错（SDC）零报错毒化全局梯度

- **现象**：某 `16,384` 卡 H100 预训练集群运行至第 `41,200` 步时，全局 `Loss` 在 `3` 步内突变为 `NaN`；检索全群日志见 `0` 条 `Xid`、`0` 次 DBE ECC、网络 `0` 丢包。回滚快照跳过当前数据 Batch 重跑后，`40` 分钟内再次原地炸出 `NaN`，累计损耗逾 `20,000` 卡时。
- **定位**：紧急开启「`AllReduce` 前分 Rank 本地 `Grad Norm` 校验」[[17]](https://arxiv.org/abs/2410.21680)，在第 `3` 次复现瞬间抓获 `node-1176` 的 `GPU 3` 独自产出 `Inf`（其余 `16,383` 卡均在 `0.65–0.82`）。下线该机跑常规 `dcgmi diag -r 2` 仍显 `PASS`，直至施加高低功耗跳变的 `5 分钟` 确定性 `BF16` 黄金 GEMM 脉冲压测，才复现第 `72` 号 SM 在 `700 W` `Vdroop` 电压跌落时发生间歇算术翻转、输出 `SHA-256` 失配（硅片瞬态电压跌落致静默算错机理对照 [[18]](https://arxiv.org/abs/2102.11245)）。
- **处置**：永久隔离该节点送 RMA 换模组，联动编排器热补备机回滚健康快照恢复训练 [[20]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)；随后将「同步前 `Grad Norm` 熔断哨兵」（实测开销 `< 0.2%`）与调度 Prologue `5 分钟` 黄金 GEMM 固化为强制门禁。

### 5.2 【示意】案例二：冷板微堵触发单卡 `SW Thermal Slowdown`，千卡单步耗时拖慢 `40%`

- **现象**：某 `1,024` 卡（`128` 台液冷 H100）训练单步耗时从 `1.50 s` 恶化至 `2.10 s`（吞吐下降、单步拖慢 `40%`），大盘显示全员 `GPU-Util = 100%` 且零报错 [[15]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html)。
- **定位**：核查真实算力指标 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE` 与功耗，发现 `1,023` 张卡功耗仅 `460 W`（忙等同步屏障），唯独 `node-087` 的 `GPU 5` 核心结温达 `86 °C`（HBM `96 °C`），`CLOCK_THROTTLE_REASONS` 置位 `0x20`（`SwThermalSlowdown`）并偶跳 `0x08`（`HwSlowdown`），SM 频率从 `1980 MHz` 跌至 `1320 MHz`（尖峰跌至 `900 MHz`）。拆机确认为二次侧滤网破损致冷板微通道局部微堵。
- **处置**：自愈控制器按「满载 `SM_CLOCK < 1320 MHz` 持续 `60 s`」自动 `cordon` 摘除慢节点并补入备机，单步耗时立即恢复 `1.50 s`；冲洗回路更换冷板并通过 `dcgmi diag -r 3` 满载结温 `< 72 °C` 验收后归池。

### 5.3 【示意】案例三：HBM `Row Remap Pending` 漏做 GPU Reset，恶化为 `Xid 95` 团灭整机容器

- **现象**：某采用 `Time-Slicing` 混跑多个在线推理 Pod 的节点，`GPU 1` 上 `6` 个容器同秒报 `CUDA_ERROR_ECC_UNCORRECTABLE` 退出，后续重调容器均报 `Requires Reset` 秒崩 [[11]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html) [[12]](https://docs.nvidia.com/deploy/xid-errors/index.html)。
- **定位**：回溯 `dmesg` 发现 `9` 小时前该卡曾报已遏制 ECC（`Xid 94`）与待重映射登记（`Xid 63`，`Pending: Yes`）；虽然驱动当时已通过 `Dynamic Page Offlining` 屏蔽了首个坏页，但因未配置维护窗自动排空重置，持续退化的同一 HBM 子通道随后在共享 L2 Tag/MMU 通路发生不可遏制 ECC 错误，直接触发 `Xid 95`（`Uncontained: LTC TAG, RST: Yes`）锁死整卡，且值班脚本因未先停掉占用 `/dev/nvidia1` 句柄的监控进程导致首次 `nvidia-smi -r` 失败。
- **处置**：排空跑 `nvidia-smi -r -i 1` 完成备用行接管（恢复 `Pending: No`），将多租户推理池全面切为硬件 `MIG`（最多 `7` 实例硬隔离），并上线 `ROW_REMAP_PENDING > 0` 自动排空热重置规则。

---

## 第 6 章 · Runbook：GPU 节点准入烤机、Xid 分级处置、慢卡降频与 SDC 巡检清单

节点上架验收、大作业准入、突发 `Xid` 止损与慢卡/`NaN` 排障时，按以下 13 项量化清单逐一核验：

- [ ] **1. 准入与返修深度脉冲烤机核查**：执行 `dcgmi diag -r 3`（常规准入，Hopper `4` 卡 `< 10` 分钟、`8` 卡 `< 35` 分钟）或 `dcgmi diag -r 4`（返修含 `pulse_test`）；全项须 `100% Pass`，任一 `Fail` 严禁入池。
- [ ] **2. K8s 1.32+ `DRA` 同 Switch 拓扑绑定核查**：执行 `kubectl get resourceslices,resourceclaims -A` 配合 `nvidia-smi topo -m`；确认同容器分配的 GPU 与 `400G` RNIC 满足 `PIX` 同 Switch 直通（严禁跨路 `SYS`）。
- [ ] **3. 多租户节点硬件 `MIG` 隔离核查**：执行 `nvidia-smi -q | grep -A 3 "MIG Mode"` 与 `nvidia-smi -L`；多租户推理池须为 `Enabled`（单卡最多 `7` 个物理实例），禁跑零显存隔离的 `Time-Slicing`。
- [ ] **4. 内核 `NVRM: Xid` 实时分流核查**：执行 `sudo dmesg -T | grep "NVRM: Xid"`；仅报 `Xid 13 / 31 / 43` 优先排查算子越界，`Xid 63 / 94` 属已遏制/待择机重置事件，命中 `Xid 48 / 64 / 74 / 79 / 95 / 119 / 120` 秒级 `kubectl cordon`。
- [ ] **5. HBM3 `Row Remapper` `Pending` 与 `Failure` 核查**：执行 `nvidia-smi -q -d ROW_REMAPPER`；见 `Pending : Yes` 须在维护窗排空句柄执行 `sudo nvidia-smi -r` 恢复 `No`；见 `Remapping Failure Occurred : Yes`（`Xid 64`）或 `None > 0` 恶化直转 RMA。
- [ ] **6. 双比特不可纠正 ECC（DBE）核查**：执行 `nvidia-smi -q -d ECC | grep -A 5 "Aggregate Uncorrectable"`；单日新增 `>= 1` 或伴随 `Xid 95` 时，排空整机重置并跑通 `dcgmi diag -r 2` 方可解封。
- [ ] **7. PCIe 掉卡（`Xid 79`）与限次冷重启核查**：报 `GPU is lost` 时执行 `lspci -s <BDF> -xxx | head -n 4`；全返 `0xFF` 则调 BMC 执行 `24 h` 限 `1 次` `ipmitool chassis power cycle`，二次复现直转硬件检修。
- [ ] **8. GSP 固件超时与 NVML `D` 状态挂死核查**：报 `Xid 119 / 120` 或探针超时时，执行 `ps -eo pid,stat,comm | awk '$2 ~ /D/'`；确认挂死后排空冷重启并对齐升级 GSP 固件与驱动。
- [ ] **9. 满载核心频率与热/功耗节流位图（慢卡）核查**：比对 `DCGM_FI_DEV_SM_CLOCK` 与 `nvidia-smi -q -d PERFORMANCE,TEMPERATURE,CLOCK`；满载频率 `< 1320 MHz`（乃至 `900 MHz`）且 `Thermal / HW / Power Brake Slowdown` 为 `Active` 时，摘除检修液冷、硅脂或机柜 PSU。
- [ ] **10. 机内 NVLink 链路与 CRC 误码核查**：执行 `nvidia-smi nvlink -s` 与 `-e`；`18` 条链路须全激活且运行期 CRC 增量为 `0`，报 `Xid 74` 或机内带宽跌离 `370–410 GB/s` 基线则排查 NVSwitch 与模组。
- [ ] **11. 调度间歇 `5 分钟` 黄金确定性 GEMM（SDC）核查**：在训练 Prologue/Epilogue 并发跑满 `8` 卡 `5 分钟` 多精度脉冲矩阵乘比对 `SHA-256`；任何 `1 bit` 失配立即打 `sdc-suspect:NoExecute` 永久污点送修。
- [ ] **12. `AllReduce` 前分 Rank 梯度范数哨兵核查**：确认训练框架在跨机同步前校验本地 `Grad Norm`（出现 `NaN/Inf` 或偏离同组中位数 `> 10x` 即刻告警定位源头卡），阻断毒化梯度扩散。
- [ ] **13. 硬件 RMA 黑盒日志包归档核查**：转入硬件维修断电前，必须自动跑完 `sudo nvidia-bug-report.sh` 留存 InfoROM、`dmesg` 与 BMC SEL 传感器快照供返厂根因分析。

---

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：对照主机 CPU MCE/EDAC 机器检查异常与内存页软下线机制。
- 📎 [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：理解 `Topology Manager` 事后准入局限，衔接 K8s 1.32+ `DRA` 中心拓扑求解。
- 📎 [SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md)：对比 CPU RDT 缓存带宽隔离与 GPU 硬件 `MIG` 物理分区。
- 📎 [SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)：补齐机内 PCIe Switch `PIX/SYS` 路径、GSP 守护进程与 CUDA MPS 连坐细节。
- 📎 [SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md)：衔接 `MTBF 3.09 h` 与 SDC 回滚所需的异步秒级快照工程。
- 📎 [SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)：汇总全书从内核、容器到万卡异构节点的跨层排障总表。
- 📎 [`SRE-Network`（NET-20：AI 万卡集群网络 SRE 与慢链路自愈）](https://zyaochen.github.io/sre-network/20-gpu-fabric-sre/)：覆盖 `400G/800G` 光模块闪断、PFC 死锁与通信侧慢节点隔离。
- 📎 [`从 0 开始 GPU 优化`（GPU 系列）](https://zyaochen.github.io/zero-to-gpu/)：深入 SM Warp 调度、Tensor Core 核函数与集合通信算子流水线。
- 📎 [CTL-18｜GPU 功耗墙与热降频](https://zyaochen.github.io/sre-control/18-gpu-power-thermal-throttling/)（SRE-Control）：功耗墙与热降频在同步训练中的慢节点放大
- 📎 [FAC-18｜GPU 机群硬件故障统计](https://zyaochen.github.io/sre-facility/18-gpu-fleet-hardware-failures/)（SRE-Facility）：公开训练报告中的 GPU 中断来源与备机比例

## 参考文献

[1] Kubernetes SIG Node & WG Device Management. KEP-4381: Dynamic Resource Allocation (DRA) with Structured Parameters (Kubernetes Enhancement Proposals, 2024) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/4381-dra-structured-parameters](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/4381-dra-structured-parameters)

[2] Kubernetes Documentation. Dynamic Resource Allocation (Kubernetes Documentation) [https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/)

[3] Kubernetes Documentation. Device Plugins (Kubernetes Documentation) [https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/)

[4] CNCF TAG Runtime. Container Device Interface (CDI) (GitHub Repository) [https://github.com/cncf-tags/container-device-interface](https://github.com/cncf-tags/container-device-interface)

[5] Kubernetes SIGs. DRA Driver for NVIDIA GPUs (`dra-driver-nvidia-gpu`) (GitHub Repository) [https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu)

[6] NVIDIA Corporation. NVIDIA GPU Operator Documentation (NVIDIA Cloud Native Documentation) [https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)

[7] NVIDIA Corporation. Time-Slicing GPUs in Kubernetes (NVIDIA GPU Operator Documentation) [https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html)

[8] Project HAMi Contributors. HAMi: Heterogeneous AI Computing Virtualization Middleware (CNCF Incubating Project, GitHub Repository) [https://github.com/Project-HAMi/HAMi](https://github.com/Project-HAMi/HAMi)

[9] NVIDIA Corporation. NVIDIA Multi-Instance GPU User Guide (NVIDIA Data Center Documentation) [https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)

[10] Aaron Grattafiori, Abhimanyu Dubey et al. (AI @ Meta). The Llama 3 Herd of Models (arXiv:2407.21783, 2024) [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[11] NVIDIA Corporation. NVIDIA GPU Memory Error Management (CUDA Deployment Documentation) [https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)

[12] NVIDIA Corporation. XID Errors (CUDA Deployment Documentation) [https://docs.nvidia.com/deploy/xid-errors/index.html](https://docs.nvidia.com/deploy/xid-errors/index.html)

[13] Michael Andersch et al. (NVIDIA). NVIDIA Hopper Architecture In-Depth (NVIDIA Technical Blog, 2022) [https://developer.nvidia.com/blog/nvidia-hopper-architecture-in-depth/](https://developer.nvidia.com/blog/nvidia-hopper-architecture-in-depth/)

[14] NVIDIA Corporation. Dynamic Page Retirement for Turing and Earlier GPUs (CUDA Deployment Documentation) [https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html](https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html)

[15] NVIDIA Corporation. NVIDIA DCGM Documentation (User Guide) [https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html)

[16] NVIDIA Corporation. NVIDIA DCGM Exporter (`dcgm-exporter`) (GitHub Repository) [https://github.com/NVIDIA/dcgm-exporter](https://github.com/NVIDIA/dcgm-exporter)

[17] Apostolos Kokolis et al. (Meta). Revisiting Reliability in Large-Scale Machine Learning Research Clusters (arXiv:2410.21680, 2024) [https://arxiv.org/abs/2410.21680](https://arxiv.org/abs/2410.21680)

[18] Harish Dattatraya Dixit et al. (Meta). Silent Data Corruptions at Scale (arXiv:2102.11245, 2021) [https://arxiv.org/abs/2102.11245](https://arxiv.org/abs/2102.11245)

[19] Peter H. Hochschild et al. (Google). Cores That Don't Count (ACM Workshop on Hot Topics in Operating Systems, HotOS, 2021) [https://doi.org/10.1145/3458336.3465297](https://doi.org/10.1145/3458336.3465297)

[20] Ziheng Jiang et al. MegaScale: Scaling Large Language Model Training to More Than 10,000 GPUs (USENIX NSDI, 2024) [https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)

[21] Kubernetes SIG Node. Node Problem Detector (`node-problem-detector`) (GitHub Repository) [https://github.com/kubernetes/node-problem-detector](https://github.com/kubernetes/node-problem-detector)

[22] NVIDIA Corporation. NVIDIA Resiliency Extension (`nvidia-resiliency-ext`) (GitHub Repository) [https://github.com/NVIDIA/nvidia-resiliency-ext](https://github.com/NVIDIA/nvidia-resiliency-ext)

---

上一篇：[SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md) · [目录](./README.md) · 下一篇：[SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)
