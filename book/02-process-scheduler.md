# SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程

> **一句话**：整机平均 CPU 利用率只有 `40%` 甚至 `5%` 时，业务仍会遭遇百毫秒级 P99 调度毛刺或 `Load Average` 飙破 `200+`——前者源于单核微突发越过 `85%` 排队拐点（`50 μs` 任务排队涨至 `283.3 μs`）、内核态长路径缺抢占让位点或 `SCHED_FIFO` 实时线程霸核，后者源于 Linux 将不可中断睡眠（`TASK_UNINTERRUPTIBLE`，`D` 态）与可运行态（`R` 态）合并计入系统负载的口径。
>
> 🎯 **这篇文档解决什么问题**：线上最易误判的两类告警，一是「1 分钟 Load 冲上 `200+`，登入节点却见 `%usr + %sys` 仅 `5%` 且 `kill -9` 杀不掉卡死进程」；二是「64 核平均 CPU 不足 `40%`，RPC 却规律性报数十毫秒超时」。本篇从 `task_struct` 与 `clone()` 共享模型出发，拆解 Load Average 定点数衰减算式、五级调度类栈、Linux `6.6+` 从 CFS `vruntime` 向 **EEVDF（最早合格虚拟截止期优先）** 的演进、多核调度域（Scheduling Domains）排队算术、`PREEMPT_DYNAMIC` 抢占模式与 `D` 态锁连坐排障闭环。
>
> 使用方式：第 1 章剖析 `task_struct`、`R`/`S`/`D`/`Z` 状态机与 Load 真相；第 2 章拆解五级调度类、`sched_rt_runtime_us=950000` 护栏、CFS 权重/PELT 与 EEVDF 虚拟截止期裁决；第 3 章复算 M/M/1 拐点、利特尔法则与三级调度域均衡代价；第 4 章定位内核态不可抢占尖刺与 `/proc/<pid>/stack` 睡眠栈；第 5 章复盘三起公开事故。处理线上告警请直接翻第 6 章 12 条排障 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **Linux Load Average 度量「系统活跃需求（`R` 态 + `D` 态）」而非纯 CPU 繁忙度**。自 1993 年 Linux `0.99.14` 起，每 `5 s` 采样的活跃任务数同时包含 `TASK_RUNNING` 与阻塞在磁盘 DMA、NFS 或内核锁上的 `TASK_UNINTERRUPTIBLE`（`D` 态）任务 [[3]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)。当远端存储断连阻塞 `210` 个线程进入 `D` 态时，CPU 可低至 `5%`，1 分钟 Load 却冲上 `200+`；且 `D` 态为防并发 DMA 踩坏物理页而屏蔽 `SIGKILL`，`kill -9` 无法强杀 [[2]](https://lwn.net/Articles/288056/)。
- **五级调度类按严格静态层级抢占，严禁拆除 `95%` 实时带宽护栏**。`pick_next_task()` 依次扫描 `stop` → `dl` → `rt` → `fair` → `idle` [[1]](https://docs.kernel.org/scheduler/index.html)；只要 `rt_sched_class`（`SCHED_FIFO` / `SCHED_RR`，优先级 `1–99`）有就绪任务，`fair_sched_class`（普通业务、`sshd`、`kubelet`）连 `1 ns` 都拿不到。默认 `kernel.sched_rt_runtime_us = 950000`（`1000000 μs` 周期内限流 `95%`）为远程止血预留 `5%` 底线，严禁改为 `-1` [[6]](https://docs.kernel.org/scheduler/sched-rt-group.html)。
- **Linux `6.6+` 用 EEVDF 取代 CFS，靠「`lag ≥ 0` 资格过滤 + 最早虚拟截止期 `ve`」统一吞吐与延迟**。CFS（Linux `2.6.23 – 6.5`）仅按 `vruntime` 追踪权重份额（相邻 `nice` 差 `1.25x`），只能靠脆弱的启发式补丁弥补短任务响应 [[4]](https://docs.kernel.org/scheduler/sched-design-CFS.html) [[10]](https://lwn.net/Articles/925371/)；EEVDF（源自 Stoica 与 Abdel-Wahab `1995` 论文）引入请求切片 `slice`（默认基准 `0.75 ms`），在滞后量非负的合格集中优先调度虚拟截止期最早的短片任务 [[12]](https://dl.acm.org/doi/10.5555/898758) [[13]](https://docs.kernel.org/scheduler/sched-eevdf.html)。
- **整机均值 `40%` 掩盖不了微秒级单核过载，单核越过 `85%` 即触发排队指数发散**。按 M/M/1 模型，纯执行 `S=50 μs` 的任务在 `40%` 利用率下排队仅 `33.3 μs`（驻留 `83.3 μs`）；单核瞬时冲到 `85%` 时排队飙至 `283.3 μs`（驻留 `333.3 μs`），`95%` 时达 `950.0 μs`（驻留 `1000.0 μs`）。调度器需在 `0.5 ms` 缓存热窗口与跨 NUMA 偷取（访存从 `80 ns` 涨至 `140 ns`）间权衡 [[14]](https://docs.kernel.org/scheduler/sched-domains.html)。
- **低队列长度下的百毫秒 `runqlat` 毛刺，多源于内核态不可抢占长路径**。`preempt=none` 下同核线程执行内核态 `munmap` 耗时 `40 ms` 不让位时，`t=2 ms` 唤醒的 RPC 线程需干等 `38 ms`；Linux `5.12+` 可通过 `PREEMPT_DYNAMIC` 切换 `preempt=voluntary` 或 `preempt=full` 消除霸核毛刺 [[15]](https://lwn.net/Articles/831676/) [[16]](https://lwn.net/Articles/990289/)。

本文把全书四个核心维度落到单机调度现场：**执行与调度**穿透唤醒选核、EEVDF 裁决、排队算术与内核抢占；**地址与容量**核算 `task_struct` 与内核栈开销、`clone(CLONE_VM)` 页表共享、跨核 Cache 失效与 `pid_max` 上限；**持久化与吞吐**拆解块层 DMA 与 NFS 阻塞如何制造 `D` 态并推高负载；**隔离与护栏**建立 `sched_rt_runtime_us` 限流、Housekeeping 核隔离、`hung_task_panic=0` 与 cgroups 节流防线。

![单次唤醒到上核跨越四道关卡，任一阻塞都会拉长尾延迟](assets/02-process-scheduler/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内核机制与参数 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 任务模型与 Load 真相 | 为什么 CPU 仅 `5%` 时 Load 飙到 `200+`，且 `kill -9` 杀不死进程？ | `task_struct`、`clone()`、`R/S/D/Z`、`calc_global_load` | `vmstat 1`、`ps -eo state,wchan` |
| 第 2 章 · 调度类与 CFS→EEVDF | RT 线程为何会饿死 SSH？Linux `6.6+` 换成 EEVDF 后改了什么？ | 五级 `sched_class`、PELT、`lag`、虚拟截止期 `ve` | `chrt -p`、`/sys/kernel/debug/sched/` |
| 第 3 章 · 多核均衡与排队算术 | 64 核平均 CPU `40%` 时，为什么 P99 尾延迟依然频繁超时？ | M/M/1 拐点、Little 定律、`SMT/MC/NUMA` 调度域 | `mpstat -P ALL 1`、`perf stat` |
| 第 4 章 · 抢占模式与 D 态排障 | `r` 队列不长却偶发 `40 ms` 调度毛刺？`D` 态锁连坐如何抓栈？ | `PREEMPT_DYNAMIC`、`cond_resched`、`khungtaskd` | `runqlat`、`perf sched`、`/proc/pid/stack` |
| 第 5–6 章 · 故障复盘与 Runbook | 多核空置 Bug、NFS `hung_task_panic` 雪崩怎么防？如何按步止血？ | Wasted Cores、`mmap_lock` 连坐、12 项检查表 | `sysrq-trigger`、`dmesg -T` |

## 第 1 章 · `task_struct` 统一抽象、状态机转换与 Load Average 口径真相

在 Linux 内核（`include/linux/sched.h`）中，单线程进程、POSIX 线程（`pthread`）、Go runtime 系统线程 `M` 与内核工作线程（`kworker`）不设两套数据结构，统一抽象为调度实体 **`struct task_struct`** [[1]](https://docs.kernel.org/scheduler/index.html)。

### 1.1 `clone()` 资源共享位图与用户/内核任务统一模型

64 位 Linux `6.6` 中单个 `task_struct` 约占 `8 KiB`–`10 KiB` Slab 内存，外加独立内核栈（x86_64 默认 `THREAD_SIZE = 16 KiB`，即 `4` 个 `4 KiB` 页）[[1]](https://docs.kernel.org/scheduler/index.html)。“进程”与“线程”仅取决于 `clone()` / `clone3()` 传入的资源共享位图：

- **独立进程（`fork()`）**：不传共享标志，深拷贝独立的 `mm_struct`（基于写时复制共享只读页，见 [SYS-03](./03-virtual-memory-oom.md)）、`files_struct`、`fs_struct` 与 `sighand_struct`；内核标识 `task->pid` 与线程组 `task->tgid` 相等（即用户态 `getpid()`）。
- **用户态多线程（`pthread_create()`）**：调用 `clone(CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD | ...)`。新 `task_struct` 拥有独立寄存器与 `16 KiB` 内核栈，但 `mm`、`files`、`sighand` 指针**直接指向父任务同一份结构体**。同组线程共享 `tgid`，各自 `task->pid` 对应 `/proc/<tgid>/task/<tid>` 中的 TID；同进程线程在同核切换时因 `prev->mm == next->mm`，无需重载 `CR3` 页表基址，省去非全局 TLB 冲刷开销（见 [SYS-01](./01-cpu-cache-hw.md)）。
- **纯内核线程（`kthreadd` 派生族）**：由 PID `2` 的 `kthreadd` 创建（如 `ksoftirqd/N`、`kworker/*`、`kcompactd0`、`migration/N`），无用户地址空间，**`task->mm == NULL`**。从用户进程 A 切向内核线程 K 时，内核启用 **Lazy TLB** 直接令 `K->active_mm` 借用 A 的页表，避免无谓刷 TLB [[1]](https://docs.kernel.org/scheduler/index.html)。

通过 `/proc/<pid>/status` 可直接核查线程组规模与自愿/非自愿切换计数（内核线程无 `VmRSS` 行）：

```bash
$ grep -E '^(Name|State|Tgid|Pid|PPid|Threads|VmRSS|voluntary|nonvoluntary)' /proc/24810/status
Name:   envoy-wrk-3
State:  S (sleeping)
Tgid:   24801
Pid:    24810
PPid:   1
Threads:        64
VmRSS:    1428560 kB
voluntary_ctxt_switches:        9841205
nonvoluntary_ctxt_switches:     142890
```

TID `24810` 隶属 `Tgid 24801` 旗下共享 `1,428,560 KiB` 物理内存的 `64` 个工作线程；主动阻塞让核（`voluntary_ctxt_switches`）`984` 万次，时间片耗尽或被高优抢占的被动切换（`nonvoluntary_ctxt_switches`）`14.2` 万次。

### 1.2 任务状态机与 `D` 态屏蔽 `SIGKILL`、`Z` 态耗尽 PID 的底层机制

围绕 `task_struct->__state`，生产排障核心关注四类状态转换：

![D 态等待 DMA 完成前屏蔽强杀，与 R 态同计入负载](assets/02-process-scheduler/fig-02.svg)

1. **`TASK_RUNNING`（`R` 态：运行中或就绪排队）**：同时代表「正在核上执行」与「在单核运行队列（`struct rq`）中排队待命」。看到 `R` 态未必正在消耗 CPU，可能堵在长队列末尾。
2. **`TASK_INTERRUPTIBLE`（`S` 态：可中断睡眠）**：如阻塞在 `epoll_wait`、`futex` 或 `nanosleep`，挂入等待队列（`wait_queue_head_t`），占 `0%` CPU；收到事件或信号（含 `SIGTERM`/`SIGKILL`）立即唤醒置回 `R` 态并返回 `-EINTR`。
3. **`TASK_UNINTERRUPTIBLE`（`D` 态：不可中断睡眠）**：敲 `kill -9 <pid>` 返回 `0` 却杀不掉的根源在于**保护物理页与 DMA 一致性**。当进程发起磁盘直读/写，内核将分配的物理页总线地址填入 NVMe 或 RAID 卡 DMA 环后调用 `io_schedule()` 入睡；若此时响应 `SIGKILL` 销毁进程并把物理页回收重分给其他数据库进程，稍后慢盘 DMA 完成写回将直接造成静默内存踩踏！因此在底层 I/O 或内核锁（`inode_lock`、`mmap_lock`）解除引用前，`SIGKILL` 仅置位挂起位，待唤醒回内核态后才自毁退出。Linux `2.6.25` 虽增设 **`TASK_KILLABLE`** 允许 `SIGKILL` 打断部分 NFS 软等待 [[2]](https://lwn.net/Articles/288056/)，但块层 DMA、日志刷盘与核心读写锁慢路径仍必须保持纯 `D` 态。
4. **`EXIT_ZOMBIE`（`Z` 态：僵尸残留）**：进程执行 `do_exit()` 已释放全部内存（`mm_struct`）与文件句柄，仅保留空 `task_struct` 外壳（`8 KiB`–`10 KiB`）和 `1 个 PID 槽`位存放退出码供父进程 `wait4()` 收割。僵尸已死，对其发 `kill -9` 无效；若父进程漏收割导致僵尸累积破 `10000` 个，将耗尽 `/proc/sys/kernel/pid_max`（默认 `32768` 或 `4194304`）引发全机 `fork` 失败 [[20]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)（容器 `PID 1` 僵尸问题见 [SYS-10](./10-linux-namespaces.md)）。

### 1.3 为什么 CPU 仅 `5%` 时 Load Average 却飙破 `200+`？

Brendan Gregg 考证过 Linux 负载口径的由来 [[3]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)：传统 Unix 只统计 `R` 态队列长度；1993 年 Linux `0.99.14` 合入 Matthias Urlichs 补丁，认为慢磁盘拖慢系统也应反映为高负载，遂将瞬时采样值 $`n(t)`$ 定义为**全核可运行数与不可中断睡眠数之和**（`kernel/sched/loadavg.c`）：

$$n(t) = \sum_{c \in \text{CPUs}} \left(\text{rq}_c.\text{nr\_running} + \text{rq}_c.\text{nr\_uninterruptible}\right)$$

为避免百核争抢全局原子变量并兼容 `NO_HZ` 省电模式，`nr_uninterruptible` 分散记录在各核 `rq` 上定期汇总 [[3]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)。内核每 **`5 s`**（`LOAD_FREQ = 5 * HZ + 1`）用 `11 bit` 定点数（`FIXED_1 = 2048`，衰减因子 `EXP_1 = 1884`、`EXP_5 = 2014`、`EXP_15 = 2037`，对应 $`e^{-5/60} \approx 0.9200`$、$`e^{-5/300} \approx 0.9835`$、$`e^{-5/900} \approx 0.9945`$）递推 `1`、`5`、`15` 分钟阻尼移动均值：

$$L_m(t) = L_m(t - 5\text{s}) \cdot e^{-\frac{5}{60m}} + n(t) \cdot \left(1 - e^{-\frac{5}{60m}}\right), \quad m \in \{1, 5, 15\}$$

一旦 NFS 断连或 NVMe 盘假死使 `210` 个业务线程同时卡进 `D` 态（均不耗 CPU，全机仅监控探针占 `5%` CPU，`vmstat` 为 `r = 1`、`b = 210`），持续 `180 s` 后 1 分钟 Load 即越过 $`211 \times (1 - e^{-3}) \approx 200.5`$，形成「**Load `200+` 而 CPU 仅 `5%`**」的典型现场。线上接警后应第一时间对照下表在 `5 s` 内完成故障定性：

![Load 飙破 200 而 CPU 仅 5%，根因必在 D 态阻塞](assets/02-process-scheduler/fig-03.svg)

在 `64` 核生产节点上：① **CPU 算力打满**表现为 `1m Load` `128.0`、CPU `98%`、`vmstat r / b` 为 `128 / 0`（`R` 态扎堆），此时用 `perf top` 抓热点；② **盘 / NFS 挂死**表现为 `1m Load` `200+`、CPU 仅 `5%`、`r / b` 为 `1 / 210` 且 `D` 态刷屏，应立即读 `/proc/<pid>/stack`；③ **用户态锁争用**（如堵在 `futex`）属 `S` 态不计入负载，吞吐跌底而 `1m Load` 仅 `4.2`、CPU `18%`、`r / b` 为 `2 / 0`，需靠 `offcputime` 抓锁栈（见 [SYS-05](./05-syscall-lock-ebpf.md)）；④ **父进程漏收割**致 `Z` 态破 `10000` 时，`1m Load` 仅 `1.5`、CPU `6%`、`r / b` 为 `1 / 0`，查 `PPID` 修 `wait4` 即可。

## 第 2 章 · 调度类优先级栈与从 CFS 到 EEVDF（Linux 6.6+）的演进

时钟中断、任务睡眠或唤醒抢占触发 `__schedule()` 时，`pick_next_task(rq)` 按**五级调度类（`struct sched_class`）静态优先级栈**自顶向下挑选下一个上核任务 [[1]](https://docs.kernel.org/scheduler/index.html) [[4]](https://docs.kernel.org/scheduler/sched-design-CFS.html)。

### 2.1 五级 `sched_class` 抢占铁律与 `950000 μs` 实时带宽护栏

在 Linux `6.6` 的 `kernel/sched/core.c` 中，只要上层调度类返回非空任务，立即切换上核，绝不向下层扫描：

![五级调度类严格按序抢占，RT 限流 95% 为普通任务留生路](assets/02-process-scheduler/fig-04.svg)

1. **`stop_sched_class`（最高特权停机类）**：每核专属内核线程 `migration/N`，负责 CPU 热插拔下线、跨核强迁与 `kpatch` 停机打桩，无条件抢占一切任务且不对用户态开放。
2. **`dl_sched_class`（硬实时截止期类，`SCHED_DEADLINE`）**：采用 **CBS + EDF** 算法 [[5]](https://docs.kernel.org/scheduler/sched-deadline.html)，按 `sched_setattr()` 声明的 `{runtime, deadline, period}` 做全局算力准入校验（总带宽超限直接拒收返回 `-EBUSY`）。
3. **`rt_sched_class`（POSIX 实时类，`SCHED_FIFO` / `SCHED_RR`）**：含 `1–99` 级实时优先级（数值越大越高，`chrt -p` 可查）[[6]](https://docs.kernel.org/scheduler/sched-rt-group.html)。`SCHED_FIFO` 无时间片，不主动阻塞就永远霸核；`SCHED_RR` 仅在同级间轮转。由于 `sshd`、`kubelet` 与线程化软中断 `ksoftirqd/N` 默认均属下层 `fair_sched_class`，一旦实时线程死循环将造成 100% 饥饿。Linux 默认开启 **RT 带宽护栏** [[6]](https://docs.kernel.org/scheduler/sched-rt-group.html)：
   ```bash
   $ sysctl kernel.sched_rt_period_us kernel.sched_rt_runtime_us
   kernel.sched_rt_period_us = 1000000
   kernel.sched_rt_runtime_us = 950000
   ```
   即每 `1000000 μs`（`1 s`）窗口内实时类最多运行 `950000 μs`（**`95%`**，图 04 标注 `950000 / 1000000 μs`），触顶后强制冻结 `50 ms`（`5%`）留给 `sshd` 止血并在 `dmesg` 告警 `sched: RT throttling activated`。**严禁将 `sched_rt_runtime_us` 设为 `-1`**！
4. **`fair_sched_class`（公平调度类，`SCHED_NORMAL` / `SCHED_BATCH`）**：承载 `99.9%` 业务进程，使用 **`nice -20..19`**（映射静态优先级 `100`–`139`）。Linux `2.6.23 – 6.5` 由 **CFS** 驱动，Linux **`6.6+`** 切换为 **EEVDF** [[10]](https://lwn.net/Articles/925371/) [[13]](https://docs.kernel.org/scheduler/sched-eevdf.html)。
5. **`idle_sched_class`（空闲兜底类）**：队列全空时由 `swapper/N`（PID `0`）执行 `MWAIT` 切入 C-State 休眠（深 C-State 唤醒延迟见 [SYS-01](./01-cpu-cache-hw.md)）。

### 2.2 CFS 的 `vruntime`、nice `1.25x` 乘法权重与 PELT 几何衰减

统治 Linux 十六年的 **CFS** 用**虚拟运行时间（`vruntime`，单位 `ns`）**度量任务已获加权算力，并以左缓存红黑树（`rb_root_cached`，最左节点 `rb_leftmost` $`O(1)`$ 读取，重插 $`O(\log N)`$）每次挑 `vruntime` 最小的任务上核 [[4]](https://docs.kernel.org/scheduler/sched-design-CFS.html)。

**1. `nice` 的 `1.25x` 等比权重表**。`sched_prio_to_weight[40]` 将 `nice 0` 定为 $`W_0 = 1024`$，每调低 1 级权重乘约 **`1.25`** [[7]](https://docs.kernel.org/scheduler/sched-nice-design.html)：

```c
const int sched_prio_to_weight[40] = {
 /* -20 */ 88761, 71755, 56483, 46273, 36291, /* -15 */ 29154, 23254, 18705, 14949, 11916,
 /* -10 */  9548,  7620,  6100,  4904,  3906, /*  -5 */  3121,  2501,  1991,  1586,  1277,
 /*   0 */  1024,   820,   655,   526,   423, /*   5 */   335,   272,   215,   172,   137,
 /*  10 */   110,    87,    70,    56,    45, /*  15 */    36,    29,    23,    18,    15,
};
```

双任务争用时调高 1 档（如 `1277` vs `1024`），算力占比变为 $`1.25 / 2.25 = 55.6\%`$ 对 $`44.4\%`$，即**每差 1 级 `nice` 偏移约 `10%` CPU 份额**。物理执行 $`\Delta t`$ 后虚拟时间推进：

$$\Delta \text{vruntime}_i = \Delta t \times \frac{1024}{w_i}$$

高权重任务 `vruntime` 涨得慢从而多占核；CFS 在目标周期 `sched_latency`（常见默认 `6 ms`）内按权重切分物理时长 [[4]](https://docs.kernel.org/scheduler/sched-design-CFS.html)。

**2. PELT 指数衰减追踪**。为支撑跨核均衡与 `schedutil` 调频，Linux `3.8` 引入 **PELT**（EEVDF 时代沿用），按 **`1024 μs`** 微窗与 **`32 ms` 半衰期**计算任务及 cgroup `cfs_rq` 的几何级数负载 [[8]](https://lwn.net/Articles/531853/) [[9]](https://docs.kernel.org/scheduler/sched-pelt.html)：

$$L_{\text{PELT}} = u_0 + u_1 y + u_2 y^2 + \dots + u_k y^k, \quad y^{32} = 0.5 \implies y \approx 0.978572$$

### 2.3 EEVDF 如何用滞后量（`lag`）与虚拟截止期（`ve`）终结启发式抢占补丁

CFS 的根本短板在于 **`vruntime` 只编码了权重份额，没有编码延迟需求（Slice）**！当高权重批处理线程 A（希望连跑 `12 ms` 保缓存）与普通权重 RPC 线程 B（每次仅跑 `200 μs` 需立即响应）同核时，CFS 只能靠 `WAKEUP_PREEMPTION`、`START_DEBIT` 等十余个经验启发式补丁勉强平衡，极易顾此失彼 [[10]](https://lwn.net/Articles/925371/)。

![EEVDF 用虚拟截止期替代补丁，兼顾 0.75 ms 低延迟与公平](assets/02-process-scheduler/fig-05.svg)

Linux `6.6` 合入的 **EEVDF**（源自 Stoica 与 Abdel-Wahab `1995` 论文）将「份额权重 $`w_i`$」与「请求时间片 $`r_i`$（`slice`）」正交解耦 [[11]](https://lwn.net/Articles/969062/) [[12]](https://dl.acm.org/doi/10.5555/898758) [[13]](https://docs.kernel.org/scheduler/sched-eevdf.html)：

1. **滞后量（`lag`）卡定参选资格（`lag ≥ 0`）**：定义理想应得服务量 $`S_i(t)`$ 与实得服务量 $`s_i(t)`$ 之差为 $`\text{lag}_i(t) = S_i(t) - s_i(t)`$，全队列满足 $`\sum_i \text{lag}_i(t) = 0`$。唯有 **`lag≥0`**（等价于虚拟起点 $`v_i \le V(t)`$，内核欠该任务时间）才进入**合格集（Eligible）**；刚跑完长片透支份额的任务 $`\text{lag}_i < 0`$ 暂失资格，杜绝短片任务饿死后台任务。
2. **合格集内取最早虚拟截止期（`ve`）**：任务携带请求切片 $`r_i`$（Linux `6.6+` 默认基准 `base_slice` 约 **`0.75 ms`**，随核数 `1 + ilog2(ncpus)` 对数放缩），虚拟截止期为：
   $$v_{e,i} = v_i + \frac{r_i}{w_i}$$
   内核用子树缓存最小 `min_vruntime` 的增强红黑树，在 $`O(\log N)`$ 时间内选出满足 $`v_i \le V(t)`$ 且 $`v_{e,i}`$ 最小的任务上核。

同权重（$`w=1024`$，$`v_A=v_B=0`$）下，批处理 A 请求 `12 ms`（$`v_{e,A}=12\text{ ms}`$），RPC 线程 B 请求默认 `0.75 ms`（$`v_{e,B}=0.75\text{ ms}`$）：B 因截止期更早立即先跑 `0.75 ms` 发回响应，跑完后 $`\text{lag}_B < 0`$ 自动让核给 A，无需任何启发式补丁即兼顾低延迟与长期 `50% : 50%` 公平。Linux `6.6+` 已移除旧版 `sched_min_granularity_ns` 等 `sysctl`，统一通过 debugfs 观测 [[11]](https://lwn.net/Articles/969062/)：

```bash
$ cat /sys/kernel/debug/sched/base_slice_ns
2250000
$ head -n 20 /sys/kernel/debug/sched/debug
```

## 第 3 章 · 多核负载均衡（Sched Domains）、唤醒亲和与 Runqueue 排队算术

监控面板上 `64` 核节点的 `1 分钟` 平均 CPU 利用率只有 `40%`，上游却频繁报几十毫秒 P99 超时——根源在于分钟级均值抹平了百微秒级流量微突发（Microburst）与中断偏斜，而单核等待延迟随利用率呈 $`1 / (1 - \rho)`$ 渐近爆炸。

### 3.1 单核 `85%` 排队拐点（M/M/1）与并发膨胀（利特尔法则）复算

设单次请求在单核上的纯指令执行时间为 $`S = 50\text{ }\mu\text{s}`$（`S=50 μs`），按 M/M/1 模型，瞬时利用率 $`\rho`$ 下的平均总驻留时间 $`W`$ 与排队等待 $`W_q`$ 为：

$$W = \frac{S}{1 - \rho}, \qquad W_q = W - S = \frac{\rho \cdot S}{1 - \rho}$$

调用配套算术脚本 `tools/arith.py` 复算关键档位：

```bash
$ python3 tools/arith.py mm1 50 40
queue wait 33.3 us, mean sojourn 83.3 us
$ python3 tools/arith.py mm1 50 85
queue wait 283.3 us, mean sojourn 333.3 us
$ python3 tools/arith.py mm1 50 95
queue wait 950.0 us, mean sojourn 1000.0 us
```

将 `20%` 至 `95%` 七个档位复算结果展开（对应图 06，`y` 轴 `0`–`1100` μs）：

| 单核瞬时利用率 $`\rho`$ | `20%` | `40%` | `60%` | `75%` | **`85%`（拐点）** | `90%` | `95%` |
|---|---|---|---|---|---|---|---|
| 纯 CPU 执行耗时 $`S`$ | `50 μs` | `50 μs` | `50 μs` | `50 μs` | **`50 μs`** | `50 μs` | `50 μs` |
| 平均排队等待 $`W_q`$ | `12.5 μs` | `33.3 μs` | `75.0 μs` | `150.0 μs` | **`283.3 μs`** | `450.0 μs` | `950.0 μs` |
| 平均总驻留时间 $`W`$ | `62.5 μs` | `83.3 μs` | `125.0 μs` | `200.0 μs` | **`333.3 μs`** | `500.0 μs` | `1000.0 μs` |

![单核越过 85% 拐点，50 μs 任务排队飙至 283.3 μs](assets/02-process-scheduler/fig-06.svg)

`40%` 利用率下任务排队仅 `33.3 μs`（总驻留 `83.3 μs`）；一旦微突发将单核瞬时利用率推过 **`85%` 拐点**，排队飙至 **`283.3 μs`**（纯执行耗时的 `5.67` 倍），总驻留达 **`333.3 μs`**；`95%` 时排队更冲到 `950.0 μs`、驻留 `1000.0 μs`（P99 驻留约 $`4.6 \times W = 4.6\text{ ms}`$）。

再叠加**利特尔法则** $`L = \lambda \times W`$：吞吐率 $`\lambda = 20000\text{ req/s}`$ 的网关节点，当单请求端到端驻留升至 $`W = 15\text{ ms}`$ 时：

```bash
$ python3 tools/arith.py little 20000 15
in-flight concurrency 300.0
```

节点内同时在途并发达 **`300.0`**，数百个活跃上下文激烈争抢运行队列与锁。若容器还配置了 CPU 配额（如 `100 ms` 周期配额 `200 ms`、开启 `16` 线程，`python3 tools/arith.py cfs 200 100 16` 算得 `12.50 ms` 烧光额度后整组冻结 `87.50 ms`，详见 [SYS-11](./11-cgroups-v2-psi.md)），整机 `40%` 均值下必然爆出长尾超时。

### 3.2 三级调度域（`SMT → MC → NUMA`）选核亲和与空闲偷取权衡

百核服务器不采用单一全局队列，一是为了规避全局自旋锁的 MESI 总线嗅探风暴（见 [SYS-01](./01-cpu-cache-hw.md)），二是为了保住缓存热度——在 `Node0` `CPU0` 上跑热 `32 MiB` L3 的线程若被盲目丢到跨插槽 `Node1` 的 `CPU32`，不仅三级缓存全失配，访问旧节点内存的延迟也从本地 **`80 ns`** 涨至远端 **`140 ns`**（见 [SYS-06](./06-numa-pcie-iommu.md)）。为此 Linux 按拓扑构建三级**调度域（Scheduling Domains）** [[14]](https://docs.kernel.org/scheduler/sched-domains.html)：

- **`SMT` 域（超线程层）**：同物理核逻辑兄弟，共享流水线与 L1/L2，迁移低于 `1 μs`，但同跑满载会拉低单核 IPC，有空闲物理核时优先避让。
- **`MC` 域（共享 LLC 层）**：共享同一块 **`32 MiB` L3** 的 `CPU0`、`CPU2` 等物理核组，保持本地 `80 ns` 访存，是**唤醒选核与空闲偷取的首选区间**。
- **`NUMA` 域（跨插槽层）**：如 `Node0` 跨向 `Node1` `CPU32`，承受 L3 失配与 `140 ns` 远端访存，仅在严重失衡（`imbalance_pct` 越界）时触发跨节点拉取 [[14]](https://docs.kernel.org/scheduler/sched-domains.html)。

![优先在共享 L3 域内选核偷取，跨 NUMA 迁移访存涨至 140 ns](assets/02-process-scheduler/fig-07.svg)

如图 07 所示，跨核均衡走两条协同路径：**阶段 1（唤醒快速通道）**在 `唤醒核 CPU0` 触发 `try_to_wake_up` 时，由 `select_idle_sibling` 优先在共享 L3 域挑空闲的 `同域核 CPU2` 入队，命中 `80 ns` 本地访存；**阶段 2（空闲偷取与周期兜底）**在 `CPU2` 即将切入 `idle` 前触发 `newidle` 偷取，避开下核不足 **`0.5 ms`**（`sched_migration_cost_ns = 500000`）的热缓存任务拉取积压工作，而全节点过载时才由 `远端核 CPU32` 周期性跨 NUMA 兜底拉取。

## 第 4 章 · 内核抢占模式（`PREEMPT_DYNAMIC`）与不可中断 D 状态排障

节点 `vmstat r` 仅 `1`–`2`、单核利用率不足 `30%` 且无 `D` 态或实时线程时，业务仍偶发 `30`–`80 ms` 调度等待尖刺（Runqueue Latency Spike）——根因往往是同核另一进程深陷内核态执行不可抢占的长耗时系统调用。

### 4.1 内核态抢占模型演进与 `runqlat` / `perf sched` 尖刺追踪

Linux 在中断或系统调用返回用户态前夕无条件检查 `TIF_NEED_RESCHED`（用户态抢占）；但当某线程正在**内核态**执行重型调用（如 `munmap()` 释放数十 GiB 内存扫描百万页表项、大目录清理 dentry）时能否中途让核，取决于内核抢占模式 [[15]](https://lwn.net/Articles/831676/) [[16]](https://lwn.net/Articles/990289/)：

- **`preempt=none`（无内核态抢占）**：身处内核态除主动睡眠外绝不让核，单条漏让位的长路径即可制造几十毫秒同核调度黑洞。
- **`preempt=voluntary`（自愿抢占，云镜像常用默认）**：在内核长循环埋设上千处 **`cond_resched()`** 检查点主动让位，将多数不可抢占窗口压至数毫秒内。
- **`preempt=full`（完全内核抢占）**：只要未处于 `preempt_disable()`、自旋锁或硬/软中断临界区（`preempt_count == 0`），硬中断返回内核态即原地抢占切换！Linux `5.12+` 开启 `CONFIG_PREEMPT_DYNAMIC=y` 后，可通过启动参数或 debugfs 利用 Static Calls 零损耗热切三种模式（Linux `6.12` 还正式并入了 `PREEMPT_RT` 与 `PREEMPT_LAZY`）[[15]](https://lwn.net/Articles/831676/) [[16]](https://lwn.net/Articles/990289/)。

![开启内核全抢占后，40 ms 页表回收不再堵死同核 RPC 线程](assets/02-process-scheduler/fig-08.svg)

对照图 08 时间轴（`0` 至 `45` ms，刻度 `0, 5, 10, 20, 30, 40, 45` ms）：`t=0` 时批处理线程陷入内核态 `munmap` 耗时 **`40 ms`**；**`t=2 ms`** 时网卡唤醒同核 **RPC 线程**（仅需执行 **`1 ms`**）。在 **`preempt=none`** 下，RPC 线程在 `rq` **干等 `38 ms`** 到 `40`–`41` ms 才跑完；切为 **`preempt=full`** 后，内核在 **`2.2` ms** 挂起回收线程，RPC 在 **`2.2`–`3.2` ms** 抢占跑完 `1 ms` 立即响应，回收线程随后在 `3.2`–`41` ms 扫完剩余页表。线上可用三组命令秒级捕获此类毛刺 [[17]](https://docs.kernel.org/scheduler/sched-stats.html) [[18]](https://www.brendangregg.com/perf.html)：

```bash
$ cat /sys/kernel/debug/sched/preempt
none (voluntary) full

# /proc/<pid>/schedstat 三列：[1] 上核运行(ns) [2] rq 排队等待(ns) [3] 切换次数
$ cat /proc/24810/schedstat
849201450000 19482010000 9984095

$ perf sched record -- sleep 3 && perf sched latency --sort max | head -n 6
  Task                  |   Runtime ms  | Switches | Avg delay ms | Maximum delay ms | Maximum delay start     |
  rpc-worker:24810      |     42.180 ms |      812 |     0.145 ms |        38.412 ms | 184920.114028 s         |
```

### 4.2 不可中断 `D` 状态排障闭环：`/proc/<pid>/stack`、锁连坐与 `hung_task_panic` 陷阱

面对 `b > 0`、`D` 态刷屏，**严禁刷 `kill -9` 或盲目重启 `containerd` / `kubelet`**（重启只会把管控进程一并卡进同一把内核锁或挂载点）。应直接读取内核 `kallsyms` 导出的 `/proc/<pid>/task/<tid>/stack` 无损取证 [[19]](https://docs.kernel.org/admin-guide/sysrq.html)：

```bash
$ ps -eo state,pid,tid,ppid,etime,wchan:32,comm | awk 'NR==1 || $1 ~ /^D/'
S     PID     TID    PPID     ELAPSED WCHAN                            COMMAND
D   31042   31088       1       04:12 folio_wait_bit_common            python3
D   34901   34901       1       03:55 rwsem_down_read_slowpath         node_exporter

$ cat /proc/31042/task/31088/stack
[<0>] folio_wait_bit_common+0x12c/0x340
[<0>] filemap_fault+0x398/0x8f0
[<0>] handle_mm_fault+0xd8/0x280

$ cat /proc/34901/task/34901/stack
[<0>] rwsem_down_read_slowpath+0x284/0x4d0
[<0>] access_remote_vm+0x5c/0x360
[<0>] proc_pid_cmdline_read+0x148/0x2e0
```

上述双栈揭示了凶险的 **`D` 态锁连坐** [[22]](https://lwn.net/Articles/787629/)：源头线程 `31088` 读 `mmap` 映射的故障 NFS/慢盘文件缺页持 `mmap_lock` 卡入 `D` 态，同进程另一线程排队请求 `mmap_lock` 写锁；由于内核 `rw_semaphore` 有写者排队时阻塞后续读者，`node_exporter` 或 `ps aux` 读 `/proc/31042/cmdline`（调 `access_remote_vm` 拿读锁）当场连坐变 `D`！若 SSH 已失联，通过带外串口执行 **`echo w > /proc/sysrq-trigger`** 即可把所有阻塞栈打印至 `dmesg` [[19]](https://docs.kernel.org/admin-guide/sysrq.html)。

同时必须严管 `khungtaskd` 参数 [[20]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)：`kernel.hung_task_timeout_secs`（默认 `120` 秒）在任务连续 `120 s` 零切换时打印栈告警；而 **`kernel.hung_task_panic`** 在挂载共享存储或运行有状态数据库的节点上**必须锁定为 `0`**（若误设为 `1`，一次 `130 s` 存储抖动就会引爆全集群同时 Panic 重启！）。

## 第 5 章 · 经典反模式与三起公开生产故障复盘

线上高频踩坑的四条反模式包括：① 不看 `vmstat r/b` 把 `D` 态阻塞当成算力不足盲目升配 CPU；② 私设 `SCHED_FIFO` 且写入 `sched_rt_runtime_us = -1` 拔掉防饿死保险丝；③ 乱用 `taskset` 把多线程绑死少数核心制造 `> 85%` 局部排队；④ 在 Linux `6.6+` 照搬旧版几十毫秒大时间片调优脚本。下面复盘三起真实公开事故。

### 5.1 故障一：Linux 多核负载均衡四处缺陷导致核心空置逾 `10 s`（EuroSys 2016 *Wasted Cores*）

**现象与根因**：Lozi 等人在 `64` 核（`8` NUMA 节点 × `8` 核）服务器上实测发现，大量 `R` 态线程挤在少数核排队时，其余物理核却连续 **`13.8 s`** 处于 `100% Idle`，导致内核编译变慢 `23%` [[21]](https://dl.acm.org/doi/10.1145/2901318.2901326)。作者定位出 CFS 调度域中潜伏多年的 4 个主线 Bug：① **Group Imbalance**（亲和性受限导致单核堆积被组均值掩盖，远端节点放弃拉取）；② **Scheduling Group Construction**（两跳非对称 NUMA 建组错位致半边节点不可达）；③ **Overload-on-Wakeup**（`Node0` 满载而 `Node1` 全空时，唤醒仍固守 `Node0` 排队）；④ **Missing Scheduling Domains**（CPU 热插拔后漏建跨 NUMA 调度域）。**启示**：总体 CPU 不高而延迟攀升时，必须用 `mpstat -P ALL 1 3` 逐核核查是否存在单核 `100%` 与空闲核并存的偏斜。

### 5.2 故障二：远端 NFS 闪断引发 `mmap_lock` 采集连坐，Load 破 `300` 触发 `hung_task_panic` 雪崩

**现象与根因**：某推理集群数十台 `64` 核节点 `hard` 挂载共享 NFS 词典目录，交换机割接致 NFS 闪断 `150 s`。各节点 CPU 跌至 `3%`–`5%`、Load 冲破 `300+`，未访问 NFS 的 `node_exporter`、`ps` 与 SSH 相继卡死，第 `125 s` 数十台宿主机集体 Kernel Panic 重启 [[19]](https://docs.kernel.org/admin-guide/sysrq.html) [[20]](https://docs.kernel.org/admin-guide/sysctl/kernel.html) [[22]](https://lwn.net/Articles/787629/)。根因是词典线程 `mmap` 缺页持 `mmap_lock` 卡入 `D` 态且同进程存在写锁排队，`node_exporter` 每 `15 s` 扫 `/proc/[0-9]*/cmdline` 拿读锁被连坐拖入 `D` 态；宿主机又误沿用 `kernel.hung_task_panic = 1`，满 `120 s` 即炸机。**防线**：通用与混部节点铁律设 `hung_task_panic = 0`；监控探针禁用高频扫 `cmdline`/`smaps`；只读词典改为启动拉取本地 NVMe。

### 5.3 故障三：网关开启 `SCHED_FIFO` 且设 `sched_rt_runtime_us=-1`，死循环 `10 s` 冻死整机管控

**现象与根因**：某流媒体转发容器为压低抖动 [[23]](https://blog.cloudflare.com/the-story-of-one-latency-spike/)，在启动脚本写入 `sched_rt_runtime_us = -1` 并用 `chrt -f 80` 将 `16` 个工作线程设为 `SCHED_FIFO`（宿主机共 `16` vCPU）。遭遇畸形包触发纯用户态重试死循环后，`16` 个无时间片的实时线程焊死全部核心，普通优先级的 `sshd`、`kubelet` 与 `ksoftirqd/N` 连 `1 μs` 都抢不到，`10 s` 内失联被标 `NotReady` [[6]](https://docs.kernel.org/scheduler/sched-rt-group.html)。**防线**：严守 `sched_rt_runtime_us = 950000`（预留 `5%` 救生带宽）；容器默认剥夺 `CAP_SYS_NICE`；专用实时节点必须用 `cpuset` 预留 `CPU 0-1` 为 Housekeeping 管控核。

## 第 6 章 · Runbook：CPU 调度延迟、Load 飙高与 D/Z 进程排障清单

当收到节点 `Load Average` 飙高、CPU 软中断/上下文切换异常或业务 RPC 尾延迟跳刺告警时，切忌上来就重启服务或盲目扩容。严格遵循下图**四路分流决策树**（以 **`5 s`** 差值采样为基准，先由 `vmstat r/b` 区分 `D` 态阻塞与 `R` 态排队，再按单核偏斜、内核抢占延迟与 `Z` 态僵尸逐支收敛）执行 12 项核查：

![Load 飙高与尾延迟跳刺按四路分流，直达内核栈与绑核根因](assets/02-process-scheduler/fig-09.svg)

- [ ] **1. 用 `vmstat` 在 5 秒内定性拆解 Load 飙高根源（`R` 态 vs `D` 态）**：执行 `vmstat 1 5` 观察首行之后的实时采样列。**判据**：若 `b`（Blocked）列持续 **`> 0`**（甚至破百）且 `us + sy` 极低（如 `5%` 而 Load `200+`），100% 属于不可中断 `D` 态存储/锁阻塞，直接跳至第 8–10 步；若 `r`（Runnable）列持续大于物理逻辑核数且 `us + sy` 逼近 `100%`，属于真实 CPU 算力饱和，进入第 2 步及 `perf top` 火焰图分析。
- [ ] **2. 核查多核 CPU 偏斜与单核 `85%` 排队拐点**：执行 `mpstat -P ALL 1 3` 检查每颗逻辑核的 `%usr`、`%sys`、`%soft` 与 `%idle`。**判据**：即使整机均值仅 `40%`，只要存在任意单核瞬时繁忙度（`100% - %idle`）持续 **`> 85%`**（此时 `50 μs` 任务平均排队已达 `283.3 μs`），立即结合 `/proc/interrupts` 排查网卡队列硬中断绑核集中或业务单线程瓶颈。
- [ ] **3. 审计容器 cgroups CPU 配额节流（Throttling）叠加排队**：对运行在容器内的慢服务，间隔 `5 s` 读取两次 `/sys/fs/cgroup/<pod-slice>/cpu.stat`（cgroups v1 读 `cpu.stat`）。**判据**：计算增量比值 `Δnr_throttled / Δnr_periods`；若节流率 **`> 5%`** 或 `throttled_usec` 快速增长，说明多线程瞬间烧穿 `cpu.max` 周期配额被内核强制冻结（详见 [SYS-11](./11-cgroups-v2-psi.md)），需调大 CPU Limit 或收敛容器活跃工作线程数。
- [ ] **4. 量化业务线程 Runqueue 等待延迟（`schedstat` / `runqlat`）**：间隔 `5 s` 采集 `/proc/<pid>/task/*/schedstat` 第 2 列（排队等待 `ns`）与第 1 列（上核运行 `ns`）差值，或运行 eBPF 工具 `runqlat -m -p <pid> 1 5`。**判据**：在线延迟敏感服务的排队等待与运行时间之比应 `< 0.2`，且 `runqlat` **P99 必须 `≤ 5 ms`**；若 `r` 队列不高但 `runqlat` P99 **`> 5 ms`**，立即进入第 5–6 步排查抢占毛刺。
- [ ] **5. 抓取内核态长耗时不可抢占霸核元凶与抢占模式校验**：执行 `cat /sys/kernel/debug/sched/preempt` 确认当前内核抢占等级，并在毛刺窗口运行 `perf sched record -- sleep 3 && perf sched latency --sort max`。**判据**：若发现 `Maximum delay` 达数十毫秒且前序任务卡在 `munmap`、Slab 回收或 VFS 内核路径，在支持 `PREEMPT_DYNAMIC` 的节点将启动参数由 `preempt=none` 调整为 **`voluntary`**（通用混部）或 **`full`**（极低延迟网关）。
- [ ] **6. 核查 Linux `6.6+` EEVDF 基准时间片（或旧版 CFS 调度粒度）**：在 Linux `6.6+` 执行 `cat /sys/kernel/debug/sched/base_slice_ns`（旧内核执行 `sysctl kernel.sched_min_granularity_ns kernel.sched_wakeup_granularity_ns`）。**判据**：保持主线默认基准切片（单核基准 `0.70`–`0.75 ms`，多核对数放缩后数毫秒级），清除任何遗留脚本私自写入的数十毫秒超大时间片配置。
- [ ] **7. 审计 `SCHED_FIFO` / `SCHED_RR` 实时进程与 `950000 μs` 救生护栏**：执行 `ps -eo pid,tid,cls,rtprio,psr,pcpu,comm | grep -E 'FF|RR'` 盘点所有实时线程，并核对 `sysctl kernel.sched_rt_period_us kernel.sched_rt_runtime_us`。**判据**：通用服务器强制要求 `sched_rt_runtime_us == 950000`（配对 `1000000 μs` 周期，严禁设为 `-1`）；业务容器禁止授予 `CAP_SYS_NICE`，合法实时线程必须用 `cpuset` 隔离并留出至少 `2` 颗 Housekeeping 核给 `sshd` 与 `kubelet`。
- [ ] **8. 检查进程 CPU 亲和性掩码与跨核迁移风暴**：对疑似受限进程执行 `taskset -pc <pid>` 与 `perf stat -e context-switches,cpu-migrations -p <pid> -- sleep 5`。**判据**：排查误将高并发进程绑死在少数核心的配置；若每秒 `cpu-migrations` 异常飙高（单进程 **`> 1000` 次/s**）且伴随跨 NUMA 远端访存惩罚（`140 ns` vs 本地 `80 ns`），按 NUMA 节点粒度（共享 LLC 组）设置 `cpuset` 软边界而非绑死单核。
- [ ] **9. 清点不可中断 `D` 状态线程并严守禁杀纪律**：执行 `ps -eo state,pid,tid,ppid,etime,wchan:32,comm | awk 'NR==1 || $1 ~ /^D/'` 按阻塞时长排序找出**最早进入 `D` 态的源头线程**。**判据**：现场严禁对 `D` 态进程刷 `kill -9` 或盲目重启 `containerd`/`kubelet`，防止触发全局锁连坐扩大故障面。
- [ ] **10. 读取 `/proc/<pid>/stack` 内核栈精准定界存储 I/O 或锁连坐**：对源头 `D` 态线程执行 `cat /proc/<pid>/task/<tid>/stack`（整机 SSH 失响应时通过带外串口执行 `echo w > /proc/sysrq-trigger`）。**判据**：栈顶含 `blk_mq` / `nvme` / `io_schedule` 转存储块层排查坏盘或云盘 IOPS 限流（见 [SYS-04](./04-vfs-block-nvme.md)）；含 `nfs_wait` / `ceph` 查远端网络存储连通性；含 `rwsem_down_read_slowpath` + `access_remote_vm` 立即停掉高频扫 `/proc/<pid>/cmdline` 或 `smaps` 的采集脚本。
- [ ] **11. 校验 `khungtaskd` 告警记录与 `hung_task_panic=0` 防雪崩开关**：执行 `sysctl kernel.hung_task_timeout_secs kernel.hung_task_panic` 与 `dmesg -T | grep -iE 'blocked for more than|rt throttling'`。**判据**：`hung_task_timeout_secs` 保持 `120` 秒用于暴露慢卡死栈，凡挂载共享网络存储或承载有状态服务的节点，**强制确保 `kernel.hung_task_panic = 0`**（严禁设为 `1`）。
- [ ] **12. 排查 `Z`（Zombie）僵尸进程堆积与全局 `pid_max` 水位**：执行 `ps -eo state,ppid,pid,comm | awk '$1 ~ /^Z/'` 统计总数并对比 `sysctl kernel.pid_max`（建议 64 位生产主机设为 `4194304`）。**判据**：单机僵尸数 **`> 100`** 或全机总任务数超过 `pid_max` 的 `50%` 时，按输出中的 **`PPID`**（而非僵尸自身 PID）定位漏调 `wait4()` 的失职父进程；先尝试 `kill -SIGCHLD <ppid>` 触发收割，无效则滚动重启该父进程由 `PID 1` 接管清理。

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：线程跨核迁移引发 L1/L2/L3 Cache 冷失配、SMT 超线程共享流水线端口竞争及深 C-State 唤醒延迟的硬件微架构成因。
- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：顺着 `/proc/<pid>/stack` 里的 `io_schedule` 与 `folio_wait_bit_common` 往下追，拆解脏页同步回写墙与块层标签耗尽如何制造大面积 `D` 态进程。
- 📎 [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：当吞吐跌底但进程全在 `S` 态（不计入 Load）时，如何用 eBPF `offcputime`、Futex 锁追踪与 RCU 宽限期剖析抓出锁争用瓶颈。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：多插槽 NUMA 节点本地 `80 ns` 与跨跳 `140 ns` 访存延迟实测、`numa_balancing` 自动迁页开销与网卡中断拓扑对齐。
- 📎 [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：为什么容器里直接用业务进程或 Shell 脚本充当 `PID 1` 会导致海量 `Z` 态孤儿僵尸无人收割，以及 `tini` / `--init` 的标准解法。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：宿主 CPU 充裕时容器为何因 `cpu.max` 周期配额被频繁节流（`nr_throttled`），以及如何用 Linux PSI（Pressure Stall Information）替代传统 Load Average 精准度量 CPU/Memory/IO 真实停顿比。
- 📎 [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：M/M/1 排队延迟、利特尔法则并发度与 CFS 配额节流窗口的完整公式推导及 `tools/arith.py` 用法汇总。

## 参考文献

[1] Linux Kernel Organization. CPU Scheduler Documentation (Documentation/scheduler/index.rst) (2024) [https://docs.kernel.org/scheduler/index.html](https://docs.kernel.org/scheduler/index.html)

[2] Matthew Wilcox. TASK_KILLABLE: New Process State in Linux 2.6.25 (LWN.net, 2008) [https://lwn.net/Articles/288056/](https://lwn.net/Articles/288056/)

[3] Brendan Gregg. Linux Load Averages: Solving the Mystery (2017) [https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)

[4] Ingo Molnar & Linux Kernel Organization. CFS Scheduler Design (Documentation/scheduler/sched-design-CFS.rst) (2024) [https://docs.kernel.org/scheduler/sched-design-CFS.html](https://docs.kernel.org/scheduler/sched-design-CFS.html)

[5] Luca Abeni, Juri Lelli & Dario Faggioli. Deadline Task Scheduling (SCHED_DEADLINE) (2024) [https://docs.kernel.org/scheduler/sched-deadline.html](https://docs.kernel.org/scheduler/sched-deadline.html)

[6] Paul Menage & Peter Zijlstra. Real-Time Group Scheduling (sched_rt_period_us and sched_rt_runtime_us) (2024) [https://docs.kernel.org/scheduler/sched-rt-group.html](https://docs.kernel.org/scheduler/sched-rt-group.html)

[7] Ingo Molnar. CFS Nice Levels and Multiplicative Weight Design (Documentation/scheduler/sched-nice-design.rst) (2024) [https://docs.kernel.org/scheduler/sched-nice-design.html](https://docs.kernel.org/scheduler/sched-nice-design.html)

[8] Jonathan Corbet. Per-Entity Load Tracking (PELT in Linux 3.8) (LWN.net, 2013) [https://lwn.net/Articles/531853/](https://lwn.net/Articles/531853/)

[9] Yuyang Du & Linux Kernel Organization. Per-Entity Load Tracking (PELT) Mathematical Decay Model (2024) [https://docs.kernel.org/scheduler/sched-pelt.html](https://docs.kernel.org/scheduler/sched-pelt.html)

[10] Jonathan Corbet. An EEVDF CPU Scheduler for Linux (LWN.net, 2023) [https://lwn.net/Articles/925371/](https://lwn.net/Articles/925371/)

[11] Jonathan Corbet. Completing the EEVDF Scheduler (Linux 6.6–6.10 Slice and Latency Control) (LWN.net, 2024) [https://lwn.net/Articles/969062/](https://lwn.net/Articles/969062/)

[12] Ion Stoica & Hussein Abdel-Wahab. Earliest Eligible Virtual Deadline First: A Flexible and Accurate Mechanism for Proportional Share Resource Allocation. Old Dominion University Technical Report TR-95-22 (1995) [https://dl.acm.org/doi/10.5555/898758](https://dl.acm.org/doi/10.5555/898758)

[13] Peter Zijlstra & Linux Kernel Organization. EEVDF Scheduler Documentation (Documentation/scheduler/sched-eevdf.rst) (2024) [https://docs.kernel.org/scheduler/sched-eevdf.html](https://docs.kernel.org/scheduler/sched-eevdf.html)

[14] Nick Piggin & Linux Kernel Organization. Scheduler Domains and Topology Hierarchy (Documentation/scheduler/sched-domains.rst) (2024) [https://docs.kernel.org/scheduler/sched-domains.html](https://docs.kernel.org/scheduler/sched-domains.html)

[15] Jonathan Corbet. Dynamic Kernel Preemption (PREEMPT_DYNAMIC with Static Calls) (LWN.net, 2020) [https://lwn.net/Articles/831676/](https://lwn.net/Articles/831676/)

[16] Jonathan Corbet. Realtime Linux Is Officially Part of the Kernel (PREEMPT_RT and PREEMPT_LAZY in Linux 6.12) (LWN.net, 2024) [https://lwn.net/Articles/990289/](https://lwn.net/Articles/990289/)

[17] Rick Lindsley & Linux Kernel Organization. Linux Scheduler Statistics (/proc/schedstat and /proc/pid/schedstat) (2024) [https://docs.kernel.org/scheduler/sched-stats.html](https://docs.kernel.org/scheduler/sched-stats.html)

[18] Brendan Gregg. Linux perf Examples and Scheduler Latency Profiling (2020) [https://www.brendangregg.com/perf.html](https://www.brendangregg.com/perf.html)

[19] Linux Kernel Organization. Linux Magic System Request Key Hacks (/proc/sysrq-trigger) (2024) [https://docs.kernel.org/admin-guide/sysrq.html](https://docs.kernel.org/admin-guide/sysrq.html)

[20] Linux Kernel Organization. Documentation for /proc/sys/kernel/ (hung_task_timeout_secs, hung_task_panic, pid_max) (2024) [https://docs.kernel.org/admin-guide/sysctl/kernel.html](https://docs.kernel.org/admin-guide/sysctl/kernel.html)

[21] Jean-Pierre Lozi, Baptiste Lepers, Justin Funston, Fabien Gaud, Vivien Quéma & Alexandra Fedorova. The Linux Scheduler: a Decade of Wasted Cores. Proceedings of the 11th European Conference on Computer Systems (EuroSys '16) (2016) [https://dl.acm.org/doi/10.1145/2901318.2901326](https://dl.acm.org/doi/10.1145/2901318.2901326)

[22] Jonathan Corbet. Maple Trees and the Contended mmap_sem / mmap_lock Problem (LWN.net, 2019) [https://lwn.net/Articles/787629/](https://lwn.net/Articles/787629/)

[23] Marek Majkowski. The Story of One Latency Spike (Kernel Scheduling and Cache Stall) (Cloudflare Blog, 2016) [https://blog.cloudflare.com/the-story-of-one-latency-spike/](https://blog.cloudflare.com/the-story-of-one-latency-spike/)

---

上一篇：[SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md) · [目录](./README.md) · 下一篇：[SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)
