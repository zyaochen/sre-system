# SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存

> **一句话**：把 `8` 卡 HGX 服务器或 `GB200 NVL72` 超节点当成插满加速卡的普通主机运维，必撞四道系统高墙——误开 PCIe ACS 或跨 Socket 错配让同子树 `PIX` 直通退化为绕经根复合体乃至 `SYS` 跨 UPI 慢路径使 GPUDirect RDMA 吞吐暴跌 `60%`、漏启 `nvidia-persistenced` 与 `nvidia-fabricmanager` 让 `8` 卡冷启动白白卡死 `20 秒` 甚至报 `Error 802` 瘫痪、单机 `8` 卡各开 `8` 个 DataLoader 子进程预取 `512 MiB` 锁页缓冲静默钉死 `32.00 GiB` 不可回收物理页诱发宿主机 OOM，以及超卖 CUDA Unified Memory 触发跨总线换页乒乓把有效吞吐拖垮至 `<5 GB/s`。
>
> 🎯 **这篇文档解决什么问题**：线上排障常遇到四类反常识现场——「`8 × H100` 配齐 `8 × 400G` 网卡，跨机 AllReduce 只有标称吞吐的 `40%`，CPU UPI 却意外跑满」、「Serverless 推理容器首次 `cudaInit()` 硬卡 `2–5 s/卡`，或多机训练秒崩报 `CUDA_ERROR_SYSTEM_NOT_READY`」、「`512 GiB` 宿主机在 GPU 显存仅用 `60%` 时触发 Linux OOM Killer 强杀训练主进程」、「单卡开 CUDA MPS 提了吞吐，某路请求偶发越界访存却把同卡其余健康进程全员连坐打挂」。本篇不重讲 GEMM 与算子核函数（见 [`从 0 开始 GPU 优化` GPU-01/11/13/27](https://zyaochen.github.io/zero-to-gpu/)），也不重讲跨机 RoCEv2/IB 拥塞控制（见 [`SRE-Network` NET-18/19](https://zyaochen.github.io/sre-network/18-ai-collective-traffic/)），专注拆解 AI 节点内部的 PCIe/NUMA/NVLink 拓扑、内核驱动栈、锁页内存风暴、UVM 换页与多进程上下文隔离。
>
> 使用方式：第 1 章剖析 `8` 卡 HGX 对称双轨拓扑、`nvidia-smi topo -m` 判读、PCIe ACS 绕行与 `GH200 / GB200 NVL72` 的 `NVLink-C2C` 统一 NUMA 拓扑；第 2 章穿透 `nvidia.ko`、GSP 固件、`nvidia-persistenced` 与 `nvidia-fabricmanager` 守护链路；第 3 章推演 Pageable 跳板缓冲与 Pinned 锁页 DMA 带宽差异及 `pin_memory=True` 叠加 Fork CoW 的 OOM 算术；第 4 章拆解 `nvidia-uvm.ko` 缺页迁移、Resizable BAR1 `80 GiB` 映射及 MPS / MIG 隔离权衡；第 5 章复盘三起公开故障。线上止损可直翻第 6 章执行 12 项量化 Runbook。文中数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **8 卡 HGX 节点按「PCIe Switch 子树」严格配对，开启 ACS 或跨 Socket 错配会使 GPUDirect P2P 吞吐暴跌 `60%`**。标准 `DGX / HGX H100` 在双路 CPU 下挂载 `4` 颗 PCIe Gen5 Switch，每颗下行配对 `2 × GPU + 2 × 400G RNIC + 本地 NVMe` [[1]](https://resources.nvidia.com/en-us-dgx-systems/dgx-h100-system-architecture-white-paper)。同 Switch 内 `PIX` 直通单向理论带宽 `63.015 GB/s`（实测 `55–58 GB/s`）；若 BIOS 置位 **PCIe ACS** 转发拦截，报文被迫绕回 CPU 根复合体（`PHB`，掉至 `28–36 GB/s`），叠加跨路横穿 UPI（`SYS` 路径）则跌至 `15–22 GB/s` [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html) [[21]](https://doi.org/10.1145/3651890.3672233)。而 `GH200` 与 `GB200 NVL72` 借双向 `900 GB/s`（单向 `450 GB/s`）的 `NVLink-C2C` 实现 CPU-GPU 硬件缓存一致，并用 NVLink 5（单卡双向 `1800 GB/s`）将整柜 `72` 颗 B200 编织为单一显存域 [[3]](https://resources.nvidia.com/en-us-blackwell-architecture) [[4]](https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip)。
- **驱动默认在设备无引用时拆除硬件状态，漏跑 `nvidia-persistenced` 或 `nvidia-fabricmanager` 会导致 `20 秒` 冻结或 `Error 802` 瘫痪**。开源内核模块 `nvidia.ko` 配合板载 RISC-V **GSP** 固件管理 `/dev/nvidia0..7` [[8]](https://github.com/NVIDIA/open-gpu-kernel-modules)。未运行 `nvidia-persistenced` 时，进程退出归零引用计数会触发固件卸载，下次 `cudaInit()` 单卡重载耗时 `2–5 s`，`8` 卡串行阻塞达 `20 秒`（常驻守护后降至 `<50 ms`）[[9]](https://docs.nvidia.com/deploy/driver-persistence/index.html)。NVSwitch 机型若 `nvidia-fabricmanager` 未就绪或版本失配，全机将拒接任务并报 `CUDA_ERROR_SYSTEM_NOT_READY`（`Error 802`）[[10]](https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html)。
- **`pin_memory=True` 跑满 `55–63.015 GB/s` 带宽，但多 Worker 锁页缓冲叠加 Fork CoW 是宿主机 OOM 的头号推手**。普通可分页内存（Pageable）做异步拷贝须由 CPU 先拷入驱动跳板缓冲（Bounce Buffer），吞吐卡在 `12–18 GB/s` [[12]](https://docs.nvidia.com/cuda/cuda-c-best-practices-guide/index.html)。改用锁页内存（Pinned）移入内核 `Unevictable LRU` 后虽无损释放 DMA [[13]](https://docs.kernel.org/mm/unevictable-lru.html)，但按 `tools/arith.py pinned 8 512 8` 复算：`8` 卡各开 `8` 个 Worker、每通道驻留 `512 MiB` 锁页缓冲即锁死 `32.00 GiB` 物理 RAM（`num_workers=16` 时达 `64.00 GiB`），叠加 Python `list` 引用计数写时复制分裂 [[15]](https://github.com/pytorch/pytorch/issues/13246)，极易挤爆宿主机内存。
- **UVM 超卖乒乓使吞吐跌破 `5 GB/s`，`BAR1` 默认 `256 MiB` 阻断大张量直通，CUDA MPS 提吞吐伴随全卡连坐风险**。`nvidia-uvm.ko` 按 `2 MiB` 块响应缺页中断（批处理开销 `20–50 μs`），CPU/GPU 交替改写同块会引发双向换页抖动 [[16]](https://doi.org/10.1109/IISWC53511.2021.00023)。BIOS 漏开 `Resizable BAR` 会使 `BAR1` 困在 `256 MiB` 而无法映射 `80 GiB` HBM [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)。单卡共享时，CUDA MPS 虽消除默认轮转 `100–300 μs` 切换气泡（最多 `48` 客户端），但任一进程非法访存会连坐打崩全卡兄弟进程；多租户强隔离须用硬件 **MIG（最多 `7` 实例）** [[18]](https://docs.nvidia.com/deploy/mps/index.html) [[19]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)。

本篇将全书四个维度锚定至 AI 节点：**执行与调度**审视 GSP 冷启动阻塞、UVM 底半部中断与 MPS/Time-Slicing 切换气泡；**地址与容量**贯通 `BAR1` 孔径、`Unevictable` 锁页水线、Fork CoW、UVM 页表与 `NVLink-C2C` NUMA 节点；**持久化与吞吐**量化 `PIX / PHB / SYS` 折损、跳板拷贝与 NVLink 4/5 带宽；**隔离与护栏**界定 ACS 开关、`RLIMIT_MEMLOCK` 与 MPS/MIG 故障边界。文中内存容量用二进制 `KiB / MiB / GiB / TiB`，总线吞吐用十进制 `GB/s`（$`10^9\text{ B/s}`$）。

![机内拓扑、内核驱动与锁页缓冲共同决定 AI 节点有效吞吐](assets/18-ai-node-architecture/fig-01.svg)

| 章节 | 回答的线上问题 | 核心硬件与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · HGX/NVL72 机内拓扑 | 配齐 `400G` 网卡为何仍掉速 `60%`？`SYS` 亏在哪？ | PCIe Switch 双轨树、NVSwitch 3/4、ACS、`NVLink-C2C` | `nvidia-smi topo -m`、`lspci -vvv` |
| 第 2 章 · Linux GPU 内核驱动栈 | 推理首请求为何卡 `20 秒`？训练为何报 `Error 802`？ | `nvidia.ko`、GSP、`persistenced`、`fabricmanager`、`peermem` | `systemctl status`、`ls -l /dev/nvidia*` |
| 第 3 章 · 锁页内存风暴与 CoW | 显存未满宿主机为何 OOM？`pin_memory` 锁了多少页？ | Bounce Buffer、`mlock`/`Unevictable`、`RLIMIT_MEMLOCK`、CoW | `grep Mlocked /proc/meminfo`、`ulimit -l` |
| 第 4 章 · UVM、BAR1 与 MPS/MIG | 超卖显存为何慢十倍？`BAR1` 仅 `256 MiB` 有何后果？ | `nvidia-uvm` Replay、Resizable BAR、MPS 连坐、硬件 MIG | `nvidia-smi -q`、`nvidia-cuda-mps-control` |
| 第 5–6 章 · 事故复盘与 Runbook | 掉速、初始化挂死或宿主 OOM 如何十分钟内定界止损？ | 三路排障决策树 + 12 项量化核查清单 | `nvidia-smi` + `lspci` + `/proc/meminfo` |

---

## 第 1 章 · 从 8 卡 HGX 服务器到 GB200 NVL72 超节点的机内系统拓扑

通用服务器外设全部向 CPU 根复合体汇聚（见 [SYS-06](./06-numa-pcie-iommu.md)），而 AI 训练节点的数据重心在「GPU↔GPU」与「GPU↔RNIC / NVMe」。单颗 H100 SXM5 显存带宽 `3.35 TB/s`、NVLink 4 双向带宽 `900 GB/s`，单条 PCIe Gen5 `x16` 单向理论带宽仅 `63.015 GB/s`（双向 `126.031 GB/s`）[[2]](https://resources.nvidia.com/en-us-tensor-core) [[5]](https://pcisig.com/specifications/pciexpress/)。逾十倍的速率代差，决定了机箱内必须分离出「NVSwitch 高速计算平面」与「PCIe Switch 对称 I/O 平面」。

### 1.1 经典 8 卡 HGX 对称平衡拓扑：CPU + PCIe Switch + NVSwitch

主力训练机型 `DGX H100`（及同构 `HGX H100 8-GPU`）严格采用 **1:1 轨道对齐（Rail-Aligned）对称架构** [[1]](https://resources.nvidia.com/en-us-dgx-systems/dgx-h100-system-architecture-white-paper) [[20]](https://arxiv.org/abs/2407.21783)：

1. **双路宿主 CPU 平面**：`2` 颗 x86 处理器各挂本地 DDR5 内存，经 UPI / xGMI 互联；`Socket 0`（`Node 0`）管辖 `GPU 0–3`，`Socket 1`（`Node 1`）管辖 `GPU 4–7`。
2. **四颗 PCIe Gen5 Switch 对称子树**：每颗 CPU 引出 PCIe Gen5 通道下挂 `2` 颗 PCIe Switch（全机 `4` 颗，如 Broadcom PEX89000）。每颗 Switch 下行固定配对 **`2 × SXM GPU + 2 × 400G ConnectX-7 RNIC + 本地缓存 NVMe`** [[1]](https://resources.nvidia.com/en-us-dgx-systems/dgx-h100-system-architecture-white-paper)。`GPU 0` 与专属 `400G RNIC 0`、`本地 NVMe 0` 同处一颗 Switch 下，跨机 GPUDirect RDMA 与本地 GPUDirect Storage（见 [SYS-19](./19-ai-storage-checkpoint.md)）直接在 Switch 芯片内横向闭环，零字节触碰宿主 CPU 与主存。
3. **无阻塞 NVSwitch 全互联平面**：H100 SXM5 每卡引出 `18` 条 NVLink 4 通道（单条双向 `50 GB/s`），接入底板 **`4` 颗第 3 代 NVSwitch 芯片**，实现 `8` 卡全互联，单卡单向 `450 GB/s`、双向 **`900 GB/s`** [[2]](https://resources.nvidia.com/en-us-tensor-core)。演进至 Blackwell `HGX B200` 时，`18` 条 NVLink 5 单条双向翻倍至 `100 GB/s`（经第 4 代 NVSwitch），单卡双向聚合带宽跃升至 **`1800 GB/s`**（单向 `900 GB/s`）[[3]](https://resources.nvidia.com/en-us-blackwell-architecture)。

![开启 PCIe ACS 或跨 Socket 错配使 P2P 吞吐暴跌 60%](assets/18-ai-node-architecture/fig-02.svg)

### 1.2 读懂 `nvidia-smi topo -m`：从 `PIX` 直通到 `SYS` 灾难路径

节点上架验收的首条命令是 `nvidia-smi topo -m`，健康 `8 × H100 + 8 × 400G RNIC` 拓扑矩阵如下：

```bash
$ nvidia-smi topo -m
        GPU0  GPU1  GPU2  GPU3  GPU4  GPU5  GPU6  GPU7  NIC0  NIC1  NIC2  NIC3  NIC4  NIC5  NIC6  NIC7  NUMA Affinity
GPU0     X    NV18  NV18  NV18  NV18  NV18  NV18  NV18  PIX   PIX   PXB   PXB   SYS   SYS   SYS   SYS   0
GPU1    NV18   X    NV18  NV18  NV18  NV18  NV18  NV18  PIX   PIX   PXB   PXB   SYS   SYS   SYS   SYS   0
GPU2    NV18  NV18   X    NV18  NV18  NV18  NV18  NV18  PXB   PXB   PIX   PIX   SYS   SYS   SYS   SYS   0
GPU4    NV18  NV18  NV18  NV18   X    NV18  NV18  NV18  SYS   SYS   SYS   SYS   PIX   PIX   PXB   PXB   1
```

各拓扑代号直接决定 P2P 物理路径与有效吞吐 [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)：

- **`NV#`（如 `NV18`）**：经 `#` 条 NVLink 互联。H100 `NV18` 理论单向 `450 GB/s` / 双向 `900 GB/s`（实测有效吞吐 `370–410 GB/s`，延迟 `0.4–0.6 μs`）；B200 `NV18` 理论单向 `900 GB/s` / 双向 `1800 GB/s`（实测 `780–830 GB/s`，延迟 `0.3–0.5 μs`）。
- **`PIX`（单颗 PCIe Switch）**：同颗 Switch 下行端口间横向直转（如 `GPU0↔NIC0`）。延迟 `0.8–1.2 μs`，Gen5 `x16` 实测单向吞吐 **`55–58 GB/s`**，无损喂饱单张 `400G`（`50.0 GB/s`）网卡。
- **`PXB`（多级 PCIe 桥）**：跨越级联 PCIe Switch，但未进入宿主 CPU 根复合体。
- **`PHB`（CPU Root Complex）**：同颗 CPU 下跨根端口转发。受 x86 根复合体对 P2P TLP 小包切分与内部网格仲裁限制 [[21]](https://doi.org/10.1145/3651890.3672233)，纵使两端皆为 `63.015 GB/s` 的 Gen5 `x16`，绕经 RC 后实测吞吐骤降至 **`28–36 GB/s`**，延迟 `1.5–2.2 μs`。
- **`SYS`（跨 Socket UPI / Infinity Fabric）**：**机内头号灾难路径**。设备分属 `Socket 0/1`（如 `GPU0` 误绑 `GPU 4–7` 侧的 `NIC4`），报文被迫横穿「`Switch → Socket 0 RC → UPI 总线 → Socket 1 RC → 对端 Switch`」，延迟涨至 `2.5–4.0 μs`，与 CPU 访存争抢 UPI 带宽，实测吞吐崩塌至 **`15–22 GB/s`**。

![NVLink 5 达 1800 GB/s，跨路 SYS 实测跌至 15–22 GB/s](assets/18-ai-node-architecture/fig-03.svg)

### 1.3 PCIe ACS（Access Control Services）绕行陷阱与热修

即便 `nvidia-smi topo -m` 显示物理连接为 `PIX`，线上仍常遇到 `ib_write_bw --use_cuda=0` 带宽从 `48 GB/s` 暴跌至 `19–24 GB/s`（降幅 `60%`）的故障 [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html) [[21]](https://doi.org/10.1145/3651890.3672233)，真凶在于 **PCIe ACS（访问控制服务）**。

虚拟化规范为防止直通设备绕过宿主机 IOMMU 互相发起越权 DMA，定义了 `ACSCtl` 控制寄存器 [[5]](https://pcisig.com/specifications/pciexpress/)。一旦主板 BIOS 开启虚拟化保护且置位了 PCIe Switch 下行端口的 **`UpstreamFwd+`（上行转发）** 与 **`ReqRedir+ / CmpltRedir+`（重定向）**，`400G RNIC 0` 发往同子树 `GPU 0/1` 的 TLP 将被 Switch **禁止横向直转**，强行推向上游 `Socket 0 RC` 经 IOMMU 校验后再原路折返！这不仅退化为 `PHB` 慢路径，还使 Switch 上行端口带宽双倍耗尽。用 `lspci` 即可一键验明正身并动态清零：

```bash
# 检查 PCIe Switch 端口 ACSCtl 状态（裸金属 AI 节点严禁出现 SrcValid+ / UpstreamFwd+）
$ sudo lspci -vvv | grep -E "^[0-9a-f]{2}:|ACSCtl:"
16:00.0 PCI bridge: Broadcom / LSI PEX89104 PCIe Gen 5 Switch (rev b0)
        ACSCtl: SrcValid+ TransBlk- ReqRedir+ CmpltRedir+ UpstreamFwd+ EgressCtrl- DirectTrans-

# 线上免重启救火：按 Switch 设备 ID 清除 ACS 拦截位（治本须在 BIOS 关闭 ACS 并配 iommu.passthrough=1）
$ for bdf in $(lspci -d 1000:c030 | awk '{print $1}'); do
    sudo setpci -v -s "$bdf" ECAP_ACS+0x6.w=0000
  done
```

### 1.4 Grace Hopper（GH200）与 GB200 NVL72：NVLink-C2C 与统一 NUMA

面对万亿模型激活值卸载与百 `GiB` 级 `KV Cache` 换入换出（见 [`GPU-26`](https://zyaochen.github.io/zero-to-gpu/26-cxl/)），`63.015 GB/s` 的 PCIe Gen5 仍显局促。`Grace Hopper（GH200）` 与 `Grace Blackwell（GB200）` 移除了 CPU↔GPU 间的 PCIe 根桥，改用 **NVLink-C2C** 芯片级一致性互联 [[3]](https://resources.nvidia.com/en-us-blackwell-architecture) [[4]](https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip)：

1. **`900 GB/s` 硬件一致性链路**：Grace Arm CPU 与 Hopper/Blackwell GPU 间提供单向 **`450 GB/s`**、双向 **`900 GB/s`** 带宽（实测有效吞吐 **`400–430 GB/s`**，访问延迟 **`0.15–0.25 μs`**）。
2. **统一系统页表与 `CPU-less` HBM NUMA 节点**：借硬件 **ATS（地址翻译服务）**，CPU 与 GPU 共享同一套 Linux 页表。`numactl -H` 将 Grace 本地 `480 GiB` LPDDR5X 显示为 `Node 0`，而将 GPU 的 HBM3/HBM3e 显存直接暴露为独立的 **`CPU-less` NUMA 节点（`Node 1..N`）** [[4]](https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip) [[7]](https://docs.kernel.org/mm/hmm.html)——SM 核函数无需 `cudaHostAlloc` 锁页即可按缓存行线速直读宿主 `malloc` 内存，空闲 HBM 亦可反向借给宿主进程。
3. **GB200 NVL72 机柜超节点**：单柜整合 `18` 台计算托盘（`36` 颗 Grace + **`72` 颗 B200**）与 `9` 台 NVLink Switch 托盘，经背部逾 `5,000` 根无源铜缆构建总带宽 `130 TB/s`、`13.5 TiB` 统一显存池 [[3]](https://resources.nvidia.com/en-us-blackwell-architecture)，将跨机张量/专家并行收敛入亚微秒铜缆域，同时也将跨托盘铜缆与 **IMEX** 守护进程变成了机柜级紧耦合故障域。

---

## 第 2 章 · Linux GPU 软件与内核驱动栈全景：从 `nvidia.ko` 到守护进程暗礁

GPU 在 Linux 内核中不归 CFS/EEVDF 调度器（见 [SYS-02](./02-process-scheduler.md)）直管，而是以字符设备形态挂载于总线。一行 `tensor.cuda()` 需依次穿过用户态库、字符设备 `ioctl`、内核模块与板载固件。

### 2.1 开源内核模块家族、GSP 固件卸载与 `/dev/nvidia*`

自 R560+ 成为数据中心默认形态的 **NVIDIA Open GPU Kernel Modules** 由四部分协同运作 [[8]](https://github.com/NVIDIA/open-gpu-kernel-modules)：

1. **`nvidia.ko` + 板载 RISC-V GSP 固件**：现代 GPU 将原先上百万行闭源内核资源管理逻辑（时钟、热控、ECC、硬件通道分配）下沉至芯片内的 **GSP（GPU System Processor）** 固件 [[8]](https://github.com/NVIDIA/open-gpu-kernel-modules) [[9]](https://docs.nvidia.com/deploy/driver-persistence/index.html)，主机侧开源 `nvidia.ko` 仅保留精简的 PCIe 探测、DMA 锁页映射与中断胶水层，通过显存环形 RPC 队列与 GSP 异步通信。
2. **`nvidia-uvm.ko`**：注册 `/dev/nvidia-uvm`，管理统一虚拟地址空间（UVA）、GPU 页表及缺页中断底半部线程。定制镜像若漏载该模块或未执行 `nvidia-modprobe -u` 创建设备节点，容器初始化即报 `cudaErrorUnknown (999)`。
3. **`nvidia-peermem.ko`**：无头计算卡不加载显示模块 `nvidia-modeset.ko`，但**必须加载 `nvidia-peermem.ko`** [[11]](https://docs.nvidia.com/networking/display/mlnxofedv24010331/gpudirect+rdma)。它向 `ib_core` 注册对等内存回调，使 RDMA 网卡 `ibv_reg_mr` 能调用 `nvidia_p2p_get_pages()` 直接抓取 GPU `BAR1` 物理地址；一旦缺失，NCCL 会静默关闭 GPUDirect RDMA 退回主机内存拷贝。
4. **设备节点与用户态双层库**：驱动暴露 `/dev/nvidiactl`、`/dev/nvidia0`..`/dev/nvidia7`（`/dev/nvidia0..7`）与 `/dev/nvidia-uvm`。容器内的运行时库 `libcudart.so` 向下调用宿主机注入的驱动库 `libcuda.so.1`，经私有 `ioctl` 陷入内核。

```bash
# 核验训练节点核心驱动模块与字符设备节点完整性
$ lsmod | grep -E "^nvidia"
nvidia_peermem         16384  0
nvidia_uvm           1814528  8
nvidia              10633216  345 nvidia_uvm,nvidia_peermem
```

### 2.2 `nvidia-persistenced`：消灭 `8` 卡冷启动卡死 `20 秒` 的元凶

空闲 `8 × H100` 宿主机拉起推理容器首次执行 `cudaInit()` 时硬卡 `16–20 秒`，根源在于内核字符设备的无状态引用计数规则 [[9]](https://docs.nvidia.com/deploy/driver-persistence/index.html)：当全机没有任何进程持有 `/dev/nvidia0` 文件描述符（`refcount == 0`）时，最后一个进程 `close()` 退出会触发 `nvidia.ko` **彻底拆除硬件运行时状态**——卸载板载 GSP 固件并释放 `BAR1` 映射。

当下一个 Serverless 容器启动并枚举初始化全机 `8` 张卡时，驱动被迫逐卡重传数十 `MiB` GSP 固件、等待 RISC-V 自举并扫描初始化 `80 GiB` HBM ECC 表；单卡耗时高达 **`2–5 s`**，`8` 卡串行累加直接阻塞主线程 **`20 秒`**（`20 s`）！

![漏跑 persistenced 使 8 卡冷启动白白卡死 20 秒](assets/18-ai-node-architecture/fig-04.svg)

旧版内核态锁计数的 `nvidia-smi -pm 1` 已废弃，标准解法是由 `systemd` 常驻运行用户态守护进程 **`nvidia-persistenced`**（内存占用 `<5 MiB`，零显存开销）：它在后台长持 `/dev/nvidia0..7` 句柄令引用计数恒 `>= 1`，使新任务 `cudaInit` 跳过重初始化，冷启动回落至 **`<50 ms`** [[9]](https://docs.nvidia.com/deploy/driver-persistence/index.html)：

```bash
$ sudo systemctl enable --now nvidia-persistenced
$ nvidia-smi --query-gpu=index,persistence_mode --format=csv,noheader
0, Enabled
```

### 2.3 `nvidia-fabricmanager`：NVSwitch 路由配置与 `Error 802` 瘫痪

在搭载 NVSwitch 芯片的 `HGX A100 / H100 / B200` 节点上，`8` 颗 GPU 与 `4` 颗 NVSwitch 构成百余条 SerDes 通道的片间交换网 [[2]](https://resources.nvidia.com/en-us-tensor-core)。为防止路由未就绪时跨卡访存触发总线挂死（Xid 79，见 [SYS-20](./20-gpu-cluster-sre.md)），`nvidia.ko` 在上电时将全机 GPU 锁在 `Unready` 门禁下，必须等待 **`nvidia-fabricmanager`** 守护进程探测全链路状态并将单播/多播（NVLS Sharp）路由表灌入全部 NVSwitch 后才放行 [[10]](https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html)。

只要服务漏启、NVLink 物理断链，或 `nvidia-fabricmanager` 与 `nvidia.ko` 小版本号存在任何不一致（如 `550.54.15` 对 `550.90.07`），所有 CUDA 进程启动瞬间均会报错瘫痪：
`RuntimeError: CUDA error: system not yet initialized`（底层即 **`CUDA_ERROR_SYSTEM_NOT_READY`，`Error 802`**）。而在 `GB200 NVL72` 机柜中，跨节点显存句柄交换还依赖各托盘常驻 **`nvidia-imex`** 守护进程完成分区鉴权 [[3]](https://resources.nvidia.com/en-us-blackwell-architecture)。

---

## 第 3 章 · Host-Device 内存搬运与 PyTorch `pin_memory=True` 锁页内存风暴

模型计算之余，从宿主内存（Host RAM）向显存灌入多模态样本的 H2D 通道既决定数据供给上限，也潜伏着把高配训练机直接打进系统级 OOM 的内存炸弹。

### 3.1 可分页内存为何卡在 `12–18 GB/s`？跳板缓冲与锁页 DMA

执行 `cudaMemcpyAsync` 的硬件单元是 GPU 独立的 **Copy Engine（DMA 引擎）** [[2]](https://resources.nvidia.com/en-us-tensor-core)。硬件 DMA 只认固定物理页帧地址，无法感知 Linux 内核缺页或换页。普通 `malloc()`（或 `pin_memory=False`）分配的**可分页内存（Pageable Memory）**（见 [SYS-03](./03-virtual-memory-oom.md)）随时可能被 `kswapd` 换出或被 `kcompactd` / AutoNUMA 搬移物理页帧。

因此对 Pageable 内存发起异步拷贝时，CUDA 驱动不敢让 DMA 直读用户缓冲，只能先由**宿主 CPU 亲自执行 `memcpy` 把数据分段拷入驱动内部的锁页跳板缓冲（Bounce Buffer）**，再触发 GPU DMA [[12]](https://docs.nvidia.com/cuda/cuda-c-best-practices-guide/index.html)。这不仅使 `cudaMemcpyAsync` 退化为阻塞 CPU 的同步调用，更将 PCIe Gen5 `x16` 下的实测吞吐死死卡在 **`12–18 GB/s`**。

改用 **`cudaHostAlloc` / `pin_memory=True` 分配锁页内存（Pinned Memory）** 后，`nvidia.ko` 调用内核 `pin_user_pages()`（等价 `mlock`）钉死物理页帧并移入不可回收的 **`Unevictable LRU` 链表** [[13]](https://docs.kernel.org/mm/unevictable-lru.html)。GPU Copy Engine 得以绕开 CPU 直读 DRAM，H2D 有效吞吐跃升至 **`55–63.015 GB/s`**（理论峰值 `63.015 GB/s`）；而在 `GH200 / GB200` 上更借 `NVLink-C2C` 系统页表直达 **`400–430 GB/s`**（单向理论 `450 GB/s`）！

![锁页内存跑满 55–63.015 GB/s，可分页拷贝卡在 12–18 GB/s](assets/18-ai-node-architecture/fig-05.svg)

### 3.2 `pin_memory=True` 锁页算术：`8` 卡训练如何钉死 `32.00 GiB` 物理页

在单机 `8` 卡 DDP/FSDP（`--nproc_per_node=8`）训练中，`8` 个主进程各自派生 `num_workers = W` 个 DataLoader 子进程，主进程内的 `pin_memory_loop` 后台线程向只增不减的缓存池 `CachingHostAllocator` 申请锁页内存承载预取 Batch [[14]](https://pytorch.org/docs/stable/data.html)。设单机卡数为 $`G`$、单卡 Worker 数为 $`W`$、每 Worker 通道在预取队列与动态尺寸分桶中平均驻留锁页缓冲 $`B_{\text{mib}}`$（`MiB`），则全机无法被内核回收的锁页总量 $`M_{\text{pinned}}`$（`GiB`）为：

$$M_{\text{pinned}} = \frac{G \times W \times B_{\text{mib}}}{1024}$$

取多模态训练典型参数 $`G = 8`$、$`W = 8`$（全机 `64` 子进程）、$`B_{\text{mib}} = 512\text{ MiB}`$，用 `tools/arith.py` 精确核算：

```bash
$ python3 tools/arith.py pinned 8 512 8
host locked (pinned) RAM 32.00 GiB
```

随单卡 `num_workers` 扩张的全机不可回收锁页阶梯依次为：`num_workers = 1`（`8` 子进程）占 **`4.00 GiB`**（`4.0 GiB`）、`num_workers = 2`（`16` 子进程）占 **`8.00 GiB`**（`8.0 GiB`）、`num_workers = 4`（`32` 子进程）占 **`16.00 GiB`**（`16.0 GiB`）、`num_workers = 8`（`64` 子进程）达 **`32.00 GiB`**（`32.0 GiB`）；一旦盲目扩至 `num_workers = 16`（`128` 子进程），仅锁页缓冲就硬生生吞掉 **`64.00 GiB`**（`64.0 GiB`）物理 RAM！

![8 卡各开 8 个 Worker 预取 512 MiB，锁死 32.00 GiB 物理页](assets/18-ai-node-architecture/fig-06.svg)

### 3.3 `RLIMIT_MEMLOCK` 配额报错与 Python Fork CoW 宿主机 OOM

巨量锁页内存落地时会按系统配额触发两类故障：

1. **配额过紧报假性 CUDA OOM**：默认非特权容器的 `ulimit -l`（`RLIMIT_MEMLOCK`）常仅为 **`64 KiB` 或 `8 MiB`**。锁页超限瞬间内核返回 `ENOMEM`，PyTorch 抛出 `CUDA error: out of memory`（此时 GPU 显存完全空闲，实为主机 `memlock` 触顶）。训练容器须显式放开 `memlock: unlimited`。
2. **放开 `unlimited` 后叠加 Python Fork CoW 引爆宿主硬 OOM**：Linux 默认以 `fork` 派生 DataLoader Worker。若主进程用原生 Python `list` / `dict` 存放千万级样本索引（如 `4 GiB`），子进程每做一次只读下标访问 `self.samples[idx]`，CPython 都会递增对象头部的 `ob_refcnt` 引用计数，**写脏 `4 KiB` 只读共享页并触发内核写时复制（CoW）页面分裂** [[15]](https://github.com/pytorch/pytorch/issues/13246)！`64` 个子进程可将 `4 GiB` 索引膨胀出逾 `200 GiB` 私有匿名页，再叠加 `32.00 GiB–64.00 GiB` 不可驱逐的 `Mlocked` 页与 `/dev/shm` 队列积压，直接抽干 `512 GiB` 宿主机内存唤醒全局 OOM Killer：

```bash
# 秒级核查全机不可回收锁页水线（Unevictable / Mlocked）与 /dev/shm 内存占用
$ grep -E "MemTotal|MemAvailable|Unevictable|Mlocked|Shmem:" /proc/meminfo
MemTotal:       527865420 kB
MemAvailable:    14208112 kB
Unevictable:     67108864 kB   # 64.00 GiB 被锁死，kswapd 无法回收
Mlocked:         67108864 kB
Shmem:           48234496 kB
```

**根治准则**：数据集索引严禁使用原生 Python `list/dict`，改用无引用计数头的 `numpy.ndarray`、Apache Arrow 或 `mmap` 列存 [[14]](https://pytorch.org/docs/stable/data.html) [[15]](https://github.com/pytorch/pytorch/issues/13246)；收敛单卡 `num_workers` 至 `4–8` 并做序列长度分桶；在 K8s 侧为容器设置 `memory.max` 与带 `sizeLimit` 的 `/dev/shm`（见 [SYS-11](./11-cgroups-v2-psi.md)、[SYS-15](./15-kubelet-qos-eviction.md)），把爆炸半径关在单 Pod 内。

---

## 第 4 章 · CUDA Unified Memory（UVM 缺页迁移）、BAR1 映射与多进程隔离开销

除显式锁页拷贝外，GPU 地址翻译与上下文调度还涉及三项核心系统机制：**`nvidia-uvm.ko` 按需缺页换页**、**向 PCIe 外设暴露整块 HBM 的 Resizable BAR1 窗口**，以及**单卡多进程共享时的 CUDA MPS 与硬件 MIG**。

### 4.1 `nvidia-uvm.ko` 缺页中断与显存超卖乒乓抖动（Thrashing）

调用 `cudaMallocManaged()`（CUDA Unified Memory）试图突破单卡 `80 GiB` HBM 容量墙时 [[8]](https://github.com/NVIDIA/open-gpu-kernel-modules) [[16]](https://doi.org/10.1109/IISWC53511.2021.00023)，底层依赖硬件可重放缺页（Replayable Page Fault）与 `nvidia-uvm.ko` 完成四步换页闭环：

1. **SM 缺页挂起**：Warp 触碰未映射地址时，GPU MMU 将异常写入显存 Fault Buffer 并挂起该 Warp，随即发 MSI-X 中断通知主机；
2. **`20–50 μs` 批处理与 `2 MiB` 块聚类**：`nvidia-uvm.ko` 内核底半部线程排干重复缺页记录，按 **`2 MiB` 虚拟地址块（VA Block）** 聚类迁移，单轮中断与锁批处理固有延迟达 **`20–50 μs`** [[16]](https://doi.org/10.1109/IISWC53511.2021.00023)；
3. **驱逐与解绑**：若 HBM 已满（显存超卖 Oversubscription），须先挑出旧块逐回宿主 DRAM，并摘除宿主 CPU PTE 刷 TLB；
4. **DMA 搬运与重放**：Copy Engine 跨 PCIe 拷入页块、更新 GPU 页表后发送 `Replay` 唤醒挂起 Warp。

![UVM 缺页超卖触发双向换页抖动，有效吞吐跌破 5 GB/s](assets/18-ai-node-architecture/fig-07.svg)

一旦工作集超卖且 CPU 与 GPU 交替读写同一 `2 MiB` 地址块，页面便在 DDR5 与 HBM 之间高频往返拉锯，触发灾难性的**双向乒乓换页抖动（Thrashing）** [[16]](https://doi.org/10.1109/IISWC53511.2021.00023)——碎片化 DMA 叠加双端刷页表，使 PCIe Gen5 有效吞吐**跌破 `5 GB/s`（`<5 GB/s`）**！传统 PCIe 节点启用 UVM 必须配合 `cudaMemPrefetchAsync()` 顺序预取与 `cudaMemAdvise`（如 `SetReadMostly` 固定只读副本）[[12]](https://docs.nvidia.com/cuda/cuda-c-best-practices-guide/index.html)；而 `GH200 / GB200` 与开启 Linux **HMM** 的硬件 ATS 平台则借 `NVLink-C2C` 直接按缓存行一致性访问系统页表，免除了整块乒乓税负 [[4]](https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip) [[7]](https://docs.kernel.org/mm/hmm.html)。

### 4.2 PCIe `BAR1` 物理孔径：为何默认 `256 MiB` 会废掉 `80 GiB` GPUDirect？

RDMA 网卡或 NVMe 控制器无法直读 GPU 内部私有地址，只能向主板 BIOS 映射到系统物理地址空间（MMIO）的 **`BAR1` 窗口**发起 P2P 读写 [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html) [[17]](https://pcisig.com/specifications)。受 32 位时代 `4 GiB` 地址兼容包袱影响，主板未开大孔径解码时默认仅给 `BAR1` 分配 **`256 MiB`**！一旦注册数百 `MiB` 的 NCCL GPUDirect RDMA 缓冲区，`nvidia-peermem` 调用 `nvidia_p2p_get_pages()` 会立即撞满 `256 MiB` 窗口报错 `-ENOMEM`，迫使通信回退主机内存拷贝。

AI 节点上架必须在 BIOS 同时开启 **`Above 4G Decoding`** 与 **`Resizable BAR`** [[17]](https://pcisig.com/specifications)。按 2 的幂次对齐规则，`80 GiB` H100 将获得 **`128 GiB`（`131072 MiB`）** 的 `BAR1` 孔径（B200 为 `256 GiB`），完整暴露整块 HBM：

```bash
# 核验 Region 1 (BAR1) 是否开启 128G/256G 大窗口（若为 size=256M 则 GPUDirect 必残废）
$ sudo lspci -vvv -s 18:00.0 | grep -E "Region 1:|Resizable BAR"
        Region 1: Memory at 200000000000 (64-bit, prefetchable) [size=128G]
        Capabilities: [bec v1] Physical Resizable BAR
$ nvidia-smi -q -i 0 | grep -A 2 "BAR1 Memory Usage"
    BAR1 Memory Usage
        Total                             : 131072 MiB
```

### 4.3 单卡多进程共享隔离：Time-Slicing 气泡、CUDA MPS 连坐与硬件 MIG

单张 H100（`80 GiB`）混跑多个轻量推理进程时，三种共享机制在吞吐与故障爆炸半径上泾渭分明 [[18]](https://docs.nvidia.com/deploy/mps/index.html) [[19]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)（K8s DRA/MIG 调度见 [SYS-20](./20-gpu-cluster-sre.md)）：

1. **默认 Time-Slicing（时间片轮转）**：各进程独享 GPU 页表（单进程崩溃零波及），但同一时刻仅单个 Context 独占全卡 SM，跨进程抢占保存恢复巨量寄存器产生 **`100–300 μs` 切换气泡**，高并发尾延迟极差。
2. **CUDA MPS（多进程服务）**：`nvidia-cuda-mps-server` 将单卡最多 **`48` 个客户端**合并进**同一个底层硬件 Context**，支持按百分比配额并发填满 SM，实现**零上下文切换气泡** [[18]](https://docs.nvidia.com/deploy/mps/index.html)。**致命代价是故障连坐（Fatal Fault Contagion）**：因共享 GPU 地址空间与错误域，任意 `1` 个客户端触发指针越界（`CUDA_ERROR_ILLEGAL_ADDRESS`）等致命异常，硬件会熔断整个共享 Context，把同卡挂载的全部兄弟进程一并打崩！MPS 仅可用于单租户内部同构推理加速，严禁跨不可信租户共享。
3. **硬件 MIG（多实例 GPU）**：从交叉开关、L2 切片、内存通道到 SM 实施物理硬分区，单卡最多切出 **`7` 个独立物理实例**（如 `7 × 1g.10gb`）[[19]](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)，彻底杜绝带宽争抢（对比 CPU RDT 见 [SYS-16](./16-colocation-isolation.md)）并实现硬件级错误隔离零连坐，是多租户混部唯一安全正解。

![CUDA MPS 消除切换气泡但故障连坐，MIG 提供物理级隔离](assets/18-ai-node-architecture/fig-08.svg)

---

## 第 5 章 · 公开故障复盘：从 ACS 绕行掉速、守护进程缺失到锁页 OOM

以下复盘三起在大规模 AI 训练与推理集群公开报告中反复印证的系统级故障。

### 5.1 案例一：BIOS 升级重置开启 PCIe ACS，致 8 卡训练 RDMA 吞吐暴跌 `60%`

- **现象**：某千卡 `8 × H100 + 8 × 400G RoCEv2` 集群对一批节点升级主板固件重启后，训练单步耗时从 `1.85 s` 恶化至 `4.20 s`，异常节点跨机 `all_reduce_perf` 带宽从 `365 GB/s` 跌至 `145 GB/s`（降幅 **`60%`**），同时宿主 CPU UPI 利用率飙高 [[6]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html) [[21]](https://doi.org/10.1145/3651890.3672233)。
- **定位**：交换机无丢包且 `nvidia-smi topo -m` 仍显示 `PIX`，但单测机内 `ib_write_bw -d mlx5_0 --use_cuda=0` 从 `48.2 GB/s` 跌至 `19.1 GB/s`。抓取 `lspci -vvv | grep ACSCtl` 发现新固件恢复了默认虚拟化模板，将 `4` 颗 PCIe Switch 的 `SrcValid+ / UpstreamFwd+` 全数打开，且个别容器启动脚本绑错网卡索引落入跨路 `SYS`（`15–22 GB/s`），迫使 GPUDirect 流量全量冲向 CPU 根复合体与 UPI 总线。
- **处置**：用 `setpci` 清零 Switch `ECAP_ACS+0x6.w=0000` 并修正亲和映射，吞吐当场恢复；随后将「关 ACS + 开 Resizable BAR (`128 GiB`) + `iommu.passthrough=1` + `ib_write_bw` 准入基准」固化进节点重启自检污点门禁 [[20]](https://arxiv.org/abs/2407.21783) [[21]](https://doi.org/10.1145/3651890.3672233)。

### 5.2 案例二：漏跑 `persistenced` 与 `fabricmanager` 版本漂移致冷启动超时及 `Error 802`

- **现象**：某平台 Serverless 推理池从零扩容迎早高峰流量时，新建 Pod 首次 `torch.cuda.init()` 全员卡死 **`18–22 秒`** 触发网关 `504`；同期一批自动打补丁重启的 `HGX H100` 节点拉起任何训练任务均秒崩报 `CUDA error: system not yet initialized (Error 802)` [[9]](https://docs.nvidia.com/deploy/driver-persistence/index.html) [[10]](https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html)。
- **定位**：推理镜像裁剪漏启了 `nvidia-persistenced`，缩容归零后 `nvidia.ko` 拆毁了全机 `8` 卡 GSP 状态，早高峰新进程被迫承受每卡 **`2–5 s`**（`8` 卡共 **`20 秒`**）的重初始化；而训练节点因 `unattended-upgrades` 将 `nvidia.ko` 升至 `550.90.07` 却把 `nvidia-fabricmanager` 留在 `550.54.15`，版本失配拒接启动导致 NVSwitch 路由表空白，触发 `Error 802` 门禁锁死。
- **处置**：全量节点常驻监控 `nvidia-persistenced`（冷启动压回 `<50 ms`），锁死驱动与 `fabricmanager` 原子镜像版本，并在 NPD 注入守护进程存活与 `cuInit()` 探针 [[20]](https://arxiv.org/abs/2407.21783)。

### 5.3 案例三：`num_workers=16` 叠 `pin_memory=True` 与 Fork CoW 引爆 `512 GiB` 宿主 OOM

- **现象**：某图文预训练在 `512 GiB` 内存的 `8 × H100` 节点上显存仅用 `62 GiB / 80 GiB`，但每跑 `2.5` 小时宿主机 `MemAvailable` 便归零，唤醒全局 OOM Killer 强杀训练主进程 [[14]](https://pytorch.org/docs/stable/data.html) [[15]](https://github.com/pytorch/pytorch/issues/13246)。
- **定位**：`8` 卡各开 `num_workers=16`（`128` 子进程）配合 `pin_memory=True` 与动态尺寸输入，钉死了 **`64.00 GiB`** 不可驱逐 `Mlocked` 页；同时 `Dataset` 用原生 Python `list[dict]` 存千万条元数据，子进程 `Py_INCREF` 触发 Fork CoW 分裂出逾 `340 GiB` 私有匿名页，叠满 `/dev/shm` 后击穿无 cgroup 硬墙保护的宿主机。
- **处置**：索引重构为 `mmap` 只读 Arrow 格式消除 CoW，单卡 `num_workers` 收敛至 `6`（锁页压回 `24.00 GiB`，低于 `32.00 GiB` 警戒线），并补齐容器 `memory.max` 与 `/dev/shm` 容量上限。

![按机内拓扑、驱动守护与锁页水线三路定界 AI 节点故障](assets/18-ai-node-architecture/fig-09.svg)

---

## 第 6 章 · Runbook：AI 节点拓扑、驱动守护进程与锁页内存排障清单

遇到节点通信掉速、初始化卡死或宿主机无故 OOM 时，按以下 12 项量化清单逐一排查：

- [ ] **1. GPU↔RNIC/NVMe 子树亲和核查**：执行 `nvidia-smi topo -m`，确认配对 GPU 与计算网卡/NVMe 为 **`PIX`**；若落入 **`PHB`** 或跨路 **`SYS`**（跌至 `15–22 GB/s`），立即修正设备映射与 NUMA 绑核（见 [SYS-14](./14-k8s-scheduler-numa.md)）。
- [ ] **2. PCIe Switch ACS 拦截位核查**：执行 `sudo lspci -vvv | grep -E "^[0-9a-f]{2}:|ACSCtl:"`；裸金属 AI 节点 Switch 必须为 `SrcValid- ReqRedir- CmpltRedir- UpstreamFwd-`，见 **`+` 号**（致吞吐跌 `60%`）即在 BIOS 关 ACS 并用 `setpci` 热修。
- [ ] **3. PCIe 协商速率与位宽（`LnkSta`）核查**：执行 `sudo lspci -vvv -s <BDF> | grep -E "LnkCap:|LnkSta:"`；Gen5 设备须达 **`Speed 32GT/s, Width x16`**（单向 `63.015 GB/s`），出现 `Downgraded` 则排空节点检修槽位与金手指。
- [ ] **4. GPU `BAR1` 孔径（Resizable BAR）核查**：执行 `nvidia-smi -q | grep -A 2 "BAR1 Memory Usage"`；`80 GiB` H100 须显示 **`131072 MiB`（`128 GiB`）**，若仅 **`256 MiB`** 则进 BIOS 开启 `Above 4G Decoding` 与 `Resizable BAR`。
- [ ] **5. 宿主机 IOMMU 旁路核查**：执行 `cat /proc/cmdline`，确认裸金属节点已配 **`iommu=pt` / `iommu.passthrough=1`**，免除 `400G` RDMA 同步刷 IOTLB 开销（见 [SYS-06](./06-numa-pcie-iommu.md)）。
- [ ] **6. `nvidia-persistenced` 守护状态核查**：执行 `systemctl is-active nvidia-persistenced` 与 `nvidia-smi -q | grep "Persistence Mode"`；须全卡 **`Enabled`**（保 `<50 ms` 冷启动），防进程退出卸载 GSP 引发 `2–5 s/卡`（`8` 卡 `20 秒`）卡顿。
- [ ] **7. `nvidia-fabricmanager` 就绪与版本对齐核查**：NVSwitch 机型比对 `cat /proc/driver/nvidia/version` 与 `nv-fabricmanager -v`；小版本号须**逐位一致**且状态 `active`，杜绝 `Error 802` 锁死。
- [ ] **8. `nvidia-peermem` 与 UVM 设备节点核查**：执行 `lsmod | grep -E "nvidia_peermem|nvidia_uvm"` 及 `ls -l /dev/nvidia-uvm`；确认模块已挂载且字符设备齐全，防 GPUDirect RDMA 静默回退。
- [ ] **9. 容器 `RLIMIT_MEMLOCK`（`ulimit -l`）配额核查**：检查容器 `ulimit -l`；开 `pin_memory=True` 或 RDMA 的任务须设为 **`unlimited`**（或充足 GiB 值），避免默认 `64 KiB / 8 MiB` 报假性 `cudaErrorMemoryAllocation`。
- [ ] **10. 宿主机 `Mlocked / Unevictable` 与 `/dev/shm` 水线监控**：执行 `grep -E "MemAvailable|Unevictable|Mlocked|Shmem:" /proc/meminfo`；`Mlocked` 超物理内存 **`15%`（或突破 `32.00 GiB`）** 时告警，下调 `num_workers` 并把 Python `list` 改为 `Arrow / mmap` 根除 CoW。
- [ ] **11. UVM 缺页乒乓抖动核查**：用 `nsys profile --cuda-um-gpu-page-faults=true` 采样慢任务；若缺页高频触发且有效吞吐跌破 **`5 GB/s`**，立即取消超卖或补齐 `cudaMemPrefetchAsync` 与 `cudaMemAdvise`。
- [ ] **12. 单卡共享隔离（MPS vs MIG）合规核查**：排查 `nvidia-cuda-mps-control` 使用范围；严禁跨不可信租户共用 **MPS**（防 Fatal Fault 连坐全卡最多 `48` 客户端），多租户混部一律切硬件 **MIG**（最多 `7` 实例）。

---

## 延伸阅读

- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：解析 `Unevictable LRU` 不可驱逐页如何令内核回收失效并触发 OOM Killer。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：补齐 CPU SNC/NPS 切分、PCIe 编码算术与 IOMMU `passthrough` 机制。
- 📎 [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：用 Kubelet `Topology Manager` 自动对齐 Pod 的 CPU、内存、GPU 与 RNIC。
- 📎 [SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md)：衔接本章 PCIe Switch 底座，打通 GDS 零拷贝落盘与秒级 Checkpoint。
- 📎 [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：扩展至 K8s DRA 调度、DCGM 遥测与 Xid 硬件故障自愈。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总 `pcie` 编码带宽与 `pinned` 锁页内存复算脚本。
- 📎 [`从 0 开始 GPU 优化`（GPU-01 / 11 / 13 / 27）](https://zyaochen.github.io/zero-to-gpu/)：深入 SM Warp 调度、Tensor Core 核函数与多机集合通信算子流水线。
- 📎 [`SRE-Network`（NET-18 / 19：AI 集合通信流量与 RoCEv2 无损网络）](https://zyaochen.github.io/sre-network/18-ai-collective-traffic/)：衔接机内 `PIX` 子树出口外的轨道优化胖树网络与 PFC/ECN 拥塞治理。

## 参考文献

[1] NVIDIA Corporation. NVIDIA DGX H100 System Architecture Whitepaper (NVIDIA Technical Whitepaper, 2023) [https://resources.nvidia.com/en-us-dgx-systems/dgx-h100-system-architecture-white-paper](https://resources.nvidia.com/en-us-dgx-systems/dgx-h100-system-architecture-white-paper)

[2] NVIDIA Corporation. NVIDIA H100 Tensor Core GPU Architecture Whitepaper: NVLink 4 & NVSwitch Gen3 (2022) [https://resources.nvidia.com/en-us-tensor-core](https://resources.nvidia.com/en-us-tensor-core)

[3] NVIDIA Corporation. NVIDIA Blackwell Architecture Technical Brief: B200, NVLink 5 & GB200 NVL72 Rack-Scale System (2024) [https://resources.nvidia.com/en-us-blackwell-architecture](https://resources.nvidia.com/en-us-blackwell-architecture)

[4] NVIDIA Corporation. NVIDIA Grace Hopper Superchip Architecture Whitepaper: NVLink-C2C & Coherent Unified Memory (2023) [https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip](https://resources.nvidia.com/en-us-grace-cpu/grace-hopper-superchip)

[5] PCI-SIG. PCI Express Base Specification Revision 5.0 & Access Control Services (ACS) Specification (PCI-SIG Consortium, 2019) [https://pcisig.com/specifications/pciexpress/](https://pcisig.com/specifications/pciexpress/)

[6] NVIDIA Corporation. GPUDirect RDMA Documentation: PCIe Topology, BAR1 Mapping & ACS Configuration (CUDA Toolkit Documentation, 2024) [https://docs.nvidia.com/cuda/gpudirect-rdma/index.html](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)

[7] Linux Kernel Organization. Heterogeneous Memory Management (HMM) & Coherent Device Memory Documentation (Linux 6.x Documentation, 2024) [https://docs.kernel.org/mm/hmm.html](https://docs.kernel.org/mm/hmm.html)

[8] NVIDIA Corporation. NVIDIA Open GPU Kernel Modules (`nvidia.ko`, `nvidia-uvm.ko`, GSP Firmware Architecture) (GitHub Repository, 2024) [https://github.com/NVIDIA/open-gpu-kernel-modules](https://github.com/NVIDIA/open-gpu-kernel-modules)

[9] NVIDIA Corporation. NVIDIA Driver Persistence Daemon (`nvidia-persistenced`) & GSP Lifecycle Guide (CUDA Deployment Documentation, 2024) [https://docs.nvidia.com/deploy/driver-persistence/index.html](https://docs.nvidia.com/deploy/driver-persistence/index.html)

[10] NVIDIA Corporation. Fabric Manager for NVIDIA NVSwitch Systems User Guide (Data Center GPU Documentation, 2024) [https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html](https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html)

[11] NVIDIA Corporation. NVIDIA PeerMemory (`nvidia-peermem`) & InfiniBand GPUDirect Peer-Client Architecture (MLNX_OFED Documentation, 2024) [https://docs.nvidia.com/networking/display/mlnxofedv24010331/gpudirect+rdma](https://docs.nvidia.com/networking/display/mlnxofedv24010331/gpudirect+rdma)

[12] NVIDIA Corporation. CUDA C++ Best Practices Guide: Page-Locked (Pinned) Host Memory, Async DMA & Unified Memory Prefetching (CUDA 12.6 Documentation, 2024) [https://docs.nvidia.com/cuda/cuda-c-best-practices-guide/index.html](https://docs.nvidia.com/cuda/cuda-c-best-practices-guide/index.html)

[13] Linux Kernel Organization. Unevictable LRU Infrastructure & `mlock()` Page Pinning Documentation (Linux 6.x Documentation, 2024) [https://docs.kernel.org/mm/unevictable-lru.html](https://docs.kernel.org/mm/unevictable-lru.html)

[14] PyTorch Contributors. `torch.utils.data.DataLoader` Multiprocessing, `pin_memory` Thread & Host Caching Allocator Semantics (PyTorch 2.4 Documentation, 2024) [https://pytorch.org/docs/stable/data.html](https://pytorch.org/docs/stable/data.html)

[15] Richard Zou & PyTorch Contributors. Python Multiprocessing Copy-on-Write Memory Bloat in DataLoader Workers (PyTorch GitHub Issue #13246, 2018) [https://github.com/pytorch/pytorch/issues/13246](https://github.com/pytorch/pytorch/issues/13246)

[16] Tyler Allen & Rong Ge. Demystifying GPU UVM Cost with Deep Runtime and Workload Analysis (IEEE International Symposium on Workload Characterization, IISWC, 2021) [https://doi.org/10.1109/IISWC53511.2021.00023](https://doi.org/10.1109/IISWC53511.2021.00023)

[17] PCI-SIG. Resizable BAR ECN & 64-Bit PCIe Address Space Decoding Specification (PCI-SIG Consortium, 2020) [https://pcisig.com/specifications](https://pcisig.com/specifications)

[18] NVIDIA Corporation. Multi-Process Service (MPS) Architecture, Provisioning & Fatal Fault Contagion Guide (CUDA Deployment Documentation, 2024) [https://docs.nvidia.com/deploy/mps/index.html](https://docs.nvidia.com/deploy/mps/index.html)

[19] NVIDIA Corporation. NVIDIA Multi-Instance GPU (MIG) User Guide: Hardware Partitioning on Hopper & Ampere (Data Center Documentation, 2024) [https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html)

[20] Abhimanyu Dubey et al. (Meta AI). The Llama 3 Herd of Models: 16,384 H100 Cluster Architecture, Host-Device Bottlenecks & Operational Reliability (arXiv:2407.21783, 2024) [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[21] Adithya Gangidi et al. (Meta). RDMA over Ethernet for Distributed AI Training at Meta Scale: Intra-Node PCIe Switch Rail-Optimized Topology & ACS Pitfalls (ACM SIGCOMM, 2024) [https://doi.org/10.1145/3651890.3672233](https://doi.org/10.1145/3651890.3672233)

---

上一篇：[SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md) · [目录](./README.md) · 下一篇：[SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md)
