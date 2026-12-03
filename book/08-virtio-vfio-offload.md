# SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载

> **一句话**：虚拟机与弹性裸金属的 I/O 瓶颈不在物理网卡或 NVMe 介质本身，而在于每次收发包与落盘要跨越多少道特权级边界、拷贝多少次页框以及占用多少宿主机物理核——纯软件全模拟每次寄存器读写均触发同步重型 `VM-Exit` 把 `4 KiB` 延迟拖至 `45 μs`，OASIS Virtio 用共享描述符环、`ioeventfd/irqfd` 与 `Packed Virtqueue` 消除无效陷出与缓存行弹跳，`vhost-user` 借 Unix 套接字共享 `2 MiB / 1 GiB` 大页换取 `3.5 μs` 零拷贝轮询，SR-IOV/VFIO 凭 IOMMU 直通硬件逼近物理极限却卡住热迁移，最终由 vDPA 与定制 DPU 在 PCIe 硬件层统一标准控制面与微秒级数据面，归还宿主机 `8%–16%` 的虚拟化核开销并将同一底座同时交付为虚拟机与裸金属实例。
>
> 🎯 **这篇文档解决什么问题**：线上排障常撞见五类反常识现场——「旧镜像误配 `e1000` 或 `IDE` 全模拟设备，刚跑 `120k IOPS` 宿主机 `QEMU` 进程便烧满 `4–6 核`」、「整点微突发流量下客户机 `ethtool -S` 狂涨 `rx_no_buffer_count`，根因是 `virtio-net` 默认环深仅 `256` 且只开了单队列」、「宿主机热升级 SPDK 或 OVS-DPDK 仅停机 `3 s`，因漏配 `reconnect` 与 `inflight` 导致整机虚机块设备跨过 `30 s` 超时红线永久只读」、「将双口网卡单口经 `VFIO` 直通虚机时报 `EBUSY` 或 `ENOMEM`，卡在 `IOMMU Group` 混绑与 `memlock` 锁页上限」、「高密宿主机光跑 OVS-DPDK 与 SPDK 轮询便独占 `12` 颗物理核与 `32 GiB` 内存」。本篇贯通半虚拟化双环契约、用户态零拷贝、硬件直通隔离与 DPU 弹性裸金属的定量治理链路。
>
> 使用方式：第 1 章拆解全模拟重型 `VM-Exit`、Virtio `Split / Packed Virtqueue` 布局及 `ioeventfd + irqfd + EVENT_IDX` 异步通知；第 2 章推演数据面从 QEMU 用户态下沉至内核 `vhost-net/blk` 与用户态 `vhost-user`（DPDK / SPDK）的零拷贝机制及断连自愈；第 3 章剖析 `VFIO`、`SR-IOV`（`PF/VF`）、热迁移盲区与 `vDPA` 框架；第 4 章解析定制 DPU（AWS Nitro / CIPU）免除宿主机「虚拟化税」并交付弹性裸金属的原理；第 5 章复盘三起公开生产事故。线上急救可直翻第 6 章执行 12 项量化 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **纯软件全模拟每次 MMIO/PIO 寄存器访问均触发同步重型 `VM-Exit`，单次 `4 KiB` I/O 耗费 `35–50 μs`（均值 `45 μs`）；Virtio 借共享环与异步通知将其压入微秒级**。QEMU 模拟 `e1000` 或 `IDE` 时，客户机每读写一次寄存器，物理核须从 `VMX Non-Root` 陷入宿主机 KVM 再退回 QEMU 用户态 [[1]](https://doi.org/10.1145/1400097.1400108)。OASIS Virtio 改用无锁环形队列批量提交 `16 B` 描述符，配合 `ioeventfd`（门铃旁路 QEMU）、`irqfd`（`APICv` 虚拟中断注入）与 `EVENT_IDX` 中断抑制，把内核态转发延迟压至 `10–15 μs`，轮询态更降至 `3–5 μs` [[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) [[5]](https://docs.kernel.org/virt/kvm/api.html)。
- **Virtio 1.1+ `Packed Virtqueue` 合 `3 张独立表` 为 `1 张描述符环`，将每次收发跨越的 `64 B` 缓存行从 `3–4 条` 减至 `1–2 条`**。Virtio 1.0 `Split` 环将 `16 B + 2 B + 8 B` 元数据分置三处，诱发跨核缓存失效并迫使卸载网卡发起 `2–3 次` 离散 PCIe 读；紧凑环原地翻转 `AVAIL/USED` 位，仅需 `1 次` 连续突发 DMA，单核小包转发较基线 `1.0x` 提升 `15%–25%` [[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) [[4]](https://www.redhat.com/en/blog/virtqueues-and-virtio-ring-how-data-travels)。
- **数据面经四次下沉，`4 KiB` 随机读吞吐从 `180k IOPS` 跃升逾 `27 倍` 达 `5.0M IOPS`**。内核 `vhost` 省去 QEMU 切换（`12 μs`、`600k IOPS`）[[3]](https://www.redhat.com/en/blog/deep-dive-virtio-networking-and-vhost-net)；`vhost-user` 经 `AF_UNIX` 传递 `memfd` / 大页描述符，令 SPDK / OVS-DPDK 直读客户机 `2 MiB / 1 GiB` 大页实现 `0 次拷贝`（`3.5 μs`、`2.4M IOPS`），但轮询核常驻 `100%` 且须配 `reconnect=3` 与 `inflight` 防后端重启挂死虚机 [[7]](https://www.qemu.org/docs/master/interop/vhost-user.html) [[8]](https://spdk.io/doc/vhost.html) [[20]](https://www.qemu.org/docs/master/interop/vhost-user-blk.html)。
- **SR-IOV + VFIO 直通达 `1.5–2.0 μs` 延迟与 `0 核` 转发开销，但受制于 `IOMMU Group` 原子隔离与热迁移盲区；`vDPA` 解耦控制面与硬件数据面破局**。`VFIO` 强制同一 `IOMMU Group` 内所有非桥设备整体解绑宿主机驱动并锁死客户机内存 [[11]](https://docs.kernel.org/driver-api/vfio.html)。传统 `VF` 直通耦合厂商驱动且硬件 DMA 绕过 EPT 脏页追踪；Linux `vDPA` 让网卡硬件直跑标准 `Virtqueue`，控制面由内核拦截辅助热迁移 [[15]](https://www.redhat.com/en/blog/introduction-vdpa-kernel-framework)。
- **定制 PCIe DPU（AWS Nitro / CIPU）剥离网络与存储栈，免除宿主机 `8%–16%` 物理核开销并统一虚拟机与裸金属底座**。DPU 向主板直接呈递硬件模拟的 NVMe 与 Virtio/ENA 设备（`4 KiB` 均值 `1.8 μs`、`QD=32` 下 `p99` 为 `3.6 μs`，较内核 `vhost-blk` 的 `20.0 μs` 压低 `82%`），归还宿主机 `12` 颗轮询物理核，零 Hypervisor 即可秒级发放弹性裸金属 [[16]](https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html) [[19]](https://www.usenix.org/conference/atc20/presentation/zhang-xiantao)。

本篇将全书四个核心维度锚定至虚拟化 I/O 栈：**执行与调度**核算重型/轻量级 `VM-Exit`、内核 `vhost` 抢占与 `vhost-user` `100%` 专核轮询隔离；**地址与容量**贯通 `GPA → HVA` 共享大页映射、`VFIO` 全量 `memlock` 锁页与 IOMMU 页表固定；**持久化与吞吐**对决五档路径的 `4 KiB` 均值/`p99` 延迟、队列深度与微突发丢包；**隔离与护栏**审视 `IOMMU Group`、PCIe ACS、`vhost-user` 重连自愈与 DPU 固件安全芯片。文中容量用二进制 `B / KiB / MiB / GiB`，吞吐用十进制 `GB/s`（$`10^9\text{ B/s}`$）与 `Gbps`。跨机隧道封装（VXLAN / Geneve / EVPN）详见 [`SRE-Network` NET-08](https://zyaochen.github.io/sre-network/08-overlay-evpn-dpu/)，本篇聚焦宿主机内存共享、轮询核开销与 PCIe/DPU 硬件边界。

![I/O 虚拟化五档演进将 4 KiB 延迟从 45 μs 压至 1.8 μs](assets/08-virtio-vfio-offload/fig-01.svg)

| 章节 | 回答的线上问题 | 核心硬件与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 全模拟与 Virtio 契约 | 为何 `e1000` 跑十几万 IOPS 就卡死？`Packed` 环快在哪？ | 重型 `VM-Exit`、`Split/Packed` 环、`ioeventfd/irqfd`、`EVENT_IDX` | `perf kvm stat`、`ethtool -i/-g` |
| 第 2 章 · `vhost` 到 `vhost-user` | 怎样省掉内核拷贝？后端重启为何致虚机文件系统只读？ | `vhost-net/blk`、`SCM_RIGHTS + memfd`、大页零拷贝、`reconnect` | `ps -eLf \| grep vhost`、`virsh domblkstat` |
| 第 3 章 · `VFIO`、`SR-IOV` 与 `vDPA` | 直通单口为何报 `EBUSY`？怎样兼得直通性能与热迁移？ | `IOMMU Group`、`PF/VF`、`Scalable IOV`、`vDPA` 控制面分流 | `lspci -nnk`、`/sys/kernel/iommu_groups` |
| 第 4 章 · DPU 与弹性裸金属 | 怎样归还宿主机 `8%–16%` 物理核并秒级交付裸金属？ | AWS Nitro / CIPU、硬件模拟 NVMe/Virtio、固件防篡改护栏 | `nvme list`、`lspci -vvv` |
| 第 5–6 章 · 事故复盘与 Runbook | 偶发丢包、块 I/O 挂死或直通失败怎样十分钟定位止损？ | 三路排障决策树 + 12 项量化核查与恢复动作 | `ethtool -S` + `dmesg` + `virsh` |

## 第 1 章 · 设备全模拟之痛与 Virtio 半虚拟化双环契约

在 [SYS-07](./07-kvm-qemu-memory.md) 中，VT-x / AMD-V 与硬件二维页表（EPT / NPT）已将纯计算与内存访问损耗压至 `<3%`。然而一旦客户机发起网络或存储 I/O，未经虚拟化适配的传统驱动会瞬间掉进寄存器模拟泥潭，令宿主机算力耗散在特权级折返上。

### 1.1 纯软件全模拟（`e1000` / `IDE`）的重型 `VM-Exit` 陷阱

为兼容未装半虚拟化驱动的旧镜像，QEMU 提供 Intel `82540EM (e1000)` 网卡、`RTL8139` 或 `PIIX4 IDE / AHCI` 控制器等**纯软件全模拟（Full Emulation）**设备 [[1]](https://doi.org/10.1145/1400097.1400108)。客户机原生驱动按物理芯片手册操作硬件寄存器，每一步都付出高昂代价：

1. **MMIO / PIO 缺页陷出**：虚拟设备的 PCI `BAR` 区间在宿主机 EPT 页表中不建有效映射（触发 `EPT Misconfiguration`）或拦截 `IN / OUT` 指令。客户机每写一次发送尾指针（`TDT`）或读一次中断状态寄存器（`ICR`），CPU 立即打断 `vCPU` 流水线、保存 `VMCS` 现场并陷入宿主机 `kvm.ko`（`VMX Root`）。
2. **退回 QEMU 用户态（Heavyweight VM-Exit）**：KVM 内核不含 `e1000` 状态机，必须结束 `ioctl(KVM_RUN)` 退回宿主机 `qemu-system-x86_64` 用户态进程（常伴随争抢全局锁 `BQL`）。QEMU 更新模拟寄存器后调用 `writev() / preadv()` 重新陷入宿主机内核读写 `TAP` 口或镜像文件，返回后再调 `KVM_RUN` 执行 `VMRESUME` 切回客户机 [[5]](https://docs.kernel.org/virt/kvm/api.html) [[6]](https://www.usenix.org/conference/atc12/technical-sessions/presentation/harel)。收包中断确认期间，客户机 ISR 连续读写 `ICR` 与掩码寄存器，更使单包叠加 `4–12 次` 同步重型退出。

以双路 `3.0 GHz` Xeon 实测均值核算（示意）：单次重型 `VM-Exit` 往返耗时 `4.5–6.5 μs`；一笔 `4 KiB` I/O 经历 `6–8 次` 寄存器交互与内核拷贝后，端到端延迟膨胀至 **`35–50 μs`（均值 `45 μs`）**。按队列深度 `QD=8` 复算（`python3 tools/arith.py iops 180000 4 8`），即便烧满宿主机 **`4–6 核`**，单实例峰值也卡在 **`80k–180k`** IOPS 上限（`180k IOPS` 对应 `703.1 MiB/s`、均值延迟 `44.4 μs`）。宿主机上跑 `perf kvm stat live` 可直观捕获这一病灶：

```bash
$ sudo perf kvm stat live -p $(pidof qemu-system-x86_64) -- sleep 5
             VM-EXIT    Samples  Samples%     Time%    Min Time    Max Time         Avg time
                MMIO     384210    68.40%    79.15%      2.85us     94.20us      5.62us ( +- 0.41% )
      IO_INSTRUCTION      92140    16.40%    11.80%      2.10us     48.10us      3.49us ( +- 0.65% )
  EXTERNAL_INTERRUPT      54100     9.63%     5.42%      0.72us     19.30us      1.18us ( +- 0.88% )
```

短短 `5 s` 内 `MMIO` 与 `IO_INSTRUCTION` 触发近 `48` 万次重型退出，单次阻塞 `vCPU` 达 `3.49–5.62 μs`，逾 `90%` 退出时间耗在模拟过时寄存器上。

### 1.2 OASIS Virtio 标准与 `Split Virtqueue` 三区内存布局

2008 年 Rusty Russell 提出 **Virtio 半虚拟化**抽象 [[1]](https://doi.org/10.1145/1400097.1400108)，后演进为 **OASIS VIRTIO v1.0–v1.2** 标准（第 2.7 与 2.8 节分别定义分离环与紧凑环）[[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html)：客户机安装知晓虚拟化的前端驱动（`virtio_net`、`virtio_blk`），与宿主机后端围绕客户机物理内存中的无锁环形结构 **`Virtqueue`** 批量传递缓冲区指针。

Virtio 1.0 **`Split Virtqueue`**（槽位数 $`N`$ 常取 `256` 或 `1024`）将每条队列拆成 **`3 张独立表`**，单槽位元数据合计 **`16 B + 2 B + 8 B`** [[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) [[3]](https://www.redhat.com/en/blog/deep-dive-virtio-networking-and-vhost-net)：

1. **`Descriptor Table`（单槽位 `16 B`）**：存放缓冲区客户机物理地址 `le64 addr`（`8 B`，`GPA`）、长度 `le32 len`（`4 B`）、标志 `le16 flags`（`2 B`，含链接分片的 `NEXT`、标记设备只写回填的 `WRITE`、指向外部子表的 `INDIRECT`）及下一跳下标 `le16 next`（`2 B`）。
2. **`Available Ring`（单槽位 `2 B`，客户机只写、后端只读）**：含 `flags`、`idx` 与 `ring[N]`（每项 `2 B` 存描述符链头下标），尾部附 `used_event`。前端写妥描述符后执行写内存屏障 `virt_wmb()`，再递增 `avail->idx`。
3. **`Used Ring`（单槽位 `8 B`，后端只写、客户机只读）**：含 `flags`、`idx` 与 `ring[N]`（`struct vring_used_elem` 含 `4 B` 链头 `id` + `4 B` 写入长度 `len`），尾部附 `avail_event`。读写权限单向分离彻底消除了跨核 `LOCK` 原子指令争用。

### 1.3 Virtio 1.1+ `Packed Virtqueue`：合三为一削减缓存行弹跳

迈入 `100G` 网络与硬件卸载时代后，`Split` 环的 **`3 张独立表`** 暴露出两处微架构瓶颈 [[4]](https://www.redhat.com/en/blog/virtqueues-and-virtio-ring-how-data-travels)：一是 x86 一致性粒度为 **`64 B`** 缓存行（见 [SYS-01](./01-cpu-cache-hw.md)），单次收发需跨越 `Available`、`Descriptor`、`Used` 三处不相邻内存，触碰 **`3–4 条`** `64 B` 缓存行引发频繁跨核失效；二是 PCIe 硬件网卡消费一个包需先后读索引、拉取描述符再回写 `Used`，拆成 **`2–3 次`** 离散 PCIe 读事务。

Virtio 1.1（及 v1.2 第 2.8 节）推出 **`Packed Virtqueue`** [[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html)，废除可用环与已用环，合并为 **`1 张描述符环`**，单槽位保持 **`16 B`**（一条 `64 B` 缓存行整装 `4` 项）：

```c
struct vring_packed_desc { /* OASIS Virtio v1.2 §2.8, 16 Bytes */
    __le64 addr;   /* 8 B: Buffer GPA */
    __le32 len;    /* 4 B: Buffer 长度 */
    __le16 id;     /* 2 B: Buffer ID，支持后端乱序完成回溯 */
    __le16 flags;  /* 2 B: 含 NEXT/WRITE/INDIRECT 及 bit 7 AVAIL、bit 15 USED */
};
```

前后端各自维护初值为 `1` 的单比特环绕计数器 `wrap_counter`，扫过环尾绕回 `0` 时翻转：前端投递时将 `AVAIL` 设为当前 `wrap_counter` 且令 `AVAIL != USED`（首圈 `AVAIL=1, USED=0`）；后端消费完毕原地把 `USED` 翻转为与 `AVAIL` 相等（`AVAIL == USED`）即告归还。由此单次收发仅触碰 **`1–2 条`** `64 B` 缓存行，PCIe 卸载卡只需 **`1 次`** 连续突发 DMA 预取，Red Hat 实测单核小包转发较 `Split` 基线 `1.0x` 提升 **`15%–25%`** [[4]](https://www.redhat.com/en/blog/virtqueues-and-virtio-ring-how-data-travels)。

![Packed Virtqueue 合三环为一环，削减半数缓存行弹跳](assets/08-virtio-vfio-offload/fig-03.svg)

### 1.4 异步批量通知：`ioeventfd`、`irqfd` 与 `EVENT_IDX` 中断抑制

为避免敲门铃（Kick）和中断回执（Call）重蹈同步等待覆辙，KVM 与 Virtio 组合三项机制将单次通知压入亚微秒并实现高负载零中断批处理 [[2]](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) [[5]](https://docs.kernel.org/virt/kvm/api.html)：

1. **`ioeventfd` 旁路 QEMU**：QEMU 经 `ioctl(KVM_IOEVENTFD)` 将 Virtio 门铃 `MMIO` 地址绑定内核 `eventfd`。客户机写门铃陷入 `kvm.ko` 后，内核直接累加 `eventfd` 唤醒后端线程并立刻 `VMRESUME` 返回客户机（轻量级退出仅 `0.8–1.2 μs`，全程不进 QEMU 用户态）。
2. **`irqfd` + `APICv` 无陷出中断注入**：后端经 `ioctl(KVM_IRQFD)` 绑定客户机 MSI-X 向量；写 `irqfd` 后 KVM 借 CPU **APICv / AVIC** 硬件投递中断直注运行中的 `vCPU`，免除中断 `VM-Exit`。
3. **`VIRTIO_RING_F_EVENT_IDX` 双向抑制**：前后端利用 `avail_event` 与 `used_event` 游标约定唤醒阈值——后端持续忙消费时不推进 `avail_event`，客户机填环后见未越界便跳过写门铃；客户机处于 `NAPI poll` 收包期同样抑制后端 `irqfd`，使高吞吐下自动退化为纯内存流水线，半虚拟化单笔延迟稳定在 **`3–5 μs`**。

![ioeventfd 与 EVENT_IDX 消除同步陷出与冗余中断](assets/08-virtio-vfio-offload/fig-02.svg)

## 第 2 章 · 数据面下沉路径演进：从内核 `vhost` 到用户态轮询 `vhost-user`

确立共享环协议后，决定单机吞吐天花板与宿主机 CPU 损耗的核心，在于**由谁消费 `Virtqueue`、跨越几次地址空间与内存拷贝**。

![数据面四次下沉消除特权级切换与内核态内存拷贝](assets/08-virtio-vfio-offload/fig-04.svg)

### 2.1 内核态 `vhost-net` / `vhost-blk`：省去宿主机用户态中转

未开 `vhost` 时，监听 `ioeventfd` 的仍是用户态 QEMU `iothread`，每次唤醒须切入 QEMU 再调 `sendmsg() / io_submit()` 下探宿主机内核。Linux **`vhost` 框架（`/dev/vhost-net`、`vhost-scsi`、`vhost-blk`）** 将控制面留在 QEMU，把数据面下沉进宿主机内核专属线程 `vhost-<qemu_pid>` [[3]](https://www.redhat.com/en/blog/deep-dive-virtio-networking-and-vhost-net)：初始化时 QEMU 通过 `VHOST_SET_MEM_TABLE` 与 `VHOST_SET_VRING_*` 将客户机 `GPA → HVA` 映射表及 `ioeventfd / irqfd` 移交内核；热路径上 KVM 收到门铃直接唤醒 `vhost-<pid>` 线程读写客户机共享环并对接内核 `TAP` 或块层。

省去 QEMU 用户态往返后，`QD=8`、`4 KiB` 平均延迟从 `45 μs` 降至 **`10–15 μs`（典型 `12 μs`）**，单实例峰值从 `180k IOPS` 升至 **`400k–600k`** IOPS（调用 `python3 tools/arith.py iops 600000 4 8` 复算得 `600k IOPS` 对应 `2343.8 MiB/s`、均值延迟 `13.3 μs`），空闲时内核线程休眠占 `0%` CPU，至今仍是常规通用云主机的默认基线 [[22]](https://www.redhat.com/en/blog/hands-vhost-net-do-or-do-not-there-no-try)。

### 2.2 用户态 `vhost-user`：`SCM_RIGHTS` 传 `memfd` 与大页零拷贝

面对 `100G/200G` 网卡与百万 IOPS 企业级 NVMe 盘，宿主机内核协议栈（`sk_buff` 分配、Netfilter）与通用块层中断开销成为新瓶颈；若宿主机改跑用户态 **OVS-DPDK** 或 **SPDK**，内核 `vhost` 反而引入多余的内核到用户态拷贝 [[8]](https://spdk.io/doc/vhost.html) [[9]](https://doi.org/10.1109/CloudCom.2017.14)。**`vhost-user` 协议**将控制消息搬上宿主机本地 **Unix Domain Socket（`AF_UNIX`）**，借 POSIX 辅助消息 **`SCM_RIGHTS`** 让独立进程 `spdk_tgt` / `ovs-vswitchd` 以 **`0 次拷贝`** 直读客户机物理页 [[7]](https://www.qemu.org/docs/master/interop/vhost-user.html)：

![vhost-user 借 Unix 套接字传 memfd 直读客户机大页](assets/08-virtio-vfio-offload/fig-05.svg)

1. **强制共享大页内存后端**：QEMU 必须用 `memory-backend-file`（挂载 `/dev/hugepages` 下的 **`2 MiB` 或 `1 GiB` 大页**）或 `memory-backend-memfd` 分配客户机 RAM，并显式指定 **`share=on`**：
   ```bash
   qemu-system-x86_64 -m 64G \
     -object memory-backend-file,id=mem0,size=64G,mem-path=/dev/hugepages,share=on,prealloc=on \
     -numa node,memdev=mem0 -chardev socket,id=s0,path=/var/tmp/vhost.0,reconnect=3 \
     -device vhost-user-blk-pci,chardev=s0,num-queues=4,queue-size=1024,packed=on
   ```
2. **跨进程投递大页 `fd`**：QEMU 经 `AF_UNIX` 发送 `VHOST_USER_SET_MEM_TABLE` 消息，消息体携带各内存段 `GPA`、长度与偏移，并在 `msg_control` 中以 `SCM_RIGHTS` 附带底层大页文件的 `fd`；内核自动在 SPDK 进程描述符表中安装指向同一共享大页 `inode` 的新文件描述符 [[7]](https://www.qemu.org/docs/master/interop/vhost-user.html)。
3. **死循环轮询与端到端零拷贝 DMA**：SPDK 对该 `fd` 执行 `mmap(MAP_SHARED)` 将整片客户机内存映射进自身地址空间。绑死物理核的 SPDK Reactor（或 OVS PMD）线程以 **`100%`** 占核率忙轮询共享环，扫到新描述符后仅做一次指针加法 `spdk_hva = mmap_base + (gpa - region_gpa)`，直接把该大页预固定的物理总线地址填入物理 NVMe 队列的 `PRP / SGL` 槽位，由 NVMe 盘经 PCIe DMA 原地写入客户机内存——全程宿主机 CPU **`0 次拷贝`**、零系统调用、零中断 [[8]](https://spdk.io/doc/vhost.html)。

### 2.3 轮询核排队算术与 `reconnect / inflight` 断连自愈

`vhost-user` 将 `4 KiB` 随机读均值延迟压至 **`3.0–4.0 μs`（典型 `3.5 μs`）**，单守护进程峰值达 **`2.0M–2.4M`** IOPS（`python3 tools/arith.py iops 2400000 4 8` 复算 `2.4M IOPS` 对应 `9375.0 MiB/s`、均值 `3.3 μs`），但生产落地须严控两项风险：

- **`100%` 忙轮询核的真实水位与排队发散**：`2–8 核` 轮询专核在 `top` 中恒为 **`100%`**，必须改查 OVS `pmd-rxq-show` 的 `processing cycles` 或 SPDK `framework_get_reactors` 的 `busy` 占比。一旦有效繁忙度达 `80%`，按 `M/M/1` 算术（`python3 tools/arith.py mm1 3.5 80`），`3.5 μs` 服务时间会叠加 **`14.0 μs`** 排队等待，驻留延迟飙至 **`17.5 μs`**！
- **守护进程升级断连自愈（`reconnect=3` + `inflight`）**：用户态 `spdk_tgt` / `ovs-vswitchd` 热升级或崩溃重启会关闭 `AF_UNIX` 连接。若 QEMU 未配自动重连，队列永久停摆，客户机读写进程卡入 `D` 状态并在 **`30 s`** 块层超时后使文件系统保护性只读！生产环境必须双管齐下 [[10]](https://docs.openvswitch.org/en/latest/topics/dpdk/vhost-user/) [[20]](https://www.qemu.org/docs/master/interop/vhost-user-blk.html)：一是配 `-chardev socket,...,reconnect=3`（或 OVS `dpdkvhostuserclient` 模式）自动重握手；二是启用 `VHOST_USER_PROTOCOL_F_INFLIGHT_SHMFD` 共享内存区，实时标记已取走未完成的在途块请求，供新进程在 **`4 s`** 内扫描重放实现零报错热升级。

## 第 3 章 · 硬件直通与可组合切分：VFIO、SR-IOV 到 vDPA

要在省去宿主机 `2–8 核` 轮询税的同时逼近物理裸卡延迟，就必须让 PCIe 外设跨过宿主机软件栈直通虚拟机。

### 3.1 Linux `VFIO` 安全用户态驱动与 `IOMMU Group` 原子边界

Linux **`VFIO`（Virtual Function I/O）** 通过 `Container → Group → Device` 三层模型依托硬件 IOMMU（VT-d / AMD-Vi / SMMU，详见 [SYS-06](./06-numa-pcie-iommu.md)）兑现多租户安全直通 [[11]](https://docs.kernel.org/driver-api/vfio.html)：

1. **`IOMMU Group` 不可拆分铁律**：若多功能网卡各端口之间或未开启 **PCIe ACS** 的桥下游设备之间可内部直接发起 P2P 读写而绕过根复合体 IOMMU，留给宿主机的兄弟设备便可能沦为恶意虚机的 DMA 跳板。内核扫描拓扑时将缺乏 ACS 隔离的功能归入同一 `/sys/kernel/iommu_groups/<N>/`；`VFIO` 强制要求**同组内所有非桥设备全部解绑宿主机原生驱动并绑定 `vfio-pci`**，否则直通必报 `group is not viable (EBUSY)` [[11]](https://docs.kernel.org/driver-api/vfio.html) [[21]](https://libvirt.org/pci-hotplug.html)。
2. **全量 `pin_user_pages` 锁死内存**：QEMU 调用 `ioctl(VFIO_IOMMU_MAP_DMA)` 将客户机全部 `GPA → HPA` 静态写入硬件 IOMMU 页表，并将所有客户机物理页永久锁在 RAM 中（禁用宿主机 Swap 换出与透明迁移）。因此含 `VFIO` 直通的虚机严禁内存超卖，且 QEMU `RLIMIT_MEMLOCK` 必须大于客户机 RAM 加 PCI BAR 空间，否则立报 `-ENOMEM`。

### 3.2 PCIe `SR-IOV`（`PF / VF`）硬件切分与 `Scalable IOV`

PCI-SIG **`SR-IOV`** 在单张物理网卡或 NVMe 芯片内用硬件切分出单个管理态**物理功能（`PF`）**与 `64–256` 个轻量级**虚拟功能（`VF`）** [[12]](https://pcisig.com/specifications/iov/single_root/)。每个 `VF` 拥有独立 `BDF` Requester ID、硬件队列 BAR 与 MSI-X 表，天然独占独立 `IOMMU Group`。将 `VF` 经 `vfio-pci` 直通虚机后，客户机原生 VF 驱动（如 `mlx5_core`、`iavf`）直接敲硬件门铃，经片上 eSwitch 转发并由 IOMMU 翻译 DMA——**宿主机转发耗核降为 `0 核`，`4 KiB` 均值延迟压至 `1.5–2.0 μs`，单卡峰值达 `4.5M–5.5M` IOPS**！面向千级微虚机高密切分场景，**`Scalable IOV`** 与 Linux **`VFIO mdev / iommufd`** 进一步省去静态 `VF` 配置空间，以轻量级可分配设备接口（`ADI`）配合 **`20-bit PASID`** 实现亚功能级 IOMMU 页表隔离 [[13]](https://www.intel.com/content/www/us/en/developer/articles/technical/introducing-intel-scalable-io-virtualization.html) [[14]](https://docs.kernel.org/driver-api/vfio-mediated-device.html)。

### 3.3 直通热迁移死结与 Linux `vDPA` 框架解耦

传统 `SR-IOV VF` 直通长期受困于两大短板 [[15]](https://www.redhat.com/en/blog/introduction-vdpa-kernel-framework)：一是客户机镜像强耦合特定厂商驱动（`iavf` / `mlx5_core`），跨代异构宿主机无法通用；二是**热迁移存在脏页与状态盲区**——网卡硬件 DMA 写客户机内存直接走 IOMMU 页表而绕过 CPU EPT 写保护，若强行热迁移，目的端内存将丢失迁移窗口期间由网卡写入的数据造成静默损坏，且 ASIC 内部队列状态黑盒难以跨卡恢复。按 `python3 tools/arith.py livemig 128 8 25 300` 核算：`128 GiB` 虚机在 `25 Gbps` 专网下首轮拷贝需 **`44.0 s`**，当网卡以 `8 Gbps` 持续 DMA 写脏内存（占带宽 **`32.0%`**）且停机窗口限 `300 ms`（最多传 **`894.1 MiB`**）时，缺失硬件脏页位图必致迁移失败或写坏内存。

Linux 内核 **`vDPA`（Virtio Data Path Acceleration）** 彻底弥合了这一裂痕 [[15]](https://www.redhat.com/en/blog/introduction-vdpa-kernel-framework)：智能网卡/DPU 在硬件层原生解析 OASIS 标准 `Split / Packed Virtqueue`（客户机仅装通用 `virtio` 驱动，稳态 `0 核` 宿主机开销），而慢速控制面经宿主机内核 `drivers/vdpa/` 拦截——热迁移时既可读取硬件 DMA 脏页日志导出标准队列游标，也可毫秒级切至软件阴影环（Shadow Virtqueue）平滑过渡，兼得直通性能与无感热迁移。

![五类虚拟化 I/O 路径在延迟、核开销与热迁移上的取舍](assets/08-virtio-vfio-offload/fig-06.svg)

## 第 4 章 · 云厂商新一代弹性裸金属架构：AWS Nitro、CIPU 与 DPU 硬件卸载

无论是内核态 `vhost`（耗宿主机 **`2–4 核`**）还是用户态 `vhost-user`（死绑 **`2–8 核`** 跑 `100%` 轮询），本质上仍在用宿主机昂贵的通用服务器 CPU 替租户搬运报文与存储块。跨入双路 `128–192` 核与 PCIe 5.0 时代后，软件定义数据面的资源扣留与裸金属隔离断层推动了专用 DPU 的诞生。

### 4.1 宿主机 `8%–16%`「虚拟化税」拆解与裸金属交付困局

在一台传统双路 `128` 核、`512 GiB` 内存的虚拟化宿主机上，平台侧必须硬性扣留可观的物理算力与内存禁止售卖 [[16]](https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html) [[19]](https://www.usenix.org/conference/atc20/presentation/zhang-xiantao)：

1. **虚拟交换与存储轮询专核**：支撑 VPC 隧道、有状态安全组流表的 OVS-DPDK 常驻独占 `4–8` 颗物理核；完成条带切分、CRC32C 校验与 AES-XTS 落盘加密的 SPDK `vhost-user-blk` 再独占 `4–8` 颗核。
2. **Hypervisor 与管理栈内存预留**：宿主机内核、QEMU 进程、DPDK/SPDK 缓冲大页池及巡检 Agent 合计吃掉整机 **`8%–16%`** 的物理核心（如 `128` 核机器硬扣 **`12` 颗物理核**，折合 `24` 个 `vCPU` 无法售卖）与 **`24–48 GiB`** 内存。
3. **裸金属交付断层**：当核心数据库、自建虚拟化或 AI 训练集群要求零虚拟化损耗的**物理裸金属（Bare Metal）**时，主板上没有 Hypervisor 与 OVS/SPDK 进程，传统装机不仅耗时数小时、无法热挂载云盘与弹性网卡，且租户拿走主板 `root` 权限后一旦恶意刷写 BIOS 或 BMC 固件，回收再分配时将引发跨租户固件投毒风险！

### 4.2 定制 PCIe DPU 卸载：硬件硬化 NVMe / Virtio 与统一裸金属底座

**AWS Nitro System** [[16]](https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html) [[17]](https://hc30.hotchips.org/)、**Azure SmartNIC（AccelNet）** [[18]](https://www.usenix.org/conference/nsdi18/presentation/firestone) 与阿里云 **CIPU（神龙架构）** [[19]](https://www.usenix.org/conference/atc20/presentation/zhang-xiantao) 给出了统一解法：**把网络转发、分布式存储客户端、加密校验、设备模拟与带外管控彻底剥离主板 CPU，整体下沉进插在主板 PCIe 槽位上的专用 DPU 卡**。其硬件架构由三大核心支点构成：

1. **PCIe 硬件模拟标准 NVMe 与 Virtio/ENA 外设**：DPU 插在主板 PCIe Gen5 `x16` 根复合体槽位上（按 `python3 tools/arith.py pcie 5 16` 复算，单向有效带宽 **`63.015 GB/s`**、双向 **`126.031 GB/s`**）。在 PCIe 总线枚举时，DPU 硬件状态机直接向主板伪装切分出数十个标准 `PF / VF` 外设——存储侧直接暴露为**标准硬件 NVMe 控制器**，主板 OS 用内核自带 `nvme.ko` 写提交队列门铃，DPU 片上 DMA 拉取 `4 KiB` 块并在硬件流水线内透明完成加密压缩发往远端存储网；网络侧暴露为兼容 `Packed Virtqueue` 的硬件 `vDPA` 或 ENA 队列，流表与隧道由片上 eSwitch 线速卸载。
2. **独立固件安全护栏芯片（如 Nitro Security Chip）**：主板上串联焊接独立安全微控制器，物理拦截通往 SPI Flash（UEFI BIOS）与 BMC 的 I2C/SMBus 总线 [[16]](https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html)。即便租户在裸金属 `Ring 0` 尝试刷写固件也会被硬件总线直接阻断；退租回收时 DPU 拉低主板复位线，由安全芯片度量校验固件哈希并擦除本地密钥，秒级交付洁净裸机。
3. **极简 Hypervisor 与零损耗弹性裸金属合一**：剥离庞杂的 QEMU 设备模拟与 OVS/SPDK 后，Nitro Hypervisor 退化为仅做 CPU `VT-x` 与静态大页 EPT 分区的极薄固件层（管理损耗 `<1%`，宿主机 I/O 转发占用 **`0 宿主机核`**），依靠 `SR-IOV + VFIO` 将 DPU 上的虚拟 NVMe/网卡 `VF` 直通虚机，把扣留的 **`12` 颗物理核**归还业务 [[17]](https://hc30.hotchips.org/)。当交付 `.metal` 裸金属实例时，DPU 引导主板直接跳过 Hypervisor 启动客户机 OS——客户机扫描 PCIe 总线看到的依然是 DPU 硬件呈现的云盘 NVMe 与 VPC 网卡，秒级发放、云盘热插拔及跨机挂载系统盘容灾体验与普通虚拟机完全一致 [[19]](https://www.usenix.org/conference/atc20/presentation/zhang-xiantao)！

### 4.3 五档路径均值与 `p99` 尾延迟基准对决

在单队列 **`QD=32`**、**`4 KiB`** 随机读口径下（企业级低延迟 NVMe 后端，低延迟在线存储红线设为 **`5.0 μs`**），五档路径呈现鲜明阶梯：

- **QEMU 纯软件全模拟**：同步重型 `VM-Exit` 叠加锁争用，均值 **`35–50 μs`**、峰值 **`80k–180k`** IOPS、耗 **`4–6 核`**，`p99` 尾延迟高达 **`68.0 μs`**；
- **内核态 `vhost-blk`**：省去 QEMU 切换，均值 **`10–15 μs`**、峰值 **`400k–600k`** IOPS、耗 **`2–4 核`**，受宿主机 CFS 抢占与软中断干扰，`p99` 仍停在 **`20.0 μs`**；
- **SPDK `vhost-user`**：共享大页零拷贝加专核 **`100%`** 忙轮询，均值 **`3.0–4.0 μs`**、峰值 **`2.0M–2.4M`** IOPS、`p99` 降至 **`4.2 μs`**，代价是宿主机常驻牺牲 **`2–8 核`**；
- **DPU 硬件卸载（`vDPA` / 硬件 NVMe）**：PCIe 硬件直驱队列隔绝宿主机抖动，均值 **`1.8–2.5 μs`**（典型 **`1.8 μs`**）、单卡峰值 **`4.0M–5.0M`** IOPS（典型 **`5.0M IOPS`**）、占 **`0 宿主机核`**，`p99` 压至 **`3.6 μs`**——较内核态 `vhost-blk` 的 `20.0 μs` 整整压低 **`82%`**，同时保住标准接口热迁移；
- **SR-IOV VF 本地盘直通**：均值 **`1.5–2.0 μs`**、峰值 **`4.5M–5.5M`** IOPS、`p99` 仅 **`2.1 μs`**，逼近裸盘极限但受限于厂商驱动耦合。

![DPU 硬件卸载较内核 vhost 压低 82% 尾延迟并归还宿主机核](assets/08-virtio-vfio-offload/fig-07.svg)

## 第 5 章 · 生产环境公开故障复盘

虚拟化 I/O 跨越客户机驱动、共享大页、宿主机轮询进程、IOMMU 页表与 PCIe 桥片，以下复盘三起典型公开生产事故。

### 5.1 事故一：`vhost-user-blk` 热升级漏配 `reconnect` 与 `inflight` 致整机虚机只读

**故障现象**：某集群采用 QEMU + SPDK `vhost-user-blk` 承载数据库云盘。变更窗口内工程师热重启宿主机 `spdk_tgt` 进程：SPDK 在 **`0 s`** 收到信号、**`2 s`** 退出停机、**`5 s`** 重扫大页恢复监听，宿主机监控显示 `5 s` 恢复正常。然而第 **`30 s`** 起，宿主机上 `16` 台虚机集中报 `blk_update_request: I/O error, dev vdb`，第 **`35 s`** 文件系统全部触发 `Remounting filesystem read-only` 挂死，最终被迫硬重启虚机恢复 [[8]](https://spdk.io/doc/vhost.html) [[20]](https://www.qemu.org/docs/master/interop/vhost-user-blk.html)。

![未配 reconnect 致 vhost-user 重启后虚机超过 30 s 永久只读](assets/08-virtio-vfio-offload/fig-08.svg)

**根因与修复**：
1. **断连未重拨**：历史 XML 生成的 `-chardev socket,path=/var/tmp/vhost.0` 漏配 `reconnect`。第 **`2 s`** `spdk_tgt` 退出关闭 `AF_UNIX` 套接字后，QEMU 收到 `HUP` 将设备置为断开且永不再调用 `connect()`；客户机读写线程全部卡入 `D` 状态，苦等满 Linux 块层默认 **`30 s`**（`30000 ms`）`io_timeout` 红线后返回 `-EIO` 触发文件系统只读保护。
2. **根治措施**：全量模板强制配置 `<reconnect enabled='yes' timeout='3'/>`（即 `reconnect=3`）并启用 `VHOST_USER_PROTOCOL_F_INFLIGHT_SHMFD` 在途请求共享区；开启后新 SPDK 进程在第 **`6 s`**（断连后 **`4 s`**）重握手并扫描 `inflight` 区重放未决 I/O，实现业务零报错热升级。存量漏配虚机在升级后端前一律先走热迁移疏散 [[10]](https://docs.openvswitch.org/en/latest/topics/dpdk/vhost-user/)。

### 5.2 事故二：SR-IOV / VFIO 直通撞上 `IOMMU Group` 混绑与 `memlock` 溢出

**故障现象**：交付双口 `100G` 网卡宿主机时，拟保留 `0000:65:00.0` 跑宿主机管理网，将 `0000:65:00.1` 与本地 NVMe 经 `VFIO` 直通给 `256 GiB` 内存虚机。首次拉起报 `group 31 is not viable (EBUSY)`；开 BIOS 隔离后二次拉起又报 `VFIO_IOMMU_MAP_DMA failed: Cannot allocate memory (-12)` 秒退 [[11]](https://docs.kernel.org/driver-api/vfio.html) [[21]](https://libvirt.org/pci-hotplug.html)。

**根因与修复**：
1. **未开 PCIe ACS 致同组混绑**：主板出厂关闭了 Root Port `ACS`，内核因无法拦截两网口间内部 P2P 转发而将其归入同一 `Group 31`；`0000:65:00.0` 仍绑着宿主机 `mlx5_core` 驱动，触发 `VFIO` 同组纯净度门禁拦截。
2. **`memlock` 漏算 PCI BAR 空间**：开启 BIOS `ACS`（或改用自带隔离的 SR-IOV `VF`）后，`VFIO_IOMMU_MAP_DMA` 需锁死整机 `256 GiB` RAM 外加 `1–4 GiB` 的 `64-bit MMIO BAR` 与固件映射区；管控层将 `RLIMIT_MEMLOCK` 死卡在恰好 `256 GiB`，导致最后一笔 DMA 映射触发 `-ENOMEM`。统一按 `Guest_RAM + 4 GiB`（或受控 Slice `LimitMEMLOCK=infinity`）放宽 `<memtune><hard_limit>` 并配 `iommu=pt` 后彻底根治 [[21]](https://libvirt.org/pci-hotplug.html)。

### 5.3 事故三：`virtio-net` 默认 `256` 浅环与单队列引发整点微突发丢包

**故障现象**：`16 vCPU` 网关虚机日常流量仅 `1.8 Gbps`、CPU 利用率 `<25%`，每逢整点促销脉冲便爆发大量 TCP 重传；客户机 `ip -s link` 中 `RX dropped` 为 `0`，但 `ethtool -S eth0` 中 `rx_no_buffer_count` 每秒暴涨数万 [[22]](https://www.redhat.com/en/blog/hands-vhost-net-do-or-do-not-there-no-try)。

**根因与修复**：宿主机 `vhost-net` 向客户机塞包时若发现 `RX Virtqueue` 描述符耗尽，直接在宿主机侧丢包并计入 `rx_no_buffer_count`。查验 `ethtool -g/-l` 发现两项出厂缺陷：一是默认 `rx_queue_size=256` 过浅，在整点 `1.2 Mpps` 微突发下仅够缓冲 **`213 μs`**，宿主机一次半毫秒调度延迟即灌满整环；二是 `Combined` 队列数为 `1`，所有软中断压在 `vCPU 0` 单核冲至 **`100%`**。宿主机配置 `<driver name='vhost' queues='8' rx_queue_size='1024' tx_queue_size='1024' packed='on'/>` 并在客户机固化 `ethtool -L eth0 combined 8 && ethtool -G eth0 rx 1024 tx 1024` 后，缓冲槽位扩至 `8192` 项，微突发丢包彻底归零。

## 第 6 章 · Runbook：虚拟化 I/O 瓶颈、VFIO 直通与 DPU 节点排障清单

遭遇虚机偶发丢包、块设备 `D` 状态卡死、`VFIO` 直通报错或宿主机轮询核异常时，按「客户机队列与驱动 → 宿主机转发线程与大页 → IOMMU Group 与物理 PCIe/DPU」三路逐项核查。

![按满环丢包、直通隔离与轮询核饱和三路定界虚拟化 I/O 故障](assets/08-virtio-vfio-offload/fig-09.svg)

- [ ] **1. 核查是否误配全模拟设备（`e1000` / `IDE`）**：客户机执行 `lspci -nnk` 与 `ethtool -i eth0`，宿主机执行 `perf kvm stat live -p <pid>`。**量化阈值**：出现 `e1000 / r8169 / ata_piix` 驱动，或单 `vCPU` 的 `MMIO + IO_INSTRUCTION` 引发 `VM-Exit > 50k/s`（超过 **`50k/s`**）。**处置动作**：确认客户机 `initramfs` 含 `virtio / nvme` 驱动后切换为半虚拟化或 DPU 卸载设备。
- [ ] **2. 排查 `virtio-net` 满环丢包与环深**：客户机执行 `ethtool -S eth0 | grep no_buffer` 与 `ethtool -g eth0`，宿主机对照 `virsh domifstat <dom> <vnet>`。**量化阈值**：`rx_no_buffer > 0` 持续增长，或当前环深仍为默认 **`256`**。**处置动作**：宿主机 XML 设 `rx_queue_size='1024' tx_queue_size='1024' packed='on'`，客户机执行 `ethtool -G eth0 rx 1024 tx 1024`。
- [ ] **3. 排查单队列软中断单核饱和**：客户机执行 `ethtool -l eth0` 与 `mpstat -P ALL 1 3`。**量化阈值**：多核虚机 `Current Combined` 为 `1`，业务高峰单核 `%soft` 冲至 `> 80%` 乃至 **`100%`**。**处置动作**：宿主机开启 `queues='N'`（`mq=on`），客户机执行 `ethtool -L eth0 combined N` 并核对 `/proc/interrupts` 中断均衡。
- [ ] **4. 核验 `ioeventfd`、`APICv` 与 `EVENT_IDX` 加速状态**：宿主机检查 `/sys/module/kvm_intel/parameters/enable_apicv`（AMD 查 `avic`）及 QEMU 队列协商位。**量化阈值**：`enable_apicv` 不为 `Y`，或缺失 `EVENT_IDX` 导致高吞吐门铃 `VM-Exit > 10k/s`。**处置动作**：移除人为关闭的 `ioeventfd='off' / event_idx='off'` 参数，开启硬件 APICv。
- [ ] **5. 监测宿主机内核 `vhost-<pid>` 线程饱和与节流**：宿主机执行 `ps -eLo pid,tid,psr,pcpu,comm | grep vhost-` 并查对应 cgroup `cpu.stat`。**量化阈值**：单 `vhost` 线程 `%CPU > 85%` 或 `nr_throttled` 递增。**处置动作**：扩充多队列派生多条 `vhost` 内核线程，并将其绑在与虚机 `vCPU` 同 Socket 的非受限核上。
- [ ] **6. 核查 OVS-DPDK / SPDK `100%` 轮询核真实繁忙度**：执行 `ovs-appctl dpif-netdev/pmd-rxq-show` 或 `spdk_rpc.py framework_get_reactors`。**量化阈值**：有效处理周期 `processing cycles`（或 `busy` 比例）**`> 75%–80%`**。**处置动作**：扩容 `pmd-cpu-mask` 或 Reactor 核数，执行 `pmd-rxq-rebalance` 重均衡队列，配 `isolcpus` 隔离杂音进程。
- [ ] **7. 审计 `vhost-user` 共享大页与 NUMA 亲和**：检查 `/sys/devices/system/node/node*/hugepages/`、`lstopo-no-graphics` 与 QEMU `memory-backend`。**量化阈值**：漏配 `share=on`，或虚机 **`2 MiB / 1 GiB`** 大页与网卡/轮询核跨 Socket 分布。**处置动作**：补齐 `share=on,prealloc=on`，将虚机 `vCPU`、大页内存池与轮询核严格对齐至外设所在 NUMA 节点。
- [ ] **8. 强制巡检 `vhost-user` 断连自愈（`reconnect` + `inflight`）**：执行 `ps -ef | grep qemu | grep vhost-user` 与 `virsh domblkstat <dom> vdb`。**量化阈值**：生产 `-chardev socket` 未配 **`reconnect=3`**（或未开 client 重连模式）。**处置动作**：全量模板补齐 `reconnect=3` 与 `inflight` 追踪；未配重连的存量宿主机升级后端前必须热迁移清空虚机。
- [ ] **9. 巡检 `VFIO` 直通设备的 `IOMMU Group` 隔离纯净度**：在宿主机执行脚本核查同组驱动绑定：
  ```bash
  for g in /sys/kernel/iommu_groups/*; do echo "Group ${g##*/}:"; \
    for d in $g/devices/*; do echo "  $(lspci -nns ${d##*/}) -> $(basename $(readlink -f $d/driver 2>/dev/null || echo none))"; done; done
  ```
  **量化阈值**：目标直通所在 Group 内存在未绑 `vfio-pci` 的非桥兄弟设备（引发 `EBUSY`）。**处置动作**：BIOS 开启 PCIe `ACS` 拆组、改用独立 Group 的 SR-IOV `VF`，或将同组闲置功能一并绑定 `vfio-pci`。
- [ ] **10. 核查 `VFIO` 虚机 `memlock` 锁页上限与物理内存余量**：执行 `prlimit --pid $(pidof qemu-system-x86_64) --memlock` 与 `free -g`。**量化阈值**：`memlock < Guest_RAM + 4 GiB`（触发 `MAP_DMA -ENOMEM`）或开启了宿主机内存超卖。**处置动作**：调高 `<memtune><hard_limit>` 至 `RAM + 4 GiB`（或 `infinity`），并将直通节点 `ram_allocation_ratio` 锁为 `1.0`。
- [ ] **11. 审计 `SR-IOV VF` 二层防欺骗与硬件限速**：宿主机执行 `ip link show dev <pf_iface>`。**量化阈值**：多租户 `VF` 处于 `spoofchk off`、`trust on` 或 `max_tx_rate 0` 无上限态。**处置动作**：统一执行 `ip link set <pf> vf <id> spoofchk on trust off max_tx_rate <Mbps>` 并固化 `sriov_numvfs` 启动脚本。
- [ ] **12. 巡检 DPU / `vDPA` 节点 PCIe 链路速率与硬件状态**：执行 `sudo lspci -vvv -s <BDF> | grep -E 'LnkCap|LnkSta|UESta'` 及 `vdpa dev show -jp`。**量化阈值**：`LnkSta` 低于标称 PCIe **`Gen5`** 速率/宽度（如从 `63.015 GB/s` 降级）或 `UESta` 非零。**处置动作**：排空节点，检查 DPU 辅助供电与金手指槽位，并拉取 DPU 带外控制面日志排查固件异常或过温降频。

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：理解 `Split / Packed` 环背后的 `64 B` 缓存行 MESI 一致性弹跳代价。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：掌握 `vhost-user` 依赖的 `2 MiB / 1 GiB` 大页池分配与锁页机制。
- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：衔接客户机 `blk-mq` 多队列映射与 `30 s` 块层超时熔断链路。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：夯实 PCIe 5.0 带宽、IOMMU 页表、`passthrough=1` 与 ACS 隔离底座。
- 📎 [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：对照 `VM-Exit` 成本、二维 EPT 页表与预拷贝热迁移收敛算术。
- 📎 [SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)：看 Kata 与 Firecracker 如何裁剪极简 `virtio-mmio / vhost-user-fs` 支撑安全容器。
- 📎 [SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)：扩展至 8 卡 GPU 与 8 张 `400G` RDMA 网卡整机直通拓扑。
- 📎 [`SRE-Network` NET-08｜云网络虚拟化：Overlay 隧道、BGP EVPN、OVS-DPDK 与 DPU 流表卸载](https://zyaochen.github.io/sre-network/08-overlay-evpn-dpu/)：补齐跨机 VXLAN/Geneve 封装、Conntrack 状态卸载与硬件 eSwitch 流表细节。

## 参考文献

[1] Rusty Russell. virtio: Towards a De-Facto Standard For Virtual I/O Devices (ACM SIGOPS Operating Systems Review, Vol. 42, Issue 5, 2008) [https://doi.org/10.1145/1400097.1400108](https://doi.org/10.1145/1400097.1400108)

[2] OASIS Open. Virtual I/O Device (VIRTIO) Version 1.2 Committee Specification 01 (OASIS Standard, 2022) [https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html)

[3] Eugenio Pérez Martín & Jason Wang. Deep Dive into Virtio-networking and vhost-net (Red Hat Developer Blog, 2019) [https://www.redhat.com/en/blog/deep-dive-virtio-networking-and-vhost-net](https://www.redhat.com/en/blog/deep-dive-virtio-networking-and-vhost-net)

[4] Jens Freimann, Maxime Coquelin & Jason Wang. Virtqueues and virtio ring: How the data travels & Packed Virtqueue Layout (Red Hat Developer Blog, 2020) [https://www.redhat.com/en/blog/virtqueues-and-virtio-ring-how-data-travels](https://www.redhat.com/en/blog/virtqueues-and-virtio-ring-how-data-travels)

[5] Linux Kernel Organization. The Definitive KVM (Kernel-based Virtual Machine) API Documentation: ioeventfd & irqfd (2024) [https://docs.kernel.org/virt/kvm/api.html](https://docs.kernel.org/virt/kvm/api.html)

[6] Nadav Har'El, Abel Gordon, Alex Landau, Muli Ben-Yehuda, Avishay Traeger & Razya Ladelsky. Efficient and Scalable Paravirtual I/O System (USENIX ATC, 2012) [https://www.usenix.org/conference/atc12/technical-sessions/presentation/harel](https://www.usenix.org/conference/atc12/technical-sessions/presentation/harel)

[7] QEMU Project. Vhost-user Protocol Specification (QEMU Interoperability Documentation, 2024) [https://www.qemu.org/docs/master/interop/vhost-user.html](https://www.qemu.org/docs/master/interop/vhost-user.html)

[8] Storage Performance Development Kit (SPDK). SPDK vhost Target Architecture & Shared Hugepages Guide (SPDK Documentation, 2024) [https://spdk.io/doc/vhost.html](https://spdk.io/doc/vhost.html)

[9] Ziye Yang et al. SPDK: A Development Kit to Build High Performance Storage Applications (IEEE CloudCom, 2017) [https://doi.org/10.1109/CloudCom.2017.14](https://doi.org/10.1109/CloudCom.2017.14)

[10] Open vSwitch Project. Open vSwitch with DPDK: vHost User Ports & Client-Mode Reconnect (Open vSwitch Documentation, 2024) [https://docs.openvswitch.org/en/latest/topics/dpdk/vhost-user/](https://docs.openvswitch.org/en/latest/topics/dpdk/vhost-user/)

[11] Linux Kernel Organization. VFIO - "Virtual Function I/O" User-Level Driver Framework Documentation (2024) [https://docs.kernel.org/driver-api/vfio.html](https://docs.kernel.org/driver-api/vfio.html)

[12] PCI-SIG. Single Root I/O Virtualization and Sharing Specification Revision 1.1 (PCI-SIG Consortium, 2010) [https://pcisig.com/specifications/iov/single_root/](https://pcisig.com/specifications/iov/single_root/)

[13] Intel Corporation. Introducing Intel Scalable I/O Virtualization (Scalable IOV) Technical Specification (2018) [https://www.intel.com/content/www/us/en/developer/articles/technical/introducing-intel-scalable-io-virtualization.html](https://www.intel.com/content/www/us/en/developer/articles/technical/introducing-intel-scalable-io-virtualization.html)

[14] Linux Kernel Organization. VFIO Mediated Device (mdev) Framework Documentation (2024) [https://docs.kernel.org/driver-api/vfio-mediated-device.html](https://docs.kernel.org/driver-api/vfio-mediated-device.html)

[15] Jason Wang & Maxime Coquelin. Introduction to vDPA (Virtio Data Path Acceleration) Kernel Framework (Red Hat Blog, 2020) [https://www.redhat.com/en/blog/introduction-vdpa-kernel-framework](https://www.redhat.com/en/blog/introduction-vdpa-kernel-framework)

[16] Amazon Web Services. The Security Design of the AWS Nitro System (AWS Architecture & Security Whitepaper, 2022) [https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html](https://docs.aws.amazon.com/whitepapers/latest/security-design-of-aws-nitro-system/security-design-of-aws-nitro-system.html)

[17] Anthony Liguori. The Nitro Project: Next Generation AWS Infrastructure (Hot Chips 30 Symposium Keynote, 2018) [https://hc30.hotchips.org/](https://hc30.hotchips.org/)

[18] Daniel Firestone et al. Azure Accelerated Networking: SmartNICs in the Public Cloud (USENIX NSDI, 2018) [https://www.usenix.org/conference/nsdi18/presentation/firestone](https://www.usenix.org/conference/nsdi18/presentation/firestone)

[19] Xiantao Zhang, Xiao Zheng, Zhi Wang, Hang Yang, Yibin Shen & Xin Long. High-Density Multi-Tenant Bare-Metal Cloud (USENIX ATC, 2020) [https://www.usenix.org/conference/atc20/presentation/zhang-xiantao](https://www.usenix.org/conference/atc20/presentation/zhang-xiantao)

[20] QEMU Project. Vhost-user-blk & Inflight I/O Shared Memory Tracking Specification (QEMU Documentation, 2024) [https://www.qemu.org/docs/master/interop/vhost-user-blk.html](https://www.qemu.org/docs/master/interop/vhost-user-blk.html)

[21] Libvirt Project. PCI Passthrough with VFIO, IOMMU Groups & Memlock Configuration Guide (Libvirt Documentation, 2024) [https://libvirt.org/pci-hotplug.html](https://libvirt.org/pci-hotplug.html)

[22] Eugenio Pérez Martín & Jason Wang. Hands on vhost-net: Queue Sizing, rx_no_buffer_count & Multi-Queue Tuning (Red Hat Blog, 2020) [https://www.redhat.com/en/blog/hands-vhost-net-do-or-do-not-there-no-try](https://www.redhat.com/en/blog/hands-vhost-net-do-or-do-not-there-no-try)

---

上一篇：[SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md) · [目录](./README.md) · 下一篇：[SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md)
