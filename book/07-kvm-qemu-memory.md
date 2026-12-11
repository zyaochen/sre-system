# SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛

> **一句话**：云虚机里的每颗 vCPU 在宿主机内核眼里只是一个普通 `pthread` 线程，客户机 `top` 看似空闲却响应迟缓，往往源于宿主机超卖推高 `%st`（Steal Time）、模拟设备触发 `5–20 μs` 重量级 `VM-Exit`、锁持有者被抢占引发自旋退化，或 `4` 级客户机页表叠 `4` 级 EPT 在 TLB 未命中时制造 `24` 次（`5` 级页表下达 `35` 次）二维页表遍历惩罚；穿透 `VMX` 双模式、二维 MMU、硬件直投中断与热迁移脏页收敛算术，才能守住虚拟化底座的确定性延迟。
>
> 🎯 **这篇文档解决什么问题**：把核心数据库、缓存与低延迟 RPC 搬上云主机或自建 KVM 集群后，SRE 常撞见两层视图割裂的盲区——客户机 `%usr` 不足 `40%` 且磁盘空闲，P99 延迟却周期性翻倍；`128 GiB` 大内存 JVM 或 PostgreSQL 迁入同规格虚机后吞吐跌落 `20%–35%`；宿主机维护批量发起在线热迁移时，高写入 Redis 持续数十分钟不收敛并在切流窗口秒级断连。本篇自底向上拆解 KVM 与 QEMU 协同分工、轻重两类 `VM-Exit`、二维页表（EPT/NPT）访存放大与双侧大页、`APICv` 中断直投及热迁移收敛边界。
>
> 使用方式：第 1 章剖析 `VMX` 双模式、VMCS、轻重 `VM-Exit`、锁持有者抢占（LHP）与 `%st` 真相；第 2 章推导四层地址映射、`24` 与 `35` 次二维页表算术、双侧大页及 `Virtio-Balloon / KSM` 超卖风险；第 3 章拆解从软件 `IOAPIC` 双重陷入到 `APICv` 投递中断的零陷入路径；第 4 章复算 `128 GiB` 虚机热迁移收敛与兜底策略；第 5 章复盘三起典型故障。线上排障可直接翻至第 6 章执行 12 项量化 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **KVM 终结了 Type-1 与 Type-2 之争，每颗 vCPU 是受宿主机 CFS/EEVDF、cgroups 与 NUMA 支配的普通 `pthread` 线程**。借力 Intel VT-x / AMD-V 硬件双模式，客户机内核直接跑在 `VMX Non-Root Ring 0`，免除二进制翻译与特权级压缩 [[1]](https://www.kernel.org/doc/ols/2007/ols2007v1-pages-225-230.pdf) [[3]](https://doi.org/10.1145/1168857.1168860)；宿主机超卖或突发实例积分（CPU Credit）耗尽时，vCPU 排队等核时长经 `MSR_KVM_STEAL_TIME` 暴露为客户机 `mpstat` 的 `%steal`（`%st > 2%` 即需告警介入）[[5]](https://docs.kernel.org/virt/kvm/index.html) [[20]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html)。
- **`VM-Exit` 分内核快路径与用户态慢路径两档，耗时相差十倍，高频陷入与锁持有者抢占（LHP）是虚机抖动主因**。`kvm-intel.ko` 在宿主机 `Ring 0` 闭环的轻量级陷入（`CPUID`、`MSR`、`EPT_VIOLATION`）约 `0.5–1.5 μs`；退回用户态 QEMU 争抢大锁模拟寄存器的重量级陷入高达 `5–20 μs` [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[6]](https://www.qemu.org/docs/master/system/introduction.html)。单核非空闲 `VM-Exit > 50,000/s` 或持自旋锁 vCPU 被抢占会直接引爆尾延迟尖刺 [[7]](https://web.archive.org/web/20120714103352/http://xen.org/files/xensummitboston08/LHP.pdf)。
- **硬件二维页表（EPT/NPT）消除了改写页表的陷入，却将单次 TLB 未命中的最坏访存放大至 `24` 次（`5` 级页表下达 `35` 次）**。`4` 级客户机页表叠 `4` 级 EPT 最坏触发 $`G \times H + G + H = 4 \times 4 + 4 + 4 = 24`$ 次内存访问（裸机仅 `4` 次）[[9]](https://doi.org/10.1145/1346281.1346286)。双侧对齐 `2 MiB` 或 `1 GiB` 静态 `hugetlbfs` 大页可将最坏访存压回 `15` 次或 `8` 次；开启 `Virtio-Balloon` 或 `KSM` 则会劈裂大页并引入跨租户侧信道泄露 [[12]](https://docs.kernel.org/admin-guide/mm/ksm.html) [[13]](https://doi.org/10.1145/1972551.1972552)。
- **无 `APICv / AVIC` 硬件中断加速时，每次收包与写 `EOI` 至少付两次 `VM-Exit`**。开启 Intel `APICv` 与投递中断（Posted Interrupts）后，IOMMU 原子置位 `64 B` 描述符位图并发核间通知向量，让运行态 vCPU 以 `0` 次 `VM-Exit` 完成中断响应与虚拟 `EOI` 清理 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)。
- **在线热迁移（Pre-Copy）收敛取决于「写脏速率 / 迁移带宽」比值，写脏超限将陷入死循环**。`128 GiB` 虚机走 `25 Gbps` 专线首轮需 `43.98 s`（`300 ms` 停机窗口上限搬运 `894.1 MiB`）；`4 Gbps` 低写脏（占链路 `16.0%`）第 `4` 轮即可收敛，而 `28 Gbps` 高写脏（达链路 `112.0%`）永不收敛，须靠 `Multifd`、`Auto-Converge` 或评估源机掉电风险的 `Post-Copy` 兜底 [[15]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines) [[17]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)。

本篇将四个核心维度锚定到虚拟化边界：执行与调度穿透 `VMX` 切换、vCPU 排队产生的 `%st` 与 `PLE / pvqspinlock` 锁协作；地址与容量量化四层映射、`24 / 35` 次二维遍历、TDP MMU 与气球/KSM 超卖代价；持久化与吞吐复算热迁移脏页带宽争用与停机窗口；隔离与护栏给出物理绑核、双侧静态大页、禁用 `KSM` 与安全迁移水线。

![KVM 把 vCPU 还原为普通线程，靠硬件双模式免除二进制翻译](assets/07-kvm-qemu-memory/fig-01.svg)

| 章节 | 回答的线上问题 | 核心硬件与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · KVM/QEMU 与 VM-Exit | 为何客户机 CPU 不满却卡顿？`%st` 与高频陷入从哪来？ | `VMX` 双模式、VMCS、轻重 `VM-Exit`、PLE/LHP | `mpstat`、`perf kvm stat live` |
| 第 2 章 · EPT 页表与内存超卖 | 为何同规格大内存 DB 上云后吞吐跌三成且偶发毛刺？ | `2D Page Walk`、TDP MMU、双侧大页、Balloon/KSM | `perf stat -e dTLB-load-misses` |
| 第 3 章 · 中断虚拟化加速 | 高包率收发为何烧光宿主机内核态算力？ | 虚拟 `IOAPIC`、`APICv`、`64 B` PID 投递中断 | `kvm_stat`、`/sys/.../enable_apicv` |
| 第 4 章 · 在线热迁移收敛算术 | 为何热迁移卡在 `99%` 数十分钟并在最后关头断连？ | Dirty Ring/PML、Pre-Copy、`Multifd`、`Post-Copy` | `virsh domjobinfo`、`virsh migrate` |
| 第 5–6 章 · 事故复盘与 Runbook | 虚机抖动怎样在十分钟内分清客户机内部还是宿主机锅？ | 四路定界决策树 + 12 项量化排障清单 |Guest `mpstat` + Host `perf kvm` |

## 第 1 章 · KVM/QEMU 软硬协同模型与 VM-Exit / Steal Time 机制

传统教材习惯把虚拟化管理器（Hypervisor）硬切成 Type-1（裸金属型，如早期 Xen、ESXi）与 Type-2（宿主型，如 Workstation、VirtualBox）。2007 年合入 Linux `2.6.20` 的 KVM（Kernel-based Virtual Machine）终结了这场二元争论——加载 `kvm.ko` 与 `kvm-intel.ko` / `kvm-amd.ko` 后，Linux 内核自身直接成为运行在最高特权级的 Hypervisor，同时完整复用内核成熟的进程调度器、NUMA 内存管理与 cgroups 隔离机制 [[1]](https://www.kernel.org/doc/ols/2007/ols2007v1-pages-225-230.pdf) [[5]](https://docs.kernel.org/virt/kvm/index.html)。

### 1.1 Type-1 与 Type-2 之争的终结：Intel VT-x 双模式与 vCPU 线程本质

x86 架构早期曾违背 1974 年 Popek 与 Goldberg 可虚拟化定理（所有敏感指令都必须是特权指令）[[2]](https://doi.org/10.1145/361011.361073)：`SGDT`、`SIDT`、`SMSW`、`POPF` 等 17 条「敏感但非特权」指令在把客户机内核挤到 `Ring 1`（特权级压缩 Ring Compression）时不会触发异常，导致客户机读回错误状态。第一代虚拟化只能靠动态二进制翻译（Binary Translation）在运行期改写指令流，或像 Xen PV 那样侵入修改客户机内核源码改调 `Hypercall` [[3]](https://doi.org/10.1145/1168857.1168860)。

Intel VT-x（与 AMD-V）在 `Ring 0`–`Ring 3` 之外正交引入两套硬件模式，从硅片层消除了这一包袱 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)：

1. **VMX Root Operation（根模式）**：宿主机内核与 KVM 跑在 `VMX Root Ring 0`，QEMU 跑在 `VMX Root Ring 3`，掌控真实物理资源。
2. **VMX Non-Root Operation（非根模式）**：未经修改的客户机内核直接跑在 `VMX Non-Root Ring 0`，应用跑在 `VMX Non-Root Ring 3`。算术与访存指令原生直跑；仅当触碰硬件位图预设的敏感动作（`CPUID`、敏感 `MSR`、未映射物理页或 `VMCALL`）才自动触发 VM-Exit 陷入 `VMX Root Ring 0`，处理完毕经 VM-Entry（`VMLAUNCH` / `VMRESUME`）返回。

在此之上，Linux 6.6 `virt/kvm` 与用户态 QEMU 采用极简分工 [[5]](https://docs.kernel.org/virt/kvm/index.html) [[6]](https://www.qemu.org/docs/master/system/introduction.html)：一台 `16` 核、`128 GiB` 虚机对应宿主机上一个 `qemu-system-x86_64` 进程，其「物理内存」只是该进程 `mmap()` 申请的虚拟地址区间；每颗 vCPU 只是 QEMU 进程内的一个普通 Linux `pthread` 线程（独立 `task_struct`），在循环中调用 `ioctl(vcpu_fd, KVM_RUN, 0)` 切入非根态，旁路辅以 `iothread` 与 `vhost-net` 内核线程（见 [SYS-08](./08-virtio-vfio-offload.md)）。

认清「vCPU 即普通 `pthread`」，便抓住了第一条排障原则：每颗 vCPU 都受宿主机 CFS/EEVDF 调度（[SYS-02](./02-process-scheduler.md)）、cgroups 配额（[SYS-11](./11-cgroups-v2-psi.md)）与跨路 NUMA 拓扑（[SYS-06](./06-numa-pcie-iommu.md)）硬约束；未做 `vcpupin` 绑核时，vCPU 线程跨插槽漂移会让客户机以为连续的本地内存瞬间退化为 `140 ns` 远端访存。

### 1.2 VMCS 现场保存与轻重两类 VM-Exit 开销鸿沟（0.5–1.5 μs vs 5–20 μs）

Intel VT-x 为每颗活跃 vCPU 配有一块物理地址 `4 KiB` 对齐的 VMCS（Virtual Machine Control Structure），经 `VMPTRLD` 激活并由 `VMREAD / VMWRITE` 读写 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)，内含 Guest-State Area（自动保存恢复客户机 `CR0/3/4`、`RIP/RSP/RFLAGS`、段寄存器）、Host-State Area（宿主机 `CR3` 与入口 `kvm_vmx_exit_handlers`）、VM-Execution Control Fields（`HLT/PAUSE` 拦截、`MSR Bitmap`、`EPTP` 与 `VPID`）、VM-Exit/Entry Control Fields 及记录精确退出码的 VM-Exit Information Fields（如 `10` `CPUID`、`12` `HLT`、`30` `IO_INSTRUCTION`、`48` `EPT_VIOLATION`）。

同样一次 `VM-Exit`，按能否在内核态闭环分化出耗时相差十倍的两条路径 [[5]](https://docs.kernel.org/virt/kvm/index.html) [[6]](https://www.qemu.org/docs/master/system/introduction.html)：

![轻重两类 VM-Exit 耗时差十倍，退回用户态 QEMU 最昂贵](assets/07-kvm-qemu-memory/fig-02.svg)

- **路径 A：Lightweight VM-Exit（轻量级陷入，经验量级 `0.5–1.5 μs`）**。执行 `CPUID`、读写内核托管 `MSR`、触发 `EPT_VIOLATION` 缺页或访问内核态虚拟中断控制器（In-kernel `irqchip`）时，硬件写 VMCS 切入 `VMX Root Ring 0`（硅片切换约 `400–900` 周期），`vcpu_enter_guest()` 在宿主机内核原地处理后直接 `VMRESUME` 返回，单次稳定在 `0.5–1.5 μs`。
- **路径 B：Heavyweight VM-Exit（重量级陷入，经验量级 `5–20 μs`）**。读写传统全模拟硬件（模拟 `e1000` 网卡、IDE、串口 `/dev/ttyS0` `0x3f8` 端口）的 PIO/MMIO 时，KVM 内核将原因写入共享页 `struct kvm_run`，令 `ioctl(KVM_RUN)` 退回宿主机 `Ring 3` 的 QEMU 进程；QEMU 争抢全局互斥锁 BQL（Big QEMU Lock）模拟寄存器并执行宿主机系统调用后，再重调 `ioctl(KVM_RUN)` 返回客户机，往返耗时涨至 `5–20 μs`。生产高吞吐虚机因此应改用 Virtio 共享环与 `vhost` 异步机制（见 [SYS-08](./08-virtio-vfio-offload.md)）。

### 1.3 perf kvm stat 现场解剖、PLE 锁持有者抢占与 %st（Steal Time）飙高根因

线上遭遇虚机莫名卡顿，盲目在客户机里抓火焰图往往只能看到业务函数甚至普通的自旋锁指令平白变慢。此时若有宿主机权限，第一把手术刀应当是 `perf kvm stat live`（或按 PID 采样 `perf kvm stat record -p <qemu_pid> sleep 10 && perf kvm stat report`），它挂载 `kvm:kvm_exit` 与 `kvm:kvm_entry` 静态 tracepoint，实时统计每一类退出原因的频率与内核滞留微秒数 [[19]](https://man7.org/linux/man-pages/man1/perf-kvm.1.html)：

```bash
# 在宿主机上针对目标虚机进程实时观测 5 秒窗口内的 VM-Exit 分布
$ sudo perf kvm stat live -d 5 -p $(pgrep -f "guest=prod-order-db")

Analyze events for pid(s) 48291, all VCPUs:

             VM-EXIT    Samples  Samples%     Time%    Min Time    Max Time         Avg time
                 HLT      18420    14.20%    98.31%      2.10us   9984.30us    312.40us ( +-   4.12% )
   PAUSE_INSTRUCTION      76510    58.98%     0.75%      0.48us     42.60us      0.57us ( +-   1.05% )
       EPT_VIOLATION      14890    11.48%     0.24%      0.85us    186.40us      0.93us ( +-   3.40% )
           MSR_WRITE      11240     8.66%     0.08%      0.39us      4.20us      0.41us ( +-   0.88% )
  EXTERNAL_INTERRUPT       6980     5.38%     0.05%      0.42us      8.90us      0.46us ( +-   1.20% )
      IO_INSTRUCTION       1680     1.30%     0.57%      6.20us     38.50us     19.85us ( +-   5.60% )

Total Samples:129720, Total events handled time:5853033.60us.
```

读懂这份面板要避开三个经典误区，并揪出两类生产顽疾：

1. **`HLT` 占超 `98%` `Time%` 属正常空闲**。客户机核心无任务执行 `HLT` 时，KVM 调用 `kvm_vcpu_block()` 挂起线程直至中断唤醒；关键隐患是非 `HLT` 退出率突破单核 `50,000/s`，或 `IO_INSTRUCTION / MMIO` 均值超 `19.85 μs`。
2. **`PAUSE_INSTRUCTION` 上涨（占比 `58.98%`）：超卖诱发的锁持有者抢占（LHP）** [[7]](https://web.archive.org/web/20120714103352/http://xen.org/files/xensummitboston08/LHP.pdf)。CPU 超卖时，持自旋锁的 `vCPU 0` 耗尽时间片被抢占下核，等锁的 `vCPU 1..15` 却占住物理核死循环执行 `PAUSE`，反而饿死待调度的 `vCPU 0`。Intel VT-x PLE（Pause-Loop Exiting）在连续 `PAUSE` 间隔小于 `ple_gap`（`128` 周期）且累计超 `ple_window`（`4096` 周期）时强制触发陷入，由 `kvm_vcpu_on_spin()` 调 `yield_to()` 把核让给持锁兄弟线程 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[5]](https://docs.kernel.org/virt/kvm/index.html)；Linux 客户机开启半虚拟化自旋锁 `pvqspinlock`（可在客户机 `dmesg` 中确认 `PV spinlocks enabled`）后，等锁超限执行 `HLT` 睡眠，解锁时经 `KVM_HC_KICK_CPU`（`VMCALL`）定点唤醒队首线程 [[8]](https://docs.kernel.org/virt/kvm/x86/hypercalls.html)。
3. **客户机内识别宿主机争抢的金标准：`mpstat` 的 `%steal`（`top` 的 `%st`）**。客户机通过 `MSR_KVM_STEAL_TIME` 注册每核 `64 B` 共享结构 `struct kvm_steal_time`；当 vCPU 线程想运行（非 `HLT`）却在宿主机运行队列排队、被 cgroups `cpu.max` 节流，或 Standard 模式下的突发实例（如 AWS `t3`/`t4g` 关闭默认 Unlimited 模式后）耗光 CPU Credit 积分被压回对应规格基线（如 `small`/`medium` 为 `20%`）时 [[20]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html)，排队纳秒数会在 `VM-Entry` 前写入客户机共享页 [[5]](https://docs.kernel.org/virt/kvm/index.html)，体现为 `mpstat` 的 `%steal`：

```bash
# 客户机内部执行：核 0 与核 1 的 %steal 飙升至 28%–34%，铁证指向宿主机侧算力被夺走
$ mpstat -P ALL 1 3
Linux 6.6.32-cloud-amd64 (api-gw-vm-04)     12/03/2026     _x86_64_    (4 CPU)

10:15:01     CPU    %usr   %nice    %sys %iowait    %irq   %soft  %steal  %guest  %gnice   %idle
10:15:02     all   38.50    0.00    6.25    0.25    0.00    2.50   24.75    0.00    0.00   27.75
10:15:02       0   45.00    0.00    8.00    0.00    0.00    4.00   34.00    0.00    0.00    9.00
10:15:02       1   42.00    0.00    7.00    1.00    0.00    3.00   28.00    0.00    0.00   19.00
```

在延迟敏感型在线服务中，单核持续 `%st > 2%`（或秒级峰值 `> 5%`）就是明确的调度降级红线：继续在客户机应用层调优 GC 参数或线程池大小毫无意义，唯一根治手段是将突发共享型实例升级为独占物理核的专有/计算型规格，或在自建 KVM 侧补齐 `vcpupin` 与 CPU 超卖比收敛。

## 第 2 章 · 内存虚拟化：从影子页表到硬件二维页表（EPT / NPT）与容量超卖

解决完指令执行隔离，虚拟化的第二道硬骨头是内存地址欺骗：每一台虚拟机都坚信自己独占着从物理地址 `0x0` 起步的连续内存条，内核在启动期照常初始化伙伴系统（Buddy Allocator）并把页表根物理地址装入 `CR3`；而宿主机需在不惊动客户机内核的前提下，把数十台虚机各自声称的「物理页」安全映射到互不重叠的真实机器内存帧上 [[10]](https://docs.kernel.org/virt/kvm/x86/mmu.html)。

### 2.1 四层地址空间（GVA → GPA → HVA → HPA）与影子页表的写保护风暴

在 KVM + QEMU 架构下，客户机进程的一次访存跨越四层地址转换 [[10]](https://docs.kernel.org/virt/kvm/x86/mmu.html)：

1. **GVA（客户机虚拟地址）**：客户机进程看到的 `48-bit`（4 级）或 `57-bit`（LA57 5 级）线性地址，由客户机 `gCR3` 页表维护。
2. **GPA（客户机物理地址）**：客户机 `gPTE` 输出的伪物理地址，宿主机视角下仍是逻辑偏移。
3. **HVA（宿主机虚拟地址）**：QEMU 启动时 `mmap()` 申请并经 `KVM_SET_USER_MEMORY_REGION` 注册槽位表（`struct kvm_memory_slot`），按页帧号 `gfn = GPA >> 12` 满足常数时间映射 $`\text{HVA} = \text{slot.userspace\_addr} + (\text{gfn} - \text{slot.base\_gfn}) \times 4096 + (\text{GPA} \bmod 4096)`$，可直接复用宿主机大页与 NUMA `mbind` 策略。
4. **HPA（宿主机物理地址）**：宿主机页表为该 `HVA` 分配的真实 DRAM 物理页帧。

早期无硬件二维页表时，KVM 只能维护软件影子页表（Shadow Page Tables, SPT） [[3]](https://doi.org/10.1145/1168857.1168860) [[10]](https://docs.kernel.org/virt/kvm/x86/mmu.html)：把直接映射 `GVA → HPA` 的影子表装入物理 `CR3`，并将客户机所有页表页设为只读写保护；客户机每改一个 `8 B` `gPTE` 便触发 `#PF` `VM-Exit` 解码仿真，切换进程写 `CR3` 更引发大规模影子重建，在 `forkwait` 进程创建微基准下较裸机慢 `14.8–17.7` 倍，内核编译（`kerncomp`）耗时增加 `38%–82%` [[3]](https://doi.org/10.1145/1168857.1168860)。

### 2.2 硬件二维页表（Intel EPT / AMD NPT）与 24 次 / 35 次访存放大算术

Intel EPT 与 AMD NPT 将双层页表翻译烧入硅片遍历器 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[9]](https://doi.org/10.1145/1346281.1346286)：客户机自主管理 `gCR3`（`GVA → GPA`），改写页表与切进程零 `VM-Exit`；KVM 在 VMCS 配置 `EPTP` 维护 `GPA → HPA`，辅以 `16-bit` VPID 标签免去退入切换时冲刷 TLB。但当工作集击穿 `L1/L2 dTLB`（命中仅 `0.5–2 ns`）与页表结构缓存（PWC）发生 TLB Miss 时，二维页表遍历（2D Page Walk）会暴露出乘法级访存放大 [[9]](https://doi.org/10.1145/1346281.1346286)：

![4 级客户机页表叠 4 级 EPT，单次缺页最坏走 24 次访存](assets/07-kvm-qemu-memory/fig-03.svg)

设客户机页表为 $`G`$ 级，宿主机 EPT 为 $`H`$ 级。裸机一维（`1D`）页表只需 $`N_{\text{1D}} = G`$ 次访存；而在二维（`2D`）EPT 下：

1. **遍历客户机 $`G`$ 级页表（累计 $`G \times (H + 1)`$ 次）**：每级客户机页表基址都是 GPA，读取前须先走 $`H`$ 级 EPT 译为 HPA（$`H`$ 次），再读该级表项（$`1`$ 次）；走完 `48-bit` 下 `gPGD` 至 `gPTE` 共 `4` 级即累计 `4 × (4 + 1) = 20` 次访存。
2. **翻译目标数据页 GPA（再加 $`H`$ 次）**：拿到叶子 `gPTE` 的数据页 GPA 后，再走最后一遍 $`H`$ 级 EPT（`4` 次）才获得最终 HPA。

单次嵌套 TLB 未命中的最坏内存引用次数满足：

$$
N_{\text{2D}}(G, H) = G \times (H + 1) + H = G \times H + G + H
$$

用 `tools/arith.py ept` 与 `pagetable` 逐档复算：

```bash
# 1. 默认 48-bit 虚拟地址：4 级客户机页表 (4 KiB) + 4 级宿主机 EPT (4 KiB) -> 4×4
$ python3 tools/arith.py ept 4 4
nested 2D page walk 24 refs (vs 4 native)

# 2. 开启 LA57 57-bit 超大地址空间：5 级客户机页表 + 5 级宿主机 EPT -> 5×5
$ python3 tools/arith.py ept 5 5
nested 2D page walk 35 refs (vs 5 native)

# 3. 仅宿主机开启 2 MiB 大页 EPT (H=3)，客户机仍用 4 KiB 标准页 (G=4) -> 4×3
$ python3 tools/arith.py ept 4 3
nested 2D page walk 19 refs (vs 4 native)

# 4. 客户机与宿主机双侧对齐 2 MiB 大页 (PMD 级终止，G=3, H=3) -> 3×3
$ python3 tools/arith.py ept 3 3
nested 2D page walk 15 refs (vs 3 native)

# 5. 客户机与宿主机双侧对齐 1 GiB 大页 (PUD 级终止，G=2, H=2) -> 2×2
$ python3 tools/arith.py ept 2 2
nested 2D page walk 8 refs (vs 2 native)

# 6. 对比 128 GiB 数据库虚机在 4 KiB 与 2 MiB 页下的 1536 项 L2 dTLB 覆盖面
$ python3 tools/arith.py pagetable 128 4 1536
pages 33,554,432, leaf PTE 256.00 MiB, TLB reach 6.00 MiB
$ python3 tools/arith.py pagetable 128 2048 1536
pages 65,536, leaf PTE 0.50 MiB, TLB reach 3072.00 MiB
```

这组算术揭开了大内存数据库与 JVM 上云后吞吐打七折的根因：`128 GiB` 随机访问下，`4 KiB` 页的 `1536` 项 L2 dTLB 仅覆盖 `6.00 MiB`，随机指针追逐在裸机最多走 `4` 次（LA57 下 `5` 次），而 `4×4` 虚机最坏走 `24` 次（LA57 `5×5` 涨至 `35` 次）。哪怕微架构内置 PWC 缓存上层表项，百 GiB 稀疏扫描仍会打满 `dTLB Bound` [[9]](https://doi.org/10.1145/1346281.1346286)。

![双侧开启大页可将二维页表最坏访存从 35 次压至 8 次](assets/07-kvm-qemu-memory/fig-04.svg)

此外，虚机首次触碰未映射 GPA 会触发 `EPT_VIOLATION`（Exit Reason `48`）陷入宿主机分配 HPA。早期 KVM MMU 修改 EPT 需争抢全局写锁 `kvm->mmu_lock`，百核虚机预热期易锁死数秒；Linux `5.10` 引入、`5.15+` 默认启用的 TDP MMU（`tdp_mmu=Y`）改用共享读锁加原子 `cmpxchg`，消除了并发缺页瓶颈 [[10]](https://docs.kernel.org/virt/kvm/x86/mmu.html)。

### 2.3 双侧静态大页刚需 vs 内存超卖陷阱（Virtio-Balloon 与 KSM 侧信道）

单开宿主机 `2 MiB` 大页（`4×3`）时客户机 TLB 仍锁死在 `6.00 MiB`、未命中仍需 `19` 次访存；唯有宿主机以静态 `hugetlbfs`（`2 MiB` 或 `1 GiB`）`1:1` 硬预留承载 QEMU，且客户机内同步开启 `hugetlbfs` 交由 DB / JVM 使用，才能把 TLB 覆盖推至 `3072.00 MiB` 乃至全覆盖，并将二维遍历压至 `15` 次（`3×3`）或 `8` 次（`2×2`）。反之，两类内存超卖机制暗藏尾延迟税与安全红线：

![在线数据库虚机锁死双侧静态大页，慎开气球回收与 KSM](assets/07-kvm-qemu-memory/fig-05.svg)

1. **Virtio-Balloon（气球内存回收）** [[11]](https://doi.org/10.1145/844128.844146)：宿主机下发充气指令（`virsh setmem`）时，客户机内 `virtio_balloon` 驱动向 Guest Buddy 强行申请大批 `4 KiB` 页锁入气球链表（迫使客户机回收冷页缓存），再上报 GPA 由 QEMU 调 `madvise(MADV_DONTNEED)` 释放底层 HPA。隐患：离散抽走 `4 KiB` 页会把宿主机 `2 MiB` EPT 大页劈裂回 `512` 个碎片项（退回 `24` 次访存），充气过猛会在客户机内导致同步回收卡顿乃至 Guest OOM。
2. **KSM（Kernel Samepage Merging，同页合并）** [[12]](https://docs.kernel.org/admin-guide/mm/ksm.html) [[13]](https://doi.org/10.1145/1972551.1972552)：开启 `/sys/kernel/mm/ksm/run = 1` 后，`ksmd` 线程周期扫描 `MADV_MERGEABLE` 区的 `4 KiB` 页，用稳定/不稳定红黑树将跨虚机内容一致的页合并为单一只读写时复制（CoW）HPA。双红线：性能侧拆散大页退回 `24` 次访存并叠加扫页 CPU 税与 CoW 写毛刺；安全侧构成跨虚机计时侧信道 [[13]](https://doi.org/10.1145/1972551.1972552)——攻击者构造含特定库或密钥特征的 `4 KiB` 页，借写入耗时是纳秒级还是微秒级（CoW 拆页）即可探测同宿主机邻居虚机内存指纹。多租户与核心宿主机应禁用 KSM（`ksm/run = 0`）。

## 第 3 章 · 中断虚拟化加速：从软件 IOAPIC 双重陷入到 APICv / AVIC 硬件直投

当虚机承载高并发网关或 NVMe 存储节点时，每秒硬件中断动辄突破二十万次；若中断投递仍靠软件拦截仿真，单凭世界切换就能烧光半颗物理核 [[14]](https://doi.org/10.1145/2150976.2151020)。

### 3.1 为什么没有硬件加速时每次收包都要付两次以上 VM-Exit

x86 设备经 PCIe MSI-X 写事务把中断送入核心 LAPIC / x2APIC：置位 `IRR`，开中断时迁入 `ISR` 调 IDT 处理函数，末尾需向 `EOI`（`MSR 0x80B`）写 `0` 清 `ISR` [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)。无硅片虚拟中断加速时（即便使用内核态 `irqchip` 免去 `5–20 μs` 用户态往返），单次收包仍要付两到三次轻量级 `VM-Exit` [[14]](https://doi.org/10.1145/2150976.2151020)：

1. **物理中断踢出（`EXTERNAL_INTERRUPT`）**：网卡 MSI-X 到达触发第 1 次陷入踢出 vCPU，宿主机收包并将虚拟向量记入 `kvm_lapic`；
2. **中断窗口等待（`INTERRUPT_WINDOW`，可选）**：若客户机正关中断（`RFLAGS.IF = 0`），需等客户机 `STI` 开中断再陷入一次完成注入；
3. **写 `EOI` 拦截（`APIC_WRITE / MSR_WRITE`）**：客户机处理完中断写 `EOI` 清状态时再触发一次陷入。

在单核 `200,000 intr/s`、每次中断保守按 `2` 次 `1.0 μs` 陷入计，每秒高达 $`200,000 \times 2 \times 1.0\ \mu\text{s} = 400\ \text{ms}`$（`40%` 物理核算力）纯粹耗散在退入切换上。

### 3.2 Intel APICv 与 Posted Interrupts（投递中断）：0 次 VM-Exit 直达运行态 vCPU

Intel APICv（SDM Vol. `3C` Chapter `32`《APIC Virtualization and Virtual Interrupts》，AMD 对应 AVIC）协同芯片组 VT-d 中断重映射实现了端到端零陷入直投 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)：

![APICv 硬件直投消除收包中断与 EOI 两道 VM-Exit](assets/07-kvm-qemu-memory/fig-06.svg)

1. **Virtual-APIC Page 与硬件虚拟 `EOI`**：CPU 在非根态直接原位读写 `4 KiB` 虚拟 APIC 页更新 `SVI / RVI`；MSI-X 边沿触发中断写 `EOI` 时无需通知 IOAPIC，全程 `0` 次 `VM-Exit`。
2. **Virtual Interrupt Delivery**：硅片在指令边界自动评估 `RVI` 优先级并在客户机开中断瞬间跳入 Guest IDT，废除中断窗口陷入。
3. **Posted Interrupts（投递中断）**：KVM 为每颗 vCPU 维护 `64 B` 对齐的 PID（Posted-Interrupt Descriptor），含 `256` 位 `PIR` 请求位图与专用通知向量（`0xf2`）。直通网卡 VF 发起 MSI-X 时，IOMMU 查重映射表直接原子置位内存中的 `64 B` PID 位图，并向目标 vCPU 所在的物理核发 `0xf2` 核间通知 IPI；目标核收到后不触发 `VM-Exit`，微码直接将 `PIR` 合并进虚拟 `IRR` 并在 Guest `Ring 0` 立即响应中断。

注意 `APICv` 生效前提：须同时开启 BIOS `VT-d Interrupt Remapping` 与 `/sys/module/kvm_intel/parameters/enable_apicv = Y`；且零陷入仅在目标 vCPU 正运行于物理核时成立（若 vCPU 空闲睡眠或被抢占下核，仍需宿主机唤醒向量介入调度）。这也将计算绑核、双侧大页（压掉 `24` 次遍历）与 `APICv` 直投串联成低延迟虚机的关键优化。

## 第 4 章 · 虚拟机在线热迁移（Live Migration）收敛算术与兜底机制

物理服务器难免遭遇内存 CE 超标更换 DIMM、主板固件升级或宿主机内核大版本重启。虚拟化底座相比物理裸机最大的运维红利，便是在客户机 TCP 连接不断开、进程无感知的前提下，将整台运行态虚机跨网搬迁至健康宿主机的在线热迁移（Live Migration） [[15]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)。然而在大内存（`128 GiB`–`512 GiB`）与高写入场景下，热迁移极易演变成「迁不动」或「切流瞬间秒级断连」的线上事故。

### 4.1 硬件脏页追踪演进：从 EPT 写保护到 PML 与 KVM Dirty Ring

Clark 等人在 NSDI 2005 奠定了工业界默认的 Pre-Copy（预拷贝）三阶段范式 [[15]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)：第 `1` 轮全量扫描传输虚机全部物理内存页，期间客户机照常运行并继续改写内存；第 `2..N` 轮仅增量重传「上一轮传输期间被客户机重新写脏的页」；一旦残余脏页缩小到可在毫秒级停机窗口内一口气传完，便进入最终的 Stop-and-Copy（停机拷贝）——短暂冻结源端 vCPU，传完最后几百 MiB 残余脏页、CPU 寄存器与设备状态，随即在目的端恢复运行并广播免费 ARP 切流。

Pre-Copy 成立的前提是宿主机能低开销地捕获「客户机究竟改写了哪些 GPA 页」。Linux KVM 脏页追踪经历了三代演进 [[18]](https://docs.kernel.org/virt/kvm/api.html)：

1. **EPT 写保护缺页（Write-Protect Bitmap）**：每轮迭代开始时，KVM 批量清除 EPT 叶子项的写权限位（若原本是 `2 MiB` 大页则被迫先拆碎成 `512` 个 `4 KiB` 页以降低重传粒度）。客户机首次写某页即触发 `EPT_VIOLATION` 陷入 KVM，内核在内存槽位脏位图（Dirty Bitmap）置 `1` 并恢复该页写权限。高并发写入下每秒可激增数十万次陷入。
2. **Intel PML（Page Modification Logging，硬件页修改日志）**：自 Xeon Broadwell 起，CPU 硬件在遍历 EPT 自动置位页表项 `Dirty` 标志的同时，顺手将该页 `4 KiB` 对齐的 GPA 追加写入 VMCS 指定的 `4 KiB` PML 物理缓冲页（满载 `512` 条 `8 B` 记录）；写满整整 `512` 个脏页才抛出一次 `PML_FULL` `VM-Exit` 由 KVM 批量刷入位图，将脏页陷入频率压降两个数量级 [[4]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)。
3. **KVM Dirty Ring（无锁脏页环，Linux `5.11+`）**：在 `512 GiB` 级大内存虚机上，QEMU 每轮调用 `KVM_GET_DIRTY_LOG` 原子扫描并清零全局脏位图本身就会持锁阻塞数百毫秒。`KVM_CAP_DIRTY_LOG_RING` 改为给每颗 vCPU 分配独立的 `mmap` 共享无锁环形队列，QEMU 迁移线程异步消费脏页 GFN，消除了位图同步毛刺 [[18]](https://docs.kernel.org/virt/kvm/api.html)。

### 4.2 Pre-Copy 收敛边界与 `tools/arith.py livemig` 精确复算

脏页追踪再快，也绕不开网络物理带宽的硬约束。设虚机内存总量为 $`M`$（`GiB`），迁移专线可用吞吐为 $`R_{\text{link}}`$（十进制 `Gbps`，$`10^9\ \text{bit/s}`$），客户机业务平均内存写脏速率为 $`R_{\text{dirty}}`$（换算为等效 `Gbps`：若每秒随机改写 $`P`$ 个互不重复的 `4 KiB` 页，则 $`R_{\text{dirty}} = P \times 4096 \times 8 / 10^9`$），目标最大停机窗口为 $`T_{\text{down}}`$（`ms`）。首轮全量传输耗时 $`T_1`$、相邻轮次收敛比 $`r`$、第 $`k`$ 轮待传数据量 $`V_k`$ 及停机窗口最大可搬运残余上限 $`M_{\text{stop}}`$ 满足：

$$
T_1 = \frac{M \times 2^{30} \times 8}{R_{\text{link}} \times 10^9}, \qquad r = \frac{R_{\text{dirty}}}{R_{\text{link}}}, \qquad V_k = \min(M,\ V_{k-1} \times r), \qquad M_{\text{stop}} = \frac{R_{\text{link}} \times 10^9 \times (T_{\text{down}} / 1000)}{8 \times 2^{20}}
$$

用 `tools/arith.py livemig` 对一台 `128 GiB` 内存虚机在 `25 Gbps` 迁移专线上、目标停机窗口 `300 ms` 的三种写脏水位做精确复算：

```bash
# 场景 A：常规微服务/读多写少从库，写脏速率 4 Gbps（占链路 16.0%）
$ python3 tools/arith.py livemig 128 4 25 300
round-1 44.0 s, dirty/link ratio 16.0%, stop-copy cap 894.1 MiB

# 场景 B：重载事务主库，写脏速率 20 Gbps（占链路 80.0%）
$ python3 tools/arith.py livemig 128 20 25 300
round-1 44.0 s, dirty/link ratio 80.0%, stop-copy cap 894.1 MiB

# 场景 C：高吞吐 Redis / 内存洗牌，写脏速率 28 Gbps（占链路 112.0% > 100%）
$ python3 tools/arith.py livemig 128 28 25 300
round-1 44.0 s, dirty/link ratio 112.0%, stop-copy cap 894.1 MiB
```

结合公式拆解三条曲线（图 7 纵轴满量程 `140` `GiB`，停机切流上限 `894.1 MiB` 折合 `0.87 GiB`）：

![写脏速率逼近迁移带宽时，Pre-Copy 脏页将拒绝收敛](assets/07-kvm-qemu-memory/fig-07.svg)

- **低写脏 `4 Gbps`（$`r = 16.0\%`$，绿色曲线）**：第 `1` 轮全量传 `128.0` `GiB` 精确耗时 `43.98 s`（脚本一位小数显示 `44.0 s`）；期间新产生脏页 `20.48` `GiB` 进入第 `2` 轮，第 `3`、`4`、`5` 轮待传量按公比 `0.16` 指数坍缩至 `3.28`、`0.52`、`0.08` `GiB`。早在第 `4` 轮（约 `0.52 GiB`，精确 `536.9 MiB < 894.1 MiB`），残余脏页便已跌破 `300 ms` 停机红线，QEMU 当即冻结虚机在约 `180 ms` 内完成无感切流。
- **高写脏 `20 Gbps`（$`r = 80.0\%`$，橙色曲线）**：前 `5` 轮待传量缓慢滑落为 `128.0`、`102.4`、`81.92`、`65.54`、`52.43` `GiB`。要压进 `0.87 GiB` 阈值需连续迭代 `23` 轮以上、累计在网络上传输超 `630 GiB`（其中第 `2` 轮起重复重传逾 `508 GiB` 脏页），长时段挤占同机架东西向带宽。
- **超限写脏 `28 Gbps`（$`r = 112.0\% > 100\%`$，红色曲线）**：客户机造脏速度超过网卡发包速度，每传完一轮 `128.0` `GiB`（`43.98 s`），全盘内存早已重新脏透，第 `1` 至第 `5` 轮死锁在 `128.0`、`128.0`、`128.0`、`128.0`、`128.0` `GiB`。此时若不介入外部手段，Pre-Copy 跑上一整天也只会在 `99%` 进度条原地空转 [[15]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)。

### 4.3 不收敛兜底三板斧：Multifd 多流并发、Auto-Converge 与 Post-Copy

面对热迁移停滞，QEMU / Libvirt 提供了三套机理截然不同的工程破局方案 [[16]](https://doi.org/10.1145/1618525.1618528) [[17]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)：

![热迁移不收敛时按吞吐瓶颈与故障半径选定兜底策略](assets/07-kvm-qemu-memory/fig-08.svg)

1. **Multifd（多线程并行通道，扩大分母 $`R_{\text{link}}`$，生产默认首选）**：传统 QEMU 单线程迁移受限于单核封包吞吐，单流经验上限常在 `8–12 Gbps` 左右（视 CPU 与网卡而异）。开启 `multifd` 并配置 `4–16` 个并发线程后，发送负载分摊至多核多条 TCP 流，轻松跑满 `25–100 Gbps` 线速，且切换前权威状态留在源机，随时可执行 `virsh domjobabort <dom>` 零损回退。
2. **Auto-Converge（自动收敛节流，压小分子 $`R_{\text{dirty}}`$）**：链路已满仍不收敛时，启用 `--auto-converge` 会在迭代停滞期周期性冻结 vCPU 线程，起始节流 `20%` 并按 `10%` 步长递加（幅度 `20%–99%`）[[17]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)，以可控吞吐降级强压脏页率低于带宽。
3. **Post-Copy（后拷贝切流，Hines et al. 2009）** [[16]](https://doi.org/10.1145/1618525.1618528)：Pre-Copy `1–2` 轮不收敛后调 `virsh migrate-postcopy`，立即暂停源端并仅传几 MiB 寄存器与设备状态到目的端恢复运行；目的端借 `userfaultfd` 拦截未达内存页向源端按需高优拉取（后台同步推送余页）。关键风险：切换初期伴随跨网缺页毫秒毛刺，且全量推完前最新状态横跨两机——一旦源宿主机在此窗口掉电或断网，目的端虚机将丢页故障；硬件濒危撤离应避免盲切 Post-Copy。

## 第 5 章 · 典型故障复盘

### 5.1 【示意】案例一：宿主机超卖诱发 LHP 自旋锁雪崩，32 核数据库虚机吞吐跌掉 85%

- **故障现场**：某私有云集群为提升资源利用率，将承载 `32` vCPU、`128 GiB` 关系型数据库从库的宿主机 CPU 超卖比从 `1:1` 调至 `2.5:1`。晚高峰读写流量上涨后，客户机内 `top` 显示 `%sys` 从平时的 `8%` 涨至 `75%`，查询吞吐下降 `85%`，大量 SQL 卡死在百毫秒以上。
- **定位链路**：起初 DBA 怀疑 SQL 执行计划退化，但在客户机内抓 `perf top` 发现超过 `68%` 的时钟周期停在 `native_queued_spin_lock_slowpath`；转查客户机 `mpstat` 发现 `%steal` 升至 `11%`，再查 `dmesg` 发现缺少 `PV spinlocks enabled` 日志——追查内核配置发现基础架构组裁剪精简客户机内核时误将 `CONFIG_PARAVIRT_SPINLOCKS` 设为 `n`。切到宿主机执行 `perf kvm stat live`，单台虚机的 `PAUSE_INSTRUCTION` 陷入高达 `920,000/s`：持内核自旋锁的 vCPU 线程被宿主机邻居挤下物理核，其余 `31` 个 vCPU 线程占住物理核疯狂空转 `PAUSE`，反过来饿死待调度的持锁线程，形成教科书级锁持有者抢占（LHP）活锁 [[7]](https://web.archive.org/web/20120714103352/http://xen.org/files/xensummitboston08/LHP.pdf) [[8]](https://docs.kernel.org/virt/kvm/x86/hypercalls.html)。
- **修复闭环**：紧急将该虚机迁移至独占宿主机并配置 `virsh vcpupin` `1:1` 物理核绑定，吞吐秒级恢复；长期推动全量客户机镜像恢复开启 `CONFIG_PARAVIRT` 与 `pvqspinlock`，并建议：`vCPU >= 16` 的有状态数据库与低延迟中间件不应进入 CPU 超卖池。

### 5.2 【示意】案例二：宿主机维护热迁移 128 GiB Redis 虚机，脏页不收敛触发 4.2 秒断连

- **故障现场**：运维批次升级宿主机微码，自动化平台对一台 `128 GiB` 核心 Redis 主实例发起在线热迁移。进度条卡在 `98%` 悬停 `25` 分钟迟迟不结束；值班脚本命中超时分支后，自动执行 `virsh migrate-setmaxdowntime 5000`（将允许停机上限从默认 `300 ms` 暴力放宽至 `5000 ms`），紧接着上游业务大规模报 Redis 连接超时，哨兵集群判定主节点失联触发非预期主从切换。
- **定位链路**：复盘宿主机 `virsh domjobinfo` 历史遥测发现，该 Redis 节点每秒承受 `35` 万次写入，每次修改波及键值与元数据结构、折合每秒脏化约 `56.5` 万个互不重复的 `4 KiB` 页，等效写脏速率达 `18.5 Gbps`；而宿主机虽配了 `25 Gbps` 网卡，Libvirt 却仍沿用老旧单线程 Pre-Copy 默认配置，单核发送速率封顶在 `9.4 Gbps`（实际收敛比 $`r = 197\% > 100\%`$），每轮恒定剩余约 `5.1 GiB` 热脏页无法消减。超时脚本强行把停机窗口放大到 `5 s` 后，QEMU 误以为满足切流条件直接冻结源端，在单线程 `9.4 Gbps` 通道上硬传 `4.6 GiB` 残余脏页，造成约 `4.2 s` 停机断连。
- **修复闭环**：全网开启 QEMU `multifd`（`8` 通道并发，实测迁移吞吐提至 `23.6 Gbps`）；同时删除管控脚本中「超时自动放大 `max-downtime`」的危险逻辑——规定在线主库 `max-downtime` 刚性锁死 `<= 300 ms`，若 `3` 分钟内脏页收敛率小于 `10%`，立即自动取消底层虚机热迁移，改走应用层 `CLUSTER FAILOVER` 毫秒级平滑切主后再下线空宿主机。

### 5.3 【示意】案例三：公有云突发性能实例 CPU 积分耗尽，网关集群早高峰 `%st` 升至 65%

- **故障现场**：某边缘接入团队为压缩测试与预发环境成本，选用云厂商 Standard 模式下的突发性能实例规格（基线算力 `20%`，空闲时按分钟累积 CPU Credit 积分以支撑短时 `100%` 满核突发 [[20]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html)），并在大促扩容时因 IaC 模板复制失误将该规格混入了生产网关池。压测 `15` 分钟期间一切平稳；次日早高峰持续 `2` 小时流量冲刷下，这批节点延迟突增十倍并抛出大批 `504 Gateway Timeout`。
- **定位链路**：登录故障节点看 `top`，`%us` 仅 `17%`、`%sy` `3%`，表面看似负载极低，但同行右侧的 `%st` 高达 `65.0%`。核对云监控 `CPUCreditBalance` 曲线，早高峰第 `42` 分钟积分余额耗尽，宿主机底层 Hypervisor 令牌桶将每颗 vCPU 限速至 `20%` 基线份额，超出基线的可运行时间片在宿主机侧被冻结并计入 `%steal`（峰值逼近 `80%` 上限，当前观测窗为 `65.0%`）。
- **修复闭环**：立即摘除突发规格节点流量并替换为计算型独占 vCPU 实例；在 Prometheus 告警规则库新增刚性探针 `rate(node_cpu_seconds_total{mode="steal"}[2m]) > 0.02`，并在 CI 基础设施静态扫描（Terraform Sentinel）中拦截任何 `t2 / t3 / t4g` 等积分制规格流入生产命名空间。

## 第 6 章 · Runbook：云主机 `%st` 抖动、VM-Exit 风暴与热迁移排障清单

遇到云主机或自建 KVM 虚机出现「CPU 利用率不高却延迟翻倍」「迁上虚机后吞吐大跌」或「热迁移卡死」，严禁在客户机应用层盲目改参数，先按图 9 四路分流树对拍客户机与宿主机指标（共 `12` 项检查）：

![虚机性能退化先按 Steal Time 与 VM-Exit 四路定界](assets/07-kvm-qemu-memory/fig-09.svg)

- [ ] **1. 识别虚拟化底座类型与半虚拟化特性（客户机内）**：执行 `systemd-detect-virt`、`grep -oE 'hypervisor|constant_tsc' /proc/cpuinfo | sort -u` 与 `dmesg | grep -iE 'PV spinlocks|kvm-guest'`（或用 `cpuid -1 -l 0x40000001` 查 KVM CPUID 特性位 `KVM_FEATURE_PV_UNHALT`/`KVM_FEATURE_PV_EOI`）。判据：KVM 客户机应具备 `PV spinlocks enabled` 与 PV EOI 特性；缺失时多核锁争用与中断尾延迟将显著恶化，需确认客户机内核开启 `CONFIG_PARAVIRT_SPINLOCKS` 及 QEMU `-cpu host,+kvm_pv_unhalt,+kvm_pv_eoi` 参数。
- [ ] **2. 核查客户机 `%steal`（`%st`）算力窃取水位（客户机内）**：执行 `mpstat -P ALL 1 5`。判据：在线低延迟服务单核持续 `%st > 2%` 或峰值 `> 5%`，铁证指向宿主机 CPU 超卖争抢、宿主机 cgroups 限流或公有云突发实例积分耗尽；立即查看云监控 `CPUCreditBalance`，迁往计算型独占实例或降低宿主机超卖比。
- [ ] **3. 核查客户机 TLB 未命中率与页表遍历停顿（客户机内）**：执行 `perf stat -e cycles,instructions,dTLB-loads,dTLB-load-misses -p <pid> -- sleep 5`（若云主机开放虚拟 PMU，叠加 `dtlb_load_misses.walk_pending`）。判据：`dTLB-load-misses / dTLB-loads > 1.0%` 且 `IPC < 0.70`，表明工作集击穿 `6.00 MiB` 标准页 TLB 并承受最高 `24 / 35` 次二维页表惩罚，转第 `4`、`8` 步启用双侧大页。
- [ ] **4. 核验客户机内部静态大页挂载与生效（客户机内）**：检查 `grep -E 'HugePages_Total|HugePages_Free|Hugepagesize' /proc/meminfo`。判据：承载 `>= 32 GiB` 缓冲池的数据库或 JVM 虚机若 `HugePages_Total: 0`，需配置 `vm.nr_hugepages` 预留 `2 MiB`（或内核启动参数预留 `1 GiB`）静态大页并重启实例挂载。
- [ ] **5. 实时剖析宿主机 `VM-Exit` 频率与轻量/重量占比（宿主机侧）**：执行 `sudo perf kvm stat live -d 5 -p <qemu_pid>`。判据：剔除正常空闲 `HLT` 后，单颗 vCPU 非 `HLT` 陷入率 `> 50,000/s`，或 `IO_INSTRUCTION / MMIO` 平均耗时 `> 5 μs`，说明存在锁抢占风暴或残留未半虚拟化的模拟硬件（如串口高频输出、`e1000` 网卡），需切换 Virtio 并关闭串口高频日志。
- [ ] **6. 排查 `PAUSE_INSTRUCTION` 锁持有者抢占（LHP）（宿主机侧）**：在 `perf kvm stat` 中观察 `PAUSE_INSTRUCTION` 样本占比。判据：占比 `> 20%` 且宿主机 `load average > 物理逻辑核数`，说明持锁 vCPU 正被频繁抢占；对核心虚机实施 `virsh vcpupin` 物理绑核，切勿跨超卖池混跑大核数虚机。
- [ ] **7. 审计 vCPU 线程 NUMA 亲和性与跨插槽漂移（宿主机侧）**：执行 `virsh vcpuinfo <dom>` 与 `numastat -p <qemu_pid>`。判据：单台虚机的 vCPU 与 `qemu` 内存横跨两个物理 NUMA 节点而客户机内部未暴露虚拟 vNUMA 拓扑，将引发隐性 `140 ns` 远端访存；使用 `<numatune mode="strict">` 将虚机严格收敛在单颗物理 Socket 内（详见 [SYS-06](./06-numa-pcie-iommu.md)）。
- [ ] **8. 核验宿主机 TDP MMU 与底层 `hugetlbfs` 映射（宿主机侧）**：检查 `cat /sys/module/kvm/parameters/tdp_mmu` 与 `grep -i -A 6 'hugetlb' /proc/<qemu_pid>/smaps | head -n 20`。判据：`tdp_mmu` 必须为 `Y`；核心数据库虚机的 QEMU 内存后端必须绑定 `/dev/hugepages`（`1:1` 静态锁页），实现客户机与宿主机双侧 `2 MiB / 1 GiB` 对齐，将最坏二维遍历压回 `15` 次或 `8` 次。
- [ ] **9. 排查 `Virtio-Balloon` 充气与 `KSM` 同页合并干扰（宿主机侧）**：检查 `cat /sys/kernel/mm/ksm/run` 与 `virsh dommemstat <dom>` 中 `actual` 是否小于额定 `max_memory`。判据：生产低延迟与多租户宿主机必须强制 `echo 0 > /sys/kernel/mm/ksm/run`（防 CoW 毛刺与跨虚机侧信道泄露），并对核心库禁用气球动态缩容（配置 `<memballoon model='none'/>`）。
- [ ] **10. 确认 `APICv / AVIC` 与投递中断硬件加速就绪（宿主机侧）**：检查 `cat /sys/module/kvm_intel/parameters/enable_apicv`（AMD 查 `kvm_amd/parameters/avic`）及 `dmesg | grep -iE 'IRQ remapping|DMAR-IR'`。判据：必须返回 `Y` 且 IOMMU 开启中断重映射；若为 `N`，每次网卡收包与写 `EOI` 将额外付出 `2` 次 `VM-Exit`，需核查 BIOS `VT-d` 与内核启动参数 `intremap=on`。
- [ ] **11. 监控热迁移实时脏页速率与剩余收敛量（宿主机侧）**：迁移期间执行 `virsh domjobinfo <dom>`（关注 `Memory bandwidth`、`Dirty rate` 与 `Iteration`；迁移结束后才加 `--completed` 查历史统计）。判据：当 `Dirty rate * PageSize >= Memory bandwidth` 且连续 `3` 轮 `Data remaining` 不下降，判定 Pre-Copy 发散；严禁盲目把 `max-downtime` 调高到秒级（刚性守住 `<= 300 ms`）。
- [ ] **12. 按故障场景分级启用 `Multifd`、`Auto-Converge` 或 `Post-Copy`（宿主机侧）**：先开启 `multifd`（`4–16` 通道）打满 `25–100 Gbps` 专线；若业务写脏仍超线速且允许短暂降速，追加 `--auto-converge`；若宿主机硬件健康、仅为计划内撤离且业务不接受节流，可在 Pre-Copy `2` 轮后切 `--postcopy`（硬件濒危随时掉电的宿主机严禁启用 Post-Copy，一律改走应用层主从切流）。

## 延伸阅读

- 📎 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：深入理解宿主机侧支配 vCPU `pthread` 线程的时间片分配、唤醒抢占延迟与负载均衡机制。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：对照物理裸机一维 4/5 级页表、`2 MiB / 1 GiB` 大页预留与透明大页规整毛刺。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：补齐 IOMMU（VT-d）DMA 地址翻译、中断重映射硬件表结构与跨 Socket 带宽约束。
- 📎 [SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)：承接本篇 `VM-Exit` 与 `Posted Interrupts` 底座，拆解半虚拟化 Virtqueue、内核 `vhost`、DPDK `vhost-user` 与 SR-IOV 硬件直通。
- 📎 [SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)：看清云原生 Serverless 如何裁掉庞大 QEMU 传统设备树，用 Rust 极简 VMM 在百毫秒内拉起轻量 KVM 微虚机。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：汇总二维页表 `ept` 遍历公式与 `livemig` 热迁移收敛算术速查表。

## 参考文献

[1] Avi Kivity, Yaniv Kamay, Dor Laor, Uri Lublin & Anthony Liguori. kvm: the Linux Virtual Machine Monitor (Ottawa Linux Symposium, 2007) [https://www.kernel.org/doc/ols/2007/ols2007v1-pages-225-230.pdf](https://www.kernel.org/doc/ols/2007/ols2007v1-pages-225-230.pdf)

[2] Gerald J. Popek & Robert P. Goldberg. Formal Requirements for Virtualizable Third Generation Architectures (Communications of the ACM, 1974) [https://doi.org/10.1145/361011.361073](https://doi.org/10.1145/361011.361073)

[3] Keith Adams & Ole Agesen. A Comparison of Software and Hardware Techniques for x86 Virtualization (ACM ASPLOS, 2006) [https://doi.org/10.1145/1168857.1168860](https://doi.org/10.1145/1168857.1168860)

[4] Intel Corporation. Intel 64 and IA-32 Architectures Software Developer's Manual, Volume 3C: System Programming Guide, Part 3 (VMX, EPT, VPID & APICv) (2024) [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[5] Linux Kernel Organization. Kernel-based Virtual Machine (KVM) Documentation (virt/kvm) (2024) [https://docs.kernel.org/virt/kvm/index.html](https://docs.kernel.org/virt/kvm/index.html)

[6] QEMU Project. Introduction — QEMU System Emulation Documentation [https://www.qemu.org/docs/master/system/introduction.html](https://www.qemu.org/docs/master/system/introduction.html)

[7] Thomas Friebel. Preventing Guests from Spinning Around: How to Deal with Lock-Holder Preemption (Xen Summit Boston, 2008; Wayback archive) [https://web.archive.org/web/20120714103352/http://xen.org/files/xensummitboston08/LHP.pdf](https://web.archive.org/web/20120714103352/http://xen.org/files/xensummitboston08/LHP.pdf)

[8] Linux Kernel Organization. Linux KVM Hypercall Documentation (KVM_HC_KICK_CPU) [https://docs.kernel.org/virt/kvm/x86/hypercalls.html](https://docs.kernel.org/virt/kvm/x86/hypercalls.html)

[9] Ravi Bhargava, Benjamin Serebrin, Francesco Spadini & Srilatha Manne. Accelerating Two-Dimensional Page Walks for Virtualized Systems (ACM ASPLOS, 2008) [https://doi.org/10.1145/1346281.1346286](https://doi.org/10.1145/1346281.1346286)

[10] Linux Kernel Organization. The x86 kvm shadow mmu [https://docs.kernel.org/virt/kvm/x86/mmu.html](https://docs.kernel.org/virt/kvm/x86/mmu.html)

[11] Carl A. Waldspurger. Memory Resource Management in VMware ESX Server (USENIX OSDI, 2002) [https://doi.org/10.1145/844128.844146](https://doi.org/10.1145/844128.844146)

[12] Linux Kernel Organization. Kernel Samepage Merging (KSM) Administration Guide (2024) [https://docs.kernel.org/admin-guide/mm/ksm.html](https://docs.kernel.org/admin-guide/mm/ksm.html)

[13] Kuniyasu Suzaki, Kengo Iijima, Toshiki Yagi & Cyrille Artho. Memory Deduplication as a Threat to the Guest OS (ACM EuroSec, 2011) [https://doi.org/10.1145/1972551.1972552](https://doi.org/10.1145/1972551.1972552)

[14] Abel Gordon, Nadav Amit, Nadav Har'El, Muli Ben-Yehuda, Alex Landau, Assaf Schuster & Dan Tsafrir. ELI: Bare-Metal Performance for I/O Virtualization (ACM ASPLOS, 2012) [https://doi.org/10.1145/2150976.2151020](https://doi.org/10.1145/2150976.2151020)

[15] Christopher Clark, Keir Fraser, Steven Hand, Jacob Gorm Hansen, Eric Jul, Christian Limpach, Ian Pratt & Andrew Warfield. Live Migration of Virtual Machines (USENIX NSDI, 2005) [https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)

[16] Michael R. Hines, Umesh Deshpande & Kartik Gopalan. Post-Copy Live Migration of Virtual Machines (ACM SIGOPS Operating Systems Review, 2009) [https://doi.org/10.1145/1618525.1618528](https://doi.org/10.1145/1618525.1618528)

[17] QEMU Project. QEMU QMP Reference Manual (Migration Capabilities & Parameters) [https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)

[18] Linux Kernel Organization. The Definitive KVM (Kernel-based Virtual Machine) API Documentation [https://docs.kernel.org/virt/kvm/api.html](https://docs.kernel.org/virt/kvm/api.html)

[19] Linux man-pages Project. perf-kvm(1) — Tool to trace/measure KVM guest OS [https://man7.org/linux/man-pages/man1/perf-kvm.1.html](https://man7.org/linux/man-pages/man1/perf-kvm.1.html)

[20] Amazon Web Services. Key concepts for burstable performance instances [https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html)

---

上一篇：[SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md) · [目录](./README.md) · 下一篇：[SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)
