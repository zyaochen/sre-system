# SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪

> **一句话**：单机 CPU 利用率冲顶或莫名低迷却伴随 P99 毛刺时，真正的耗时黑洞往往藏在用户态与内核态交界处的四类隐性税负里——失去 vDSO 旁路或受 KPTI 页表切换拖累的系统调用风暴（单次从 `< 20 ns` 涨至 `210`–`1400 ns`）、多路 NUMA 上因 `5%` 串行锁临界区触发的 Amdahl/USL 扩展坍塌（`64` 核加速比封在 `15.42x` 甚至倒退至 `14.97x`）、阻塞在 `futex` 慢速路径或等待 RCU 宽限期（超 `21000 ms` 报 stall）的调度停顿，以及排障时误敲无过滤 `strace -f` 引发的 `ptrace` 吞吐腰斩（跌超 `90%`）；建立 `perf` 硬件采样与 eBPF（BTF CO-RE + `fentry`）的 On-CPU / Off-CPU 双火焰图闭环，能以可控开销锁定根因（On-CPU 采样通常 `< 1%`，Off-CPU 跟踪在高切换率下可达 `6%–13%`）。
>
> 🎯 **这篇文档解决什么问题**：线上排障常遇到两类棘手现场：一是 `%sys` 内核态 CPU 突然飙过 `30%`，既无磁盘 I/O 冲高也无网卡丢包；二是业务吞吐断崖下跌、P99 延迟跳升至百毫秒，但整机 CPU 利用率不足 `40%`，值班人员一着急挂上 `strace -fp <pid>`，直接把核心网关彻底打挂。本篇穿透 x86_64 Linux 6.x 的系统调用入口、vDSO 时钟源、上下文切换缓存污染、从 Ticket Spinlock 到 `qspinlock` / Mutex 乐观自旋 / Futex / RCU 的同步演进，以及 `perf` PMU 采样与 eBPF 动态追踪机制，给出零二次事故的无损剖析方法。
>
> 使用方式：第 1 章拆解 `syscall`/`sysret`、KPTI/PCID、vDSO 时钟退化及切换代价；第 2 章用 Amdahl 与通用扩展律（USL）量化锁争用上限，剖析 `qspinlock`、Mutex 乐观自旋、Futex 与 RCU；第 3 章对比 `ptrace` 与 `perf` PMU、FP/ORC 栈回溯、eBPF Verifier、BTF CO-RE 及 `fentry` 跳板；第 4 章落地 USE 方法与 On/Off-CPU 双火焰图 + 唤醒栈；第 5 章复盘三起典型故障。正在线上止血定界，直接跳至第 6 章执行 12 步安全剖析 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **系统调用本身很轻，昂贵的是页表隔离切换、缓存污染与时钟源退化**。关闭侧信道缓解（`mitigations=off`）时，现代 x86_64 一次空载 `getpid()` 走 `syscall`/`sysret` 约 `60–100 ns`（均值约 `75 ns`，量级示意；入口流程见 [[1]](https://docs.kernel.org/arch/x86/entry_64.html)）；开启 Meltdown 补丁 KPTI 后，即便有 PCID 避免全刷 TLB，`CR3` 切换仍附加约 `100–300 ns` 系统调用税（均值约 `210 ns`，无 PCID 全刷 TLB 可达 `850 ns`，均为量级示意；文档写每次写 `CR3` 约百个周期、进出各一次，LWN 引述为每次系统调用多数百个周期、多数负载回退约 `5%`）[[2]](https://docs.kernel.org/arch/x86/pti.html) [[3]](https://lwn.net/Articles/738975/)。高频 `clock_gettime()` 能在 `< 20 ns`（`tsc` 下约 `15 ns`）返回，全靠 vDSO 共享页在 Ring 3 直读 `rdtsc`；一旦时钟源退化到 `hpet` 或 `acpi_pm`，vDSO 旁路失效并退回 `> 1000 ns`（示意值 `1400 ns`）的系统调用与慢速时钟源读取 [[5]](https://man7.org/linux/man-pages/man7/vdso.7.html) [[6]](https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html)。
- **锁争用受串行比例与跨核缓存一致性双重钳制，`5%` 临界区即可废掉大半多核算力**。按 Amdahl 定律（`python3 tools/arith.py amdahl 0.95 64`），`5%` 串行锁将 `64` 核加速比封死在 `15.42x`（理论上限 `20.00x`）；叠加上通用扩展律（USL）的一致性争抢系数 $`\kappa = 0.0005`$ 与排队系数 $`\sigma = 0.02`$，吞吐在 `N_max=44` 核达峰 `15.68x` 后掉头倒退，`64` 核跌至 `14.97x`、`128` 核跌至 `10.97x` [[8]](https://link.springer.com/book/10.1007/978-3-540-31010-5)。Linux 4.2+ `qspinlock` 将排队核拆进每核本地 MCS 节点自旋 [[10]](https://lwn.net/Articles/590243/)，配合用户态 Futex 快路径 [[12]](https://www.kernel.org/doc/ols/2002/ols2002-pages-479-495.pdf) 与内核 RCU 零锁并发读 [[14]](https://lwn.net/Articles/262464/)，核心都在于消除跨 NUMA 缓存行广播风暴。
- **生产严禁对高并发服务裸跑无过滤 `strace -f`，剖析应全面收敛至 PMU 采样与 eBPF**。`strace` 基于 `ptrace` 在每次系统调用入口和出口各发一次 `SIGTRAP`，单次调用停启进程 `2 次`、引发 `4 次` 上下文切换（附加 `5000–20000 ns`），Gregg 用 `dd` 做的最坏情况测试里被跟踪进程慢了 `442` 倍 [[16]](https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html)，高并发网关吞吐因此可下降超 `90%`。而 `perf` 在 `99 Hz` 下硬件采样开销 `< 1%`，Linux 5.5+ eBPF `fentry`/`fexit` 跳板单次探测仅 `20–50 ns`（量级示意），并在内核 BPF Map 原地聚合，不挂起业务线程 [[21]](https://lwn.net/Articles/804937/)；但跟踪调度事件的 Off-CPU 分析开销随切换频率上升，Gregg 在每秒 `10.2 万` 次切换的满载 MySQL 上用 eBPF 跟踪 10 秒，吞吐降了 `6%–13%` [[22]](https://www.brendangregg.com/offcpuanalysis.html)。
- **BTF + CO-RE 与默认帧指针（Frame Pointer）打通了大规模集群免头文件剖析**。内核自带数 MiB 的 `/sys/kernel/btf/vmlinux` 类型表，`libbpf` 加载时自动重定位字段偏移，免装 `kernel-devel` [[20]](https://nakryiko.com/posts/bpf-core-reference-guide/)；Fedora 38+ 与 Ubuntu 24.04+ 默认启用 `-fno-omit-frame-pointer`，以通常约 `2%`（个别负载可达 `10%`）的代价换回全栈确定性回溯 [[17]](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer)。
- **On-CPU 与 Off-CPU 火焰图（配唤醒栈）互为镜像**。CPU 跑满用 `perf` 抓热点与自旋锁；CPU 空闲却超时，用 `offcputime` + Waker 唤醒栈抓 `futex` 持锁者与慢 I/O [[22]](https://www.brendangregg.com/offcpuanalysis.html)。

本文把全书四个核心维度落到内核同步与追踪底座：执行与调度拆解 Ring 3/0 转换、`cswch/s` 与 `nvcswch/s` 切换、自旋忙等与睡眠让核；地址与容量量化 KPTI 双页表对 TLB/PCID 的冲击、切换对 L1/L2 热工作集的驱逐，以及 BPF Map 与 RCU 待回收内存驻留；持久化与吞吐串联 `offcputime` 捕获 VFS `inode` 锁与块层同步等待（衔接 [SYS-04](./04-vfs-block-nvme.md)）；隔离与护栏剖析 eBPF Verifier（`100 万` 条指令上限与受控指针检查）如何防止探针触发内核 Panic。

![vDSO 共享页旁路内核切换，时钟调用压至 20 ns 内](assets/05-syscall-lock-ebpf/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内核机制与原语 | 首选生产安全工具 |
|---|---|---|---|
| 第 1 章 · 系统调用、vDSO 与切换 | 无业务变更，`%sys` 为何因时钟源或页表隔离上涨？ | `syscall`/`sysret`、KPTI + PCID、vDSO、`cswch`/`nvcswch` | `pidstat -w`、`syscount`、`current_clocksource` |
| 第 2 章 · 锁演进、Futex 与 RCU | 64 核为何在 44 核后吞吐倒退？`qspinlock` 与 RCU 怎么运作？ | Amdahl/USL、`qspinlock`、Mutex 乐观自旋、Futex、RCU GP | `perf top`、`klockstat`、`dmesg` RCU stall |
| 第 3 章 · `perf` 与 eBPF 底座 | 为何 `strace` 打挂网关？BTF CO-RE 与 `fentry` 快在哪？ | `ptrace`、PMU `99 Hz`、FP/ORC、Verifier、BTF CO-RE、`fentry` | `perf stat/record`、`bpftool`、`bpftrace` |
| 第 4 章 · On/Off-CPU 双火焰图 | CPU 不满但 P99 超标，如何抓出持锁阻塞关键路径的元凶？ | USE 方法、On-CPU 采样、Off-CPU 睡眠栈 + Wakeup 栈 | `perf script`、`offcputime`、`runqlat` |
| 第 5–6 章 · 事故复盘与 Runbook | 遇到内核态飙高或疑似死锁，按什么顺序零风险定界？ | `strace` 雪崩、`xen`/`hpet` 退化、RCU stall、12 步清单 | 第 6 章 12 条无损剖析 Runbook |

## 第 1 章 · 系统调用、vDSO 旁路与上下文切换的真实硬件代价

排障时首先要严格区分特权级转换（Mode Switch）与进程/线程上下文切换（Context Switch）：前者不换进程，只从用户态陷入内核态；后者由调度器剥离当前任务并换上另一任务，在页表（CR3/TLB）与多级 Cache（见 [SYS-01](./01-cpu-cache-hw.md)）上的代价相差一到两个数量级。

### 1.1 `syscall` / `sysret` 特权级切换与 KPTI / Retpoline 侧信道税

32 位 x86 依靠软中断 `int 0x80` 查 IDT 表与 TSS 段，耗时数百周期；x86_64 改用硬件专用指令对 `syscall` / `sysret` 绕开了内存描述符查表 [[1]](https://docs.kernel.org/arch/x86/entry_64.html)：

1. **硬件特权级跃迁（Ring 3 → Ring 0）**：用户线程将系统调用号置入 `RAX`（最多 6 个参数依次置入 `RDI`、`RSI`、`RDX`、`R10`、`R8`、`R9`）并执行 `syscall`。CPU 把返回地址 `RIP` 存入 `RCX`、`RFLAGS` 存入 `R11`，直接从 `IA32_LSTAR`（MSR `0xC0000082`）加载 `entry_SYSCALL_64` 入口跳入 Ring 0，`current` 进程指针保持不变 [[1]](https://docs.kernel.org/arch/x86/entry_64.html)。
2. **`swapgs` 与内核栈现场保存**：`entry_SYSCALL_64` 执行 `swapgs` 切换 `GS` 基址拿到本核 per-CPU 区域，暂存用户栈 `RSP` 后切至线程内核栈（`16 KiB`），把通用寄存器压入栈顶 `struct pt_regs`，再按系统调用号分发到 `__x64_sys_*` 处理函数（Linux 6.9 起改由 `x64_sys_call()` 的 `switch` 直接调用，`sys_call_table` 只留给系统调用跟踪查地址）；返回时逆向出栈并执行 `sysretq` 回到 Ring 3 [[1]](https://docs.kernel.org/arch/x86/entry_64.html)。

在关闭幽灵/熔断缓解（`mitigations=off`）的 `3.2 GHz` 处理器上，一次空载 `getpid()` 往返仅需 `60–100 ns`（典型均值 `75 ns`）。但 2018 年公开的 Meltdown 与 Spectre v2 漏洞给每次系统调用加上了沉重的硬件隔离税 [[2]](https://docs.kernel.org/arch/x86/pti.html) [[4]](https://docs.kernel.org/admin-guide/hw-vuln/spectre.html)：

- **KPTI（Kernel Page-Table Isolation）与 PCID**：传统内核映射常驻于所有进程页表高半区，陷入 Ring 0 无需改 `CR3`（见 [SYS-03](./03-virtual-memory-oom.md)）。为阻断乱序执行越权偷读内核内存，KPTI 将用户态页表剥离到只剩进出内核所需的少量内核数据（`cpu_entry_area`、IDT 等），完整内核映射独立成表——每次 `syscall` 入口与 `sysret` 出口都必须各改写一次 `CR3` 寄存器 [[2]](https://docs.kernel.org/arch/x86/pti.html) [[3]](https://lwn.net/Articles/738975/)：
  - 若老旧 CPU 或虚机未暴露 `PCID` 与 `INVPCID`，写 `CR3` 会全量冲刷本核非全局 TLB，返回用户态后触发密集页表遍历，单次 `getpid()` 恶化至约 `850 ns`（量级示意；LWN 引述的最坏实测是环回网络测试回退约 `30%`）[[3]](https://lwn.net/Articles/738975/)；
  - 开启 `PCID` 虽免除了全刷 TLB，两次 `CR3` 串行化翻转仍附加 `100–300 ns` 系统调用税（`getpid()` 均值升至约 `210 ns`，量级示意；文档给出的是每次写 `CR3` 约百个周期、进出各一次）[[2]](https://docs.kernel.org/arch/x86/pti.html)。（硬件具备 `RDCL_NO` 的 Intel Ice Lake+ 与 AMD Zen 全系默认无需 KPTI，可查 `/sys/devices/system/cpu/vulnerabilities/meltdown`。）
- **Spectre v2 与 `retpoline`**：缺乏硬件 `eIBRS` 的老处理器用 `retpoline` 替换间接跳转（如 VFS `f_op` 函数指针），每次间接调用额外增加约 `20–50 ns`（量级示意，文档未给单次开销）[[4]](https://docs.kernel.org/admin-guide/hw-vuln/spectre.html)。

### 1.2 vDSO 用户态直读旁路与虚拟化时钟源（`tsc` vs `hpet`）退化陷阱

日志打点、分布式追踪 SDK、Go 调度器与数据库每秒调用数百万次 `clock_gettime()` 却几乎不耗 `%sys`，功臣是内核映射进每个进程地址空间的 `[vvar]` 与 `[vdso]`（Virtual Dynamic Shared Object）只读共享页 [[5]](https://man7.org/linux/man-pages/man7/vdso.7.html)：

```bash
$ grep -E 'vdso|vvar' /proc/self/maps
7ffd9b5f8000-7ffd9b5fc000 r--p 00000000 00:00 0   [vvar]
7ffd9b5fc000-7ffd9b5fe000 r-xp 00000000 00:00 0   [vdso]
```

内核时钟中断通过顺序锁（`seqcount`）在 `[vvar]` 页更新墙钟基数与比例系数；glibc 将 `clock_gettime()` 动态链接至 `[vdso]` 页中的纯 Ring 3 函数 `__vdso_clock_gettime`。该函数直接在用户态执行非特权指令 `rdtsc` 读取核心 64 位时间戳计数器，换算纳秒后原地返回——零 Ring 切换、零 KPTI 翻转，单次耗时仅 `< 20 ns`（`tsc` 下量级约 `15 ns`）[[5]](https://man7.org/linux/man-pages/man7/vdso.7.html)。

![时钟源退化与 KPTI 刷新，将单次调用放大近百倍](assets/05-syscall-lock-ebpf/fig-02.svg)

这条 `< 20 ns` 旁路完全依赖活跃时钟源保持为稳定同步的 `tsc`（或 `kvm-clock`）。一旦因多路主板 BIOS 微码缺陷、CPU 热插拔或虚拟化未透传 `invtsc`，触发内核看门狗告警 `Marking TSC unstable` 并将 `current_clocksource` 降级为芯片组定时器 `hpet` 或 `acpi_pm`，`__vdso_clock_gettime` 无法在用户态读取硬件寄存器，会立即回退为真实的 `syscall(__NR_clock_gettime)` 系统调用，且全机多核还要在内核里串行争抢慢速 MMIO 寄存器。单次耗时从 `15 ns` 升至 `> 1000 ns`（示意值：`hpet` 下 `1400 ns`，慢 93 倍）。Gregg 在 EC2 Xen 实例上实测过同一机制：默认 `xen` 时钟源不支持 vDSO，每次取时间约 `0.68 μs`，切到 `tsc` 后快 20 倍以上 [[6]](https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html)。每秒 `500,000` 次时间获取在 `tsc` 下仅占单核 `0.75%` CPU，退化至 `hpet` 后要占掉单核 `70%` 的内核态 CPU。

### 1.3 上下文切换的直接成本与 Cache/TLB 污染间接成本

调度器（`__schedule()` → `context_switch()`，见 [SYS-02](./02-process-scheduler.md)）在任务间切换 CPU 的开销由两部分组成 [[7]](https://dl.acm.org/doi/10.1145/1281700.1281702)：
- **直接成本（量级约 `1–3 μs`；Li 等 2007 年在 2.0 GHz Xeon、Linux 2.6.17 上实测均值 `3.8 μs`）**：保存/恢复通用与向量寄存器、内核栈指针；跨进程切换还需在 `switch_mm_irqs_off()` 改写 `CR3` 并同步跨核 TLB 掩码（同进程多线程共享 `mm_struct`，约 `0.8–1.5 μs`）。
- **间接成本（数微秒到上千微秒，取决于工作集大小与访问模式）**：新任务冲刷掉原任务驻留在 `32–48 KiB` L1、`1–2 MiB` L2 及 TLB 中的热工作集；原任务重新上核初期遭遇密集 Cache/TLB Miss，IPC 明显下降（`1.5–2.5` 跌至 `0.3` 为示意值）[[7]](https://dl.acm.org/doi/10.1145/1281700.1281702)。

线上用 `pidstat -w -t 1` 严格分流两类切换：

```bash
$ pidstat -w -p 28410 1 2
10:12:01      UID       PID   cswch/s nvcswch/s  Command
10:12:02     1000     28410  48520.00     12.00  order-gateway
```

- **自愿上下文切换（`cswch/s`）**：线程因等待未就绪资源（`epoll_wait`、块 I/O 或 `futex` 等锁）主动调用 `schedule()` 睡眠。`cswch/s` 上涨且 CPU 不满，指向锁争用、乒乓唤醒或慢 I/O，必须查 Off-CPU 栈。
- **非自愿上下文切换（`nvcswch/s`）**：线程处于可运行态（`TASK_RUNNING`），因时间片耗尽、高优抢占或 cgroups `cpu.max` 节流（见 [SYS-11](./11-cgroups-v2-psi.md)）被强行赶下核。`nvcswch/s` 激增伴随 `vmstat` 的 `r` 列超物理核数，铁证指向 CPU 算力争抢。

## 第 2 章 · 并发同步原语演进：从 Ticket Spinlock 到 `qspinlock`、Futex 与 RCU

当单机核心数扩至 64 核乃至 128 核时，任何一处共享状态锁争抢都会在多路 NUMA 互连总线上放大为扩展性灾难。

### 2.1 锁争用的数学铁律：Amdahl 定律与通用扩展律（USL）复算

设可并行比例为 $`p`$，串行锁临界区比例为 $`1 - p`$，Amdahl 定律给出 $`N`$ 核加速比与无穷核上限：

$$S(N) = \frac{1}{(1 - p) + \frac{p}{N}}, \qquad \lim_{N \to \infty} S(N) = \frac{1}{1 - p}$$

用 `tools/arith.py` 复算 $`p = 0.95`$（仅 `5%` 串行锁）：

```bash
$ python3 tools/arith.py amdahl 0.95 64
speedup 15.42x (theoretical ceiling 20.00x)
```

区区 `5%` 的串行锁就把理论加速上限封死在 `20.00x`；在 `1`、`4`、`8`、`16`、`32`、`44`、`64`、`128` 核下加速比依次仅为 `1.00x`、`3.48x`、`5.93x`、`9.14x`、`12.55x`、`13.97x`、`15.42x`、`17.41x`。更严峻的是，多核争抢同一锁地址执行原子指令会触发跨插槽 MESI 缓存行失效风暴（见 [SYS-06](./06-numa-pcie-iommu.md)），使临界区交接开销随核数二次方膨胀。Neil Gunther 的通用扩展律（USL）引入排队系数 $`\sigma`$ 与一致性退化系数 $`\kappa`$ [[8]](https://link.springer.com/book/10.1007/978-3-540-31010-5)：

$$C(N) = \frac{N}{1 + \sigma (N - 1) + \kappa N (N - 1)}, \qquad N_{\max} = \left\lfloor \sqrt{\frac{1 - \sigma}{\kappa}} \right\rfloor$$

代入中度锁争用参数 $`\sigma = 0.02`$、$`\kappa = 0.0005`$ 复算：

```bash
$ python3 tools/arith.py usl 44 0.02 0.0005
USL capacity 15.68x, retrograde peak N_max=44
$ python3 tools/arith.py usl 64 0.02 0.0005
USL capacity 14.97x, retrograde peak N_max=44
```

在 `1`、`4`、`8`、`16`、`32`、`44`、`64`、`128` 核下，USL 容量依次为 `1.00x`、`3.75x`、`6.85x`、`11.27x`、`15.12x`、`15.68x`、`14.97x`、`10.97x`：吞吐在 `N_max=44` 核见顶（`15.68x`）后发生逆向坍塌，`64` 核跌至 `14.97x`，`128` 核跌回 `10.97x`（比峰值低约 `30%`）。

![5% 串行锁封死 20 倍上限，44 核后吞吐反而倒退](assets/05-syscall-lock-ebpf/fig-03.svg)

### 2.2 内核自旋锁三代演进：Ticket 广播风暴与 `qspinlock` 4 字节编码

中断上下文与极短临界区不可睡眠，必须使用 `spinlock_t`。Linux 自旋锁经历了三代演进：

1. **Test-and-Set 自旋锁**：全核无序抢同一字节，刚解锁的同插槽近邻核总能反复抢赢，远端 NUMA 核严重饥饿 [[9]](https://lwn.net/Articles/267968/)。
2. **Ticket Spinlock（Linux 2.6.25–4.1）**：拆为 `owner` 与 `next` 排号解决了公平性 [[9]](https://lwn.net/Articles/267968/)，但全部 $`K`$ 颗排队核都在轮询同一个 `lock->owner` 缓存行。每次解锁写 `owner++` 都会向 $`K`$ 颗核广播缓存失效，引发 $`K`$ 颗核同时重读同一 Cache Line，单次交接流量 $`O(K)`$、总开销 $`O(K^2)`$ 爆炸 [[10]](https://lwn.net/Articles/590243/)。
3. **`qspinlock`（Queued Spinlock，Linux 4.2+）**：借鉴 MCS 队列锁让每核轮询本地变量，同时严守 `struct page`/`inode` 内嵌锁不可超过 4 字节（`4 B`）的铁律。内核为每颗 CPU 预分配进程、软中断、硬中断、NMI 四层静态节点 `qnodes[4]`，将完整队列状态压缩进 `4 字节` `atomic_t` [[10]](https://lwn.net/Articles/590243/)：位 `[0:7]` 为 `locked`（`locked=1` 表持锁），第 8 位为第 2 核乐观等待位 `pending`（`pending=1`），位 `[16:31]` 用 `2 位 idx + 14 位 tail_cpu` 唯一寻址任意核心的 per-CPU MCS 节点。

![qspinlock 把多核争抢拆进每核本地 MCS 节点自旋](assets/05-syscall-lock-ebpf/fig-04.svg)

如上图所示：① 无竞争时 `cmpxchg` `0→1` 直接拿锁；② 第 2 核抢锁只置第 8 位 `pending=1` 就地等待，免建链表；③ 第 3+ 核到来才将坐标编码进 `4 B` 锁字链入每核 `mcs` 队列；④ 后继核只轮询本核私有 `L1` Cache 中的本地 `mcs->locked`，彻底消灭跨 NUMA 广播；⑤ 仅队首核监听全局锁字，解锁时定点改写下一节点实现 `O(1)` 交接 [[10]](https://lwn.net/Articles/590243/)。

### 2.3 内核 `mutex` 乐观自旋与用户态 `Futex` 快慢路径

临界区较长时应让核睡眠，但为百纳秒锁释放付出微秒级切换同样昂贵。现代内核 `struct mutex` 引入基于 OSQ 队列的乐观自旋（Optimistic Spinning） [[11]](https://docs.kernel.org/locking/mutex-design.html)：抢锁失败时先检查 `mutex->owner` 是否正在某颗 CPU 上活跃执行（`owner->on_cpu == 1`）；若是且本核无调度抢占需求，则排入 OSQ 本地自旋等锁，一旦持锁者自身被切下核（`on_cpu == 0`）立即转入睡眠队列。

用户态 `pthread_mutex_t`、Rust `Mutex` 与 Go runtime 休眠则统一构筑在 `futex`（Fast Userspace Mutex）之上 [[12]](https://www.kernel.org/doc/ols/2002/ols2002-pages-479-495.pdf) [[13]](http://web.archive.org/web/20261121045303/https://www.akkadia.org/drepper/futex.pdf)：
- **无竞争快速路径（零系统调用）**：Ring 3 直接对 32 位整型 `uaddr` 执行原子 `cmpxchg(uaddr, 0, 1)`，无冲突时加解锁仅 `10–15 ns`，全程不进内核。
- **有竞争慢速路径与防丢失唤醒**：争用时将 `uaddr` 置 `2` 并调用 `futex(uaddr, FUTEX_WAIT_PRIVATE, 2, timeout)`；内核持哈希桶锁后**再次原子校验 `*uaddr == 2`** 才入队睡眠，若期间锁已释放则立即返回 `-EAGAIN`，根绝 Lost Wakeup 竞态 [[12]](https://www.kernel.org/doc/ols/2002/ols2002-pages-479-495.pdf)。
- **`_PRIVATE` 与防惊群**：同进程同步启用 `PRIVATE` 省去 `mm_struct` 页表查找；条件变量广播时用 `FUTEX_CMP_REQUEUE` 仅唤醒 1 个线程，将其余等待线程原地转移至互斥锁队列排队，避免全员唤醒再撞锁睡回的 `cswch/s` 惊群 [[13]](http://web.archive.org/web/20261121045303/https://www.akkadia.org/drepper/futex.pdf)。

### 2.4 RCU（Read-Copy-Update）零锁并发读与宽限期 Stall 风险

读写锁（`rwlock`）加读锁仍需 `atomic_inc` 修改共享计数器，在 64 核高频读路由表或 VFS `dcache`（见 [SYS-04](./04-vfs-block-nvme.md)）时依旧引发缓存乒乓。RCU 将读者侧的原子指令与锁开销彻底降为零，把成本移交给低频写者 [[14]](https://lwn.net/Articles/262464/)：

![RCU 读者零锁并发，写者须等宽限期结束才回收旧内存](assets/05-syscall-lock-ebpf/fig-06.svg)

对照上图 `0`–`100 ms` 时间轴（刻度 `0`、`20`、`40`、`60`、`80`、`100 ms`，示意）：
1. **零锁并发读**：`rcu_read_lock()` 仅禁抢占而不写任何全局内存，`读者 CPU 0`（`5`–`45 ms`）与 `读者 CPU 1`（`15`–`70 ms`）经 `rcu_dereference()` 零锁读取旧版 `V1`。
2. **拷贝与原子发布**：`写者 CPU 2` 在 `10`–`25 ms` 分配并修改副本 `V2`，于 `25 ms` 调 `rcu_assign_pointer()`（带 Release 屏障）切换全局指针；此后 `55`–`90 ms` 进场的 `读者 CPU 0` 直接读到 `V2`，新旧读者无锁并行 [[14]](https://lwn.net/Articles/262464/)。
3. **宽限期（Grace Period）回收**：因 RCU 严禁读临界区内睡眠，任一核只要发生上下文切换、回用户态或进 `idle` 即算经历静默态（Quiescent State）。`写者 CPU 2` 调 `synchronize_rcu()` 等待最慢旧读者 `CPU 1` 在 `70 ms` 退出临界区，宽限期结束，随后在 `70`–`85 ms` 安全 `kfree` 释放 `V1` [[14]](https://lwn.net/Articles/262464/)。

生产风险：若某核在 `rcu_read_lock()` / 关抢占内死循环、被软中断霸占或遭遇宿主机 vCPU 超卖饥饿，超过 `rcu_cpu_stall_timeout`（默认 `21 s`，即 `21000 ms`）未经历静默态，内核将狂报 `rcu_sched self-detected stall on CPU` [[15]](https://docs.kernel.org/RCU/stallwarn.html)，同时阻塞 `kfree_rcu()` 回收队列甚至引发 Slab OOM。

## 第 3 章 · 动态追踪底座：`ptrace` 之死与 `perf` + eBPF 工程架构

线上高压排障的第一铁律是观测工具本身绝不能成为压垮系统的最后一根稻草。

### 3.1 为什么严禁对高并发生产主进程裸跑无过滤 `strace -f`

`strace` 底层依赖调试接口 `ptrace`，挂上高并发多线程服务时会触发致命的同步串行化 [[16]](https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html)：

![ptrace 每次调用停启两次，高并发吞吐暴跌超 90%](assets/05-syscall-lock-ebpf/fig-05.svg)

如上图上半段所示，`strace -fp <pid>` 给所有子线程打上 `_TIF_SYSCALL_TRACE` 标志后，业务每调一次系统调用都会在入口与出口各被 `SIGTRAP` 强制挂起为 `TASK_TRACED` 一次：单次调用停启进程 `2 次`、往返触发 `4 次` 上下文切换（附加 `5000–20000 ns` 延迟），且全机数十个并发业务线程的停启信号全部漏斗式串行交给单线程 `strace` 进程逐个处理。Brendan Gregg 实测表明高频系统调用下 `strace` 可令程序暴慢 `440 倍`，线上高并发网关吞吐瞬间下降超 `90%` [[16]](https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html)。生产统计系统调用一律改用内核态原地聚合的 eBPF `syscount` 或 `bpftrace`。

### 3.2 PMU 硬件计数器采样（`perf`）与四大栈回溯机制

CPU 内置的 PMU（性能监控单元）按硬件周期或缓存事件递增计数器。执行 `perf record -F 99 -a -g -- sleep 15` 时，每核按 `99 Hz`（错开 `100 Hz` 定时器锁步共振）触发 NMI 不可屏蔽中断记录 `RIP` 与调用栈，整机 CPU 开销稳定 `< 1%`。栈回溯共有四条技术路线 [[17]](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer) [[18]](https://docs.kernel.org/arch/x86/orc-unwinder.html)：

1. **Frame Pointer（FP，帧指针 `RBP`/`X29`）**：函数序言维护 `RBP` 链表，内核与 eBPF 顺链表读取几十字节即可微秒级拿到完整栈。Fedora 38+ 与 Ubuntu 24.04 LTS 已默认全量启用 `-fno-omit-frame-pointer`（Fedora 提案列出的损耗：内核编译慢 `2.4%`、Blender 渲染慢 `2%`、CPython 基准慢 `1%–10%`）[[17]](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer)；Go 原生自带 FP，JVM 需加 `-XX:+PreserveFramePointer`。
2. **DWARF（`--call-graph dwarf`）**：解析 `.eh_frame` 表，每次采样需将 `8–64 KiB` 原始用户栈拷入磁盘事后展开，CPU 与磁盘开销高且不支持 eBPF 内核态聚合。
3. **ORC Unwinder（Linux 4.14+ 内核栈专属）**：编译期由 `objtool` 生成紧凑 `.orc_unwind` 静态表，零帧指针损耗即可高速回溯内核栈 [[18]](https://docs.kernel.org/arch/x86/orc-unwinder.html)，但不覆盖用户态。
4. **LBR（硬件最后分支记录）**：硅片记录最近 `16–32` 跳分支，零开销但深调用栈会被截断。

### 3.3 eBPF 运行时：Verifier、JIT、BPF Maps 与 BTF + CO-RE

eBPF 在内核内提供 11 个寄存器、`512 B` 栈的受控虚拟机，依靠以下三项机制兼顾生产安全与免编译可移植 [[19]](https://docs.kernel.org/bpf/verifier.html) [[20]](https://nakryiko.com/posts/bpf-core-reference-guide/)：

![BTF 与 Verifier 让 eBPF 免装头文件安全运行于生产内核](assets/05-syscall-lock-ebpf/fig-07.svg)

1. **Verifier 静态证明机**：加载时遍历全部控制流分支，强制有界循环（复杂度上限 `100 万` 条模拟指令，杜绝死循环引发 RCU stall）与指针判空边界检查，异常访存经 `bpf_probe_read_*` 安全返回错误码，不会因此 Panic（前提是 Verifier 本身无缺陷，CVE-2021-3490 即 Verifier 边界跟踪漏洞导致内核越界读写）[[19]](https://docs.kernel.org/bpf/verifier.html)。
2. **JIT 与 BPF Maps**：JIT 将字节码直译为本机指令；`PERCPU_HASH`、`STACK_TRACE` 与 `RINGBUF` 在内核原地将百万次事件聚合为直方图，仅导出数 KiB 摘要。
3. **BTF + CO-RE（Compile Once – Run Everywhere）**：取代需在宿主机装百兆 `kernel-devel` 并在线跑 Clang 的早期 BCC 方案。内核内置 `/sys/kernel/btf/vmlinux` 自描述类型表（约 `3–6 MiB`），预编译的百 KiB 静态二进制在目标机加载时由 `libbpf` 自动重定位跨版本结构体字段偏移，毫秒级启动 [[20]](https://nakryiko.com/posts/bpf-core-reference-guide/)。

### 3.4 探针开销定界：`kprobe` vs `tracepoint` vs `fentry`

不同内核与用户态挂载点的单次触发开销差异显著（下面的 ns 区间是本文给的量级示意，随内核版本与 CPU 变化，上线前用 `bpftool prog show` 的 `run_time_ns` / `run_cnt` 在本机实测）[[21]](https://lwn.net/Articles/804937/) [[22]](https://www.brendangregg.com/offcpuanalysis.html)：

![fentry 跳板将单次探测压至 20–50 ns，生产严禁裸跑 ptrace](assets/05-syscall-lock-ebpf/fig-08.svg)

- **`kprobe` / `kretprobe`（`80–250 ns`）**：需将全套通用寄存器打包进 `struct pt_regs`，`kretprobe` 还需劫持返回栈帧，适合中低频内核函数临时排障。
- **静态 `Tracepoint`（`40–100 ns`）**：未启用时为 5 字节 `NOP` 零损耗，启用时静态跳转且字段契约跨版本稳定，适合长期常驻守护监控。
- **`fentry` / `fexit`（Linux 5.5+，量级 `20–50 ns`）**：借助 BTF 签名动态生成专属汇编跳板（BPF Trampoline），像普通 C 调用一样传参，省去 `pt_regs` 压栈，且 `fexit` 可同时读取入口参数与返回值；补丁说明称其调用开销相比 `kprobe`/`kretprobe`「几乎为零」[[21]](https://lwn.net/Articles/804937/)（`3–5 倍` 与 `20–50 ns` 为量级示意）。
- **慎用高频 `uprobe`（`600–1500 ns`）**：用户态 `int3` 软断点每次触发都要陷入 Ring 0 再返回，严禁挂在每秒百万次调用的内存分配或序列化热函数上。

## 第 4 章 · On-CPU 与 Off-CPU 双火焰图互补剖析方法论

面对突发吞吐下跌或 P99 毛刺，应先用 USE 方法（Utilization 使用率、Saturation 饱和度、Errors 错误数）在 60 秒内锁定受损子系统，再按线程运行态切入 On-CPU 与 Off-CPU 双火焰图 [[22]](https://www.brendangregg.com/offcpuanalysis.html)。

### 4.1 单机内核同步与执行路径的 USE 全景映射

| 内核观测对象 | 使用率（Utilization） | 饱和度 / 排队（Saturation） | 错误与退化信号（Errors） | 首选低开销命令 |
|---|---|---|---|---|
| 物理核执行与调度 | `mpstat -P ALL` 的 `%usr`、`%sys`、`%soft` | `vmstat` 的 `r` 列 > 核数、`runqlat` > `1 ms`、`nvcswch/s` 激增 | cgroups `nr_throttled` 递增、MCE（见 [SYS-01](./01-cpu-cache-hw.md)） | `mpstat 1`、`runqlat` |
| 系统调用与时钟源 | `%sys` 占比（常规 `< 15%`，警戒线 `> 30%`） | 单核每秒系统调用破 `500,000` 次 | `current_clocksource` 降级为 `hpet`/`acpi_pm`、`TSC unstable` | `syscount -P 5` |
| 内核自旋锁（`qspinlock`） | `perf top` 中 `native_queued_spin_lock_slowpath` 占比 | MCS 排队加深，IPC 跌破 `0.5` | `watchdog: BUG: soft lockup - CPU#X stuck for 22s!` | `perf record -F 99 -a -g` |
| 互斥锁与用户态 `futex` | 持锁临界区实际执行占比 | `klockstat` `Wait time`、`pidstat -w` `cswch/s` 上升 | `hung_task` 告警 `task blocked for more than 120s` | `klockstat`、`offcputime` |
| RCU 无锁读与回收 | `rcuop/*`、`rcu_sched` 内核线程 CPU 占比 | `/sys/kernel/debug/rcu/` 待回收回调积压 | `dmesg` 报 `rcu_sched self-detected stall`（超 `21 s`） | `dmesg -T` |

核心分流准则：CPU 跑满（单核或全机逼近 `100%`）必查 On-CPU 火焰图；CPU 空闲（如 `< 40%`）而请求超时、`cswch/s` 或 D 状态攀升，必查 Off-CPU 火焰图与唤醒栈 [[22]](https://www.brendangregg.com/offcpuanalysis.html)。

### 4.2 On-CPU 火焰图实战：识别自旋锁平顶山与系统调用税

标准采集流水线（支持 BTF 的现代内核也可直接运行 `profile-bpfcc -df 15` 原地聚合成折叠栈）：

```bash
$ perf record -F 99 -a -g -- sleep 15
$ perf script --header | stackcollapse-perf.pl | flamegraph.pl > oncpu.svg
```

火焰图纵轴为调用栈深度，横轴宽度即采样周期占比（字母序不代表时间先后），真正烧掉 CPU 周期的热点位于顶部的「平顶山（Plateau）」：
1. **用户态算力平顶**：落在序列化、正则或压缩函数。配合 `perf stat` 看 IPC：IPC `> 2.0` 属纯算力受限；IPC `< 0.6` 属访存/NUMA 跨跳受限（见 [SYS-06](./06-numa-pcie-iommu.md)）。
2. **`native_queued_spin_lock_slowpath` 平顶**：多核正困在 `qspinlock` 的 MCS 本地队列空转。顺着平顶往下看两层父栈即可锁定争用源——`dput`/`__d_lookup` 指向 VFS 目录项锁，`ep_poll_callback` 指向共享 `epoll` 锁，`nf_conntrack_in` 指向连接跟踪桶冲突。
3. **`entry_SYSCALL_64` 与 `read_hpet` 平顶**：进出内核边界或 `read_hpet` 占据宽底座，立即排查小块高频 `read`/`write`、KPTI 页表税与 `hpet` 时钟源退化。

### 4.3 Off-CPU 火焰图与唤醒栈（Wakeup Stack）：拼出「谁卡住了谁」

线程睡眠期间不在 CPU 上，PMU 采样完全盲视。Off-CPU 剖析（`offcputime`）挂载调度切换点 `finish_task_switch`：线程切出时记录时间戳 `ts_sleep`，重新上核时计算阻塞微秒数 `delta` 并按 `{用户栈 + 内核睡眠栈}` 在 BPF Map 中累加 [[22]](https://www.brendangregg.com/offcpuanalysis.html)：

```bash
$ offcputime-bpfcc -df -p 28410 --min-block-time 100 10 | flamegraph.pl --color=io --countname=us > offcpu.svg
```

然而在互斥锁争用现场，单看睡眠栈只能看到「工作线程卡在 `futex_wait_queue`（5.16 前叫 `futex_wait_queue_me`）」，看不出是谁霸占了这把锁。为此需叠加两件武器 [[22]](https://www.brendangregg.com/offcpuanalysis.html)：
1. **`offwaketime` 关联唤醒栈**：同时挂载 `sched_switch` 与 `sched_wakeup`，在持锁者 W 调用 `FUTEX_WAKE` 时抓取 W 的唤醒调用栈，与等待者 A 的睡眠栈上下拼接——一眼就能看到唤醒工作线程的竟是在锁内执行同步 `fsync()` 的后台线程。
2. **`klockstat` 量化内核锁持有与排队**：基于 BTF + `fentry` 统计内核锁：bcc 版 `klockstat-bpfcc` 只跟踪 `mutex`，要看 `rwsem`（如 `inode->i_rwsem`、`mmap_lock`）需用 libbpf-tools 版 `klockstat`：

```bash
$ klockstat-bpfcc -d 5 -n 5
Caller                                 Avg Wait    Count   Max Wait   Avg Hold   Max Hold
b'vfs_unlink+0x84'                      14.8 ms     1240    89.2 ms    18.5 us    410.0 us
b'open_last_lookups+0x1b2'              12.3 ms     8910    88.7 ms     4.2 us     95.0 us
```

若 `Avg Hold` 达数十毫秒，需把慢 I/O 移出临界区；若 `Avg Hold` 仅数微秒而 `Avg Wait` 达十余毫秒，说明并发争抢度（`Count`）超载，必须做分片拆锁。

## 第 5 章 · 典型故障复盘

### 5.1 【示意】值班误敲 `strace -fp` 引发核心网关吞吐跌超 `90%` 雪崩

故障现象（`ptrace` 生产反模式，开销机制见 [[16]](https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html)）：某承载 `85,000 req/s` 的 API 网关晚高峰偶发 `0.2%` 连接重置。值班人员登录线上节点排查哪条调用返回了 `ECONNRESET`，敲下了高危命令 `strace -fp 19284 -T -tt -o /tmp/gw.strace`。不到 `2 秒`，该节点吞吐断崖跌至 `5,200 req/s`（跌幅 `93.9%`，远超 `90%`），P99 延迟打满 `3000 ms` 超时，探活失败摘流后引发邻近节点连锁过载，且日志文件迅速写满磁盘。

根因与修复：网关 32 个工作线程每秒产生约 `420,000` 次系统调用；`ptrace` 每次调用强制停启 `2 次`、切换 `4 次`（附加 `5000–20000 ns`），每秒 `84 万` 次 `SIGTRAP` 全部漏斗式串行压给单线程 `strace` 进程，将 32 核并行退化为单核串行。终止 `strace`（确认无残留 `T` 停止态子线程）恢复集群后，改用 Tracepoint + eBPF 在内核态原地过滤异常错误码（整机 CPU 增量 `< 0.5%`）：

```bash
$ bpftrace -e 'tracepoint:syscalls:sys_exit_read /pid == 19284 && args->ret < 0 && args->ret != -11/ { @[-args->ret] = count(); }'
```

10 秒内零抖动锁定错误码 `104`（`ECONNRESET`），最终修复上下游空闲连接超时倒挂配置。

### 5.2 【示意】云主机时钟源从 `tsc` 退化至 `xen`/`hpet` 致 `%sys` 升至 `68%`

故障现象（云主机时钟源退化典型模式，Xen 时钟源背景见 [[6]](https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html)）：某实时竞价集群扩容新机型批次后，承接同等流量时整机 CPU 从老节点的 `32%` 涨至 `91%`，其中 `%sys` 从 `6%` 升至 `68%`，P99 延迟翻了 `2.8 倍`。

定界与修复：运行 `syscount-bpfcc -P -d 5` 发现新节点每秒触发 `1,850,000` 次 `clock_gettime` 系统调用，而老节点该计数为 `0`。检查时钟源揭晓真相：

```bash
$ cat /sys/devices/system/clocksource/clocksource0/current_clocksource
hpet
$ dmesg | grep -i tsc
[    1.842019] clocksource: timekeeping watchdog on CPU12: Marking clocksource 'tsc' as unstable because the skew is too large
```

因主板 C-State 微码缺陷（早期 EC2 Xen 虚机的默认时钟源就是 `xen` 而非 `tsc` [[6]](https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html)），内核将时钟源降级为 `hpet`，导致 `< 20 ns`（`15 ns`）的 vDSO `rdtsc` 用户态旁路关闭，每次打点全部跌落为耗时 `1400 ns` 的系统调用与 `hpet` 寄存器串行争抢，On-CPU 火焰图中 `read_hpet` 占比超 `55%`。升级固件恢复跨核同步并将 `current_clocksource` 切回 `tsc` 后，`%sys` 即刻回落至 `6%`。

### 5.3 【示意】百核节点并发目录巡检引爆 `qspinlock` 争抢与 `21 s` RCU Stall

故障现象（多核 VFS 锁与 RCU Stall 典型故障模式 [[10]](https://lwn.net/Articles/590243/) [[15]](https://docs.kernel.org/RCU/stallwarn.html)）：双路 `128` 核高密混部节点每逢整点突发十余秒假死，`dmesg` 抛出 `rcu: INFO: rcu_sched self-detected stall on CPU (21002 ticks this GP)`，调用栈卡在 `shrink_dentry_list -> _raw_spin_lock -> native_queued_spin_lock_slowpath`。

根因与修复：整点多个合规与采集 Agent 多线程并发扫描 `/proc` 与百万级小文件目录，在 `128` 核上触发 USL 逆向坍塌，父目录 `d_lock` 与 LRU `qspinlock` 空转吞掉整机 `62%` CPU；同时老旧巡检内核模块在 `rcu_read_lock()` 内遍历巨型哈希表并等锁，超 `21 s`（`21000 ms`）未上报静默态阻塞了全局宽限期 [[15]](https://docs.kernel.org/RCU/stallwarn.html)。通过打散定时巡检、改用 eBPF 事件订阅替代 `/proc` 轮询，并升级合入长循环 `cond_resched()` 的内核补丁，节点 `%sys` 稳定压回 `4%` 以下。

## 第 6 章 · Runbook：系统调用异常、锁争用与生产安全剖析清单

遇到单机 `%sys` 飙高、CPU 空闲却出现 P99 毛刺或内核锁告警时，严禁裸跑 `strace -f` 或盲目重启销毁现场，按以下 12 步无损剖析清单逐项定界：

![先分流切换类型，再用 On/Off-CPU 双图锁定根因](assets/05-syscall-lock-ebpf/fig-09.svg)

- [ ] **1. 分流整机 CPU 态占比与单核偏斜**：执行 `mpstat -P ALL 1 3` 与 `vmstat 1 5`。判据：`%sys > 30%` 走系统调用与内核自旋锁分支（第 2–6 步）；CPU `< 50%` 而请求超时走 Off-CPU 阻塞分支（第 8–10 步）。
- [ ] **2. 区分自愿切换（`cswch/s`）与非自愿切换（`nvcswch/s`）**：执行 `pidstat -w -t -p <pid> 1 5`。判据：`cswch/s` 上涨查锁等待、慢 I/O 或 `epoll` 乒乓；`nvcswch/s` 上涨且 `vmstat` `r` 列超物理核数，查算力饱和或 cgroups `cpu.max` 节流（见 [SYS-11](./11-cgroups-v2-psi.md)）。
- [ ] **3. 核查活跃时钟源（`tsc`）与 vDSO 旁路状态**：执行 `cat /sys/devices/system/clocksource/clocksource0/current_clocksource` 与 `dmesg | grep -iE 'tsc|clocksource'`。判据：必须为 `tsc`（或 `kvm-clock`）；若退化为 `hpet` 或 `acpi_pm`（从 `< 20 ns` 恶化至 `1400 ns`），排查固件同步异常并恢复 `tsc`。
- [ ] **4. 审计 KPTI / Retpoline 缓解税与硬件 PCID 标志**：执行 `grep . /sys/devices/system/cpu/vulnerabilities/*` 与 `grep -o 'pcid\|invpcid' /proc/cpuinfo | sort -u`。判据：开启 `PTI`（`+100–300 ns` 税）的节点必须具备 `pcid`/`invpcid`（否则全刷 TLB 恶化至 `850 ns`）；在单租户物理隔离计算集群可按合规流程评估硬件免疫机型。
- [ ] **5. 用 eBPF `syscount` 统计调用频次与耗时（替代 `strace`）**：执行 `syscount-bpfcc -P -d 5` 与 `syscount-bpfcc -L -p <pid> -d 5`。判据：单进程超 `200,000 次/s` 且集中于小块 `read`/`write`、`futex` 或异常 `clock_gettime` 时，推进批量缓冲、`io_uring`（见 [SYS-04](./04-vfs-block-nvme.md)）或缩减锁冲突。
- [ ] **6. 采集 `99 Hz` PMU 计数与 On-CPU 火焰图抓自旋热点**：执行 `perf stat -a -d -- sleep 5` 与 `perf record -F 99 -a -g -- sleep 15`（JVM 需配 `-XX:+PreserveFramePointer`）。判据：采样开销 `< 1%`；若 `native_queued_spin_lock_slowpath` 宽度 `> 10%`，顺下方父栈定位争用锁并按 USL 收敛并发度（避开 `N_max=44` 这类逆向拐点）。
- [ ] **7. 严守生产 `ptrace` 禁令，内核态过滤捕获错误明细**：严禁对高并发主进程执行无过滤 `strace -fp <pid>`（防停启 `2 次`、切换 `4 次` 致吞吐跌超 `90%`）。判据：需抓错误码明细时，用 `bpftrace` 挂 `tracepoint:syscalls:sys_exit_*` 带 `/args->ret < 0/` 谓词原地过滤。
- [ ] **8. 抓取 Off-CPU 火焰图与唤醒栈（`offcputime` / `offwaketime`）**：CPU 不满却慢时，执行 `offcputime-bpfcc -df -p <pid> --min-block-time 100 10` 或 `offwaketime-bpfcc -df -p <pid> 10`。判据：按阻塞宽度定界 `io_schedule`、`ep_poll` 或 `futex_wait_queue`（5.16 前叫 `futex_wait_queue_me`），并由 Waker 栈锁定持锁慢线程。
- [ ] **9. 用 `klockstat` 透视内核互斥锁与读写锁排队**：执行 `klockstat-bpfcc -d 5 -n 10`。判据：`Avg Hold` 长则将慢 I/O 移出锁外，`Avg Hold` 短而 `Avg Wait`/`Count` 高则做哈希分片拆锁；用户态同进程锁确保启用 `FUTEX_WAIT_PRIVATE` 与 `CMP_REQUEUE`。
- [ ] **10. 用 `runqlat` 核查调度运行队列延迟**：执行 `runqlat-bpfcc -m 1 5`。判据：在线服务 p99 排队应 `< 1 ms`；若现 `10–100 ms` 尾桶，排查宿主机超卖、绑核冲突或 CFS 配额耗尽（见 [SYS-02](./02-process-scheduler.md)）。
- [ ] **11. 检查 `dmesg` 软死锁与 RCU Stall 告警**：执行 `dmesg -T | grep -iE 'stall|lockup|hung_task'`。判据：出现超 `21 s`（`21000 ms`）的 `rcu_sched self-detected stall` 时，按报错栈排查关抢占长循环、软中断霸核或 vCPU 饥饿，同时紧盯 Slab 防 `kfree_rcu()` 积压 OOM。
- [ ] **12. 审计常驻 eBPF 探针开销与挂载点选型**：临时开启 `sysctl -w kernel.bpf_stats_enabled=1` 采样 5 秒查 `bpftool prog show` 后关回 `0`。判据：高频内核追踪优先选 Linux 5.5+ `fentry`/`fexit`（`20–50 ns`）或 Tracepoint（`40–100 ns`），严禁在百万次/秒热函数挂 `uprobe`（`600–1500 ns`）。

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：PMU 硬件计数器微架构停顿拆解与决定自旋锁跨核代价的 MESI 一致性协议。
- 📎 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：衔接本文上下文切换与 `runqlat`，拆解 `__schedule()`、抢占点与 D 状态卡死。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：补充 KPTI 双页表背后的四级页表遍历、PCID 硬件标签与 `mmap_lock` 争用。
- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：VFS RCU-walk 无锁路径查找，以及 `io_uring` 如何免除高频 I/O 系统调用税。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：多插槽互连跨跳延迟如何加剧非队列锁的 USL 逆向吞吐坍塌。
- 📎 [SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)：`seccomp-bpf` 系统调用入口过滤开销与沙箱拦截机制对比。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：Amdahl 定律与通用扩展律（USL）公式汇总及 `tools/arith.py` 复算指南。

## 参考文献

[1] Linux Kernel Organization. Kernel Entries (Documentation/arch/x86/entry_64.rst) (2024) [https://docs.kernel.org/arch/x86/entry_64.html](https://docs.kernel.org/arch/x86/entry_64.html)

[2] Linux Kernel Organization. Page Table Isolation (PTI) (Documentation/arch/x86/pti.rst) (2024) [https://docs.kernel.org/arch/x86/pti.html](https://docs.kernel.org/arch/x86/pti.html)

[3] Jonathan Corbet. KAISER: Hiding the Kernel from User Space (LWN.net, 2017) [https://lwn.net/Articles/738975/](https://lwn.net/Articles/738975/)

[4] Linux Kernel Organization. Spectre Side Channels & Retpoline Mitigations (Documentation/admin-guide/hw-vuln/spectre.rst) (2024) [https://docs.kernel.org/admin-guide/hw-vuln/spectre.html](https://docs.kernel.org/admin-guide/hw-vuln/spectre.html)

[5] Linux man-pages Project. vdso(7) — Overview of the Virtual ELF Dynamic Shared Object (2024) [https://man7.org/linux/man-pages/man7/vdso.7.html](https://man7.org/linux/man-pages/man7/vdso.7.html)

[6] Brendan Gregg. The Speed of Time (2021) [https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html](https://www.brendangregg.com/blog/2021-09-26/the-speed-of-time.html)

[7] Chuanpeng Li, Chen Ding & Kai Shen. Quantifying the Cost of Context Switch (ACM Workshop on Experimental Computer Science, 2007) [https://dl.acm.org/doi/10.1145/1281700.1281702](https://dl.acm.org/doi/10.1145/1281700.1281702)

[8] Neil J. Gunther. Guerrilla Capacity Planning: A Tactical Approach to Planning for Highly Scalable Applications and Services (Springer, 2007) [https://link.springer.com/book/10.1007/978-3-540-31010-5](https://link.springer.com/book/10.1007/978-3-540-31010-5)

[9] Jonathan Corbet. Ticket Spinlocks (LWN.net, 2008) [https://lwn.net/Articles/267968/](https://lwn.net/Articles/267968/)

[10] Jonathan Corbet. MCS locks and qspinlocks (LWN.net, 2014) [https://lwn.net/Articles/590243/](https://lwn.net/Articles/590243/)

[11] Linux Kernel Organization. Generic Mutex Subsystem & Optimistic Spinning Design (Documentation/locking/mutex-design.rst) (2024) [https://docs.kernel.org/locking/mutex-design.html](https://docs.kernel.org/locking/mutex-design.html)

[12] Hubertus Franke, Rusty Russell & Matthew Kirkwood. Fuss, Futexes and Furwocks: Fast Userlevel Locking in Linux (Ottawa Linux Symposium, 2002) [https://www.kernel.org/doc/ols/2002/ols2002-pages-479-495.pdf](https://www.kernel.org/doc/ols/2002/ols2002-pages-479-495.pdf)

[13] Ulrich Drepper. Futexes Are Tricky (Red Hat, 2011) [http://web.archive.org/web/20261121045303/https://www.akkadia.org/drepper/futex.pdf](http://web.archive.org/web/20261121045303/https://www.akkadia.org/drepper/futex.pdf)

[14] Paul E. McKenney & Jonathan Walpole. What is RCU, Fundamentally? (LWN.net, 2007) [https://lwn.net/Articles/262464/](https://lwn.net/Articles/262464/)

[15] Linux Kernel Organization. Using RCU's CPU Stall Detector (Documentation/RCU/stallwarn.rst) (2024) [https://docs.kernel.org/RCU/stallwarn.html](https://docs.kernel.org/RCU/stallwarn.html)

[16] Brendan Gregg. strace Wow Much Syscall (2014) [https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html](https://www.brendangregg.com/blog/2014-05-11/strace-wow-much-syscall.html)

[17] Fedora Project. Changes/fno-omit-frame-pointer: Enable Frame Pointers by Default in Fedora 38 (2023) [https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer)

[18] Linux Kernel Organization. ORC Unwinder Documentation (Documentation/arch/x86/orc-unwinder.rst) (2024) [https://docs.kernel.org/arch/x86/orc-unwinder.html](https://docs.kernel.org/arch/x86/orc-unwinder.html)

[19] Linux Kernel Organization. eBPF Verifier Documentation (Documentation/bpf/verifier.rst) (2024) [https://docs.kernel.org/bpf/verifier.html](https://docs.kernel.org/bpf/verifier.html)

[20] Andrii Nakryiko. BPF CO-RE reference guide (2021) [https://nakryiko.com/posts/bpf-core-reference-guide/](https://nakryiko.com/posts/bpf-core-reference-guide/)

[21] Alexei Starovoitov. Introduce BPF trampoline ([PATCH v4 bpf-next 00/20], LWN.net 邮件存档, 2019) [https://lwn.net/Articles/804937/](https://lwn.net/Articles/804937/)

[22] Brendan Gregg. Off-CPU Analysis (2017) [https://www.brendangregg.com/offcpuanalysis.html](https://www.brendangregg.com/offcpuanalysis.html)

---

上一篇：[SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md) · [目录](./README.md) · 下一篇：[SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)

