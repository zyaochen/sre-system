# SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI

> Namespace 只决定容器「能看见谁」，cgroups v2 才决定容器「能用掉多少物理时间片、物理页与磁盘带宽」。脱离统一层级树与内核调度切片视角，就无法解释均值 CPU 仅 `15%` 的 `2` 核容器为何被强制挂起 `87.50 ms`、cgroups v1 的 `blkio` 限流为何管不住缓冲写、已退出容器残留的 `50,000+` 个僵尸 `mem_cgroup` 为何拖垮 `kswapd`，以及 PSI 如何提前数十秒阻止节点活锁。
> 本篇从内核源码与精确算例出发，剖析 cgroups v1 缺陷、CFS 节流模型、Memory 四道水线、`io.cost` 脏页回压与 PSI/`oomd` 防护机制。公开数据核对于 2026 年 12 月。

## 核心结论

- **cgroups v1 的根本缺陷在于 `12+` 棵控制器树彼此割裂，导致 Page Cache 缓冲写刷盘丢失源容器身份**。v1 允许同一进程分挂在不同树的 `cpu`、`memory` 与 `blkio` 目录 [[2]](https://docs.kernel.org/admin-guide/cgroup-v1/cgroups.html)；缓冲 `write()` 标脏内存页后即返回，提交 BIO 的后台刷盘线程归属根组，令 `blkio` 限流对缓冲写失效（仅能有效管制同步读与 `O_DIRECT` 等直接下发 I/O）[[4]](https://lwn.net/Articles/648292/)。cgroups v2 凭单一树（`cgroup2fs`）与「非叶子节点不放业务进程」约束，实现 `memory` 与 `io` 协同回压源容器 [[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。K8s 于 `1.25` 将 v2 推入 GA，并在 `2024` 年 `1.31`（`KEP-4569`）将 v1 移入维护模式 [[7]](https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/)。
- **`cpu.max`（`limits.cpu`）管制「单周期多核累计时间」，多线程突发极易在低均值利用率下触发近百毫秒冻结**。`limits.cpu=2`（`100 ms` 周期配额 `200 ms`）容器内，`16` 个线程并发上核仅 `12.50 ms` 即烧光 `200 ms` 配额，随后全组被强制挂起 `87.50 ms` [[8]](https://docs.kernel.org/scheduler/sched-bwc.html)。叠加 Linux `5.4` 前 per-CPU 切片跨周期过期缺陷 [[9]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425)，平均 CPU 低至 `15%`–`30%` 时 P99 仍超过 `90 ms`。在线服务宜靠 `cpu.weight` 保底、启用 `5.14+` `cpu.max.burst` 或取消硬 CPU Limit [[11]](https://home.robusta.dev/blog/stop-using-cpu-limits)。
- **cgroups v2 用 `min/low/high/max` 四道水线替代 v1 单一硬上限，`memory.high` 是防突发 OOM 的减速带**。v2 新增软硬保底 `memory.low` / `memory.min`，并在硬上限 `memory.max` 前设 `memory.high` [[12]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos)。`KEP-2570` 自 `v1.27` 起按 `requests + 0.9×(limits - requests)` 页对齐计算 `memory.high`（早期 `v1.22` Alpha 为 `0.8×limits`）；越过 `high` 的进程在分配返回前被迫同步直接回收降速，为 GC 或外部干预留出窗口。
- **容器退出且 `rmdir` 后，残留 `4 KiB` 页缓存仍钉住内核结构，旧内核可攒出 `50,000+` 个（示意值）Dying `mem_cgroup` 拖垮回收**。被删容器遗留的文件页、`dentry` 或管道页只要 `refcnt > 0`，就会令 `mem_cgroup` 沦为僵尸常驻 [[20]](https://lwn.net/Articles/787614/)，导致 `kswapd` 空扫死链表使 `sys` CPU 越过 `40%`。升级至含 `obj_cgroup` 字节级计费与重归属的 Linux `5.9+`，可消除 Slab 对象钉住旧组的问题，并将生产环境 Slab 内存占用降低最高约 `45%` [[13]](https://github.com/torvalds/linux/commit/eedc4e5a142cc33fbb54f8d72b929a0e123c48c4)。
- **PSI（`some` 与 `full`）直接度量等待资源损失的壁钟时间占比，比 Load、`free` 和 `%util` 早数十秒识破劣化**。Linux `4.20` 合入的 `*.pressure` 每 `2 s` 刷新 `avg10/60/300` [[15]](https://docs.kernel.org/accounting/psi.html)，既支撑透明内存卸载（TMO）节省 `20%`–`32%` 服务器 DRAM [[14]](https://doi.org/10.1145/3503222.3507731)，又驱动 `oomd` / `systemd-oomd` 在整机活锁前精准摘除异常组 [[17]](https://github.com/facebookincubator/oomd)。

本篇从容器资源配额展开四个工程维度。执行与调度侧拆解 `cpu.weight`、CFS 周期切片、多线程节流与 CPU PSI；地址与容量侧剖析 `memory.current` 口径、四道水线及 Dying `mem_cgroup` 生命周期。持久化与吞吐侧打通 `memcg`+`io` 脏页回压与 `blk-iocost` 成本模型；隔离与防护侧给出迁入 v2、规避 CPU Limit 反模式与构建 PSI+`oomd` 防护机制的完整方案。Pod QoS 与驱逐水线见 `SYS-15`，L3 Cache 与内存带宽硬件隔离见 `SYS-16`。

![v1 多树分裂令缓冲写限流失明，v2 单一树打通脏页回压](assets/11-cgroups-v2-psi/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内核接口与数据结构 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · v1 消亡与 v2 统一树 | 为何 v1 的磁盘限流拦不住缓冲写打爆宿主机？ | `css_set`、`cgroup2fs`、`cgroup.subtree_control` | `stat -fc %T /sys/fs/cgroup` |
| 第 2 章 · CPU 节流真相 | 为何容器均值 CPU 仅 `15%`，P99 却每 `100 ms` 跳刺？ | `cfs_bandwidth`、`cpu.max`、`cpu.max.burst` | `cat cpu.stat`（查 `nr_throttled`） |
| 第 3 章 · 内存四道水线与泄漏 | 如何避免容器触顶即被杀？空壳 cgroup 如何吃光 CPU？ | `memory.{min,low,high,max}`、`obj_cgroup` | `cat memory.events`、`/proc/cgroups` |
| 第 4 章 · 块 I/O 协同与 PSI | 如何量化真实的资源饥饿并在死机前优雅止损？ | `bdi_writeback`、`io.cost`、`*.pressure`、`oomd` | `cat /proc/pressure/{cpu,memory,io}` |
| 第 5–6 章 · 故障复盘与 Runbook | 线上突发延迟毛刺、NVMe 拥塞或 OOM 如何十分钟定界？ | 三起典型故障 + 四路决策树 + 12 项核查清单 | `systemd-cgtop` + `*.pressure` |

## 第 1 章 · 为什么 cgroups v1 必须走向消亡：多层级分裂树与脏页归属死局

`2008` 年合入 Linux `2.6.24` 主线的 cgroups v1（最初由 Google 工程师以 Process Containers 之名提交）奠定了容器资源限制的雏形 [[2]](https://docs.kernel.org/admin-guide/cgroup-v1/cgroups.html)。然而在随后八年的大规模生产演进中，内核维护者 Tejun Heo 与各大云厂商发现，v1 追求「最大灵活性」的多树正交架构在内核子系统之间制造了无法弥合的语义断层 [[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[3]](https://lwn.net/Articles/601840/)。

### 1.1 `css_set` 多对多映射：`12+` 独立控制器树为何割裂内核上下文

在 cgroups v1 中，`cpu`、`cpuacct`、`cpuset`、`memory`、`blkio`、`pids`、`freezer`、`net_cls` 等 `12+` 个独立控制器各自挂载为独立的虚拟文件系统树，例如 `/sys/fs/cgroup/cpu/` 与 `/sys/fs/cgroup/memory/` [[2]](https://docs.kernel.org/admin-guide/cgroup-v1/cgroups.html)。从理论上讲，管理员可以把进程 $`P`$ 放进 `cpu` 树的 `/online/web` 组、放进 `memory` 树的 `/batch/etl` 组，同时留在 `blkio` 树的根组 `/`。

为了支撑这种任意正交组合，内核无法让 `task_struct` 直接指向单一的 `struct cgroup` 节点，被迫在 `include/linux/cgroup-defs.h` 中引入了极为繁琐的多对多中间映射层 `struct css_set`：

```c
/* Linux 6.6: include/linux/cgroup-defs.h (关键字段节选) */
struct css_set {
    /* 汇集该任务在全部 12+ 个控制器上的子系统状态指针 */
    struct cgroup_subsys_state *subsys[CGROUP_SUBSYS_COUNT];
    refcount_t refcount;
    struct list_head tasks;        /* 共享完全相同控制器组合的普通线程链表 */
    struct list_head mg_tasks;     /* 正在跨组迁移中的任务链表 */
    struct hlist_node hlist;       /* 全局 css_set 哈希表节点 */
};
```

这套多树设计在工程实践中引发了三重结构性缺陷 [[3]](https://lwn.net/Articles/601840/)：

1. **资源归属上下文分裂**：「一个容器」不存在统一内核边界。内存子系统处理物理页时仅持有 `mem_cgroup` 指针，无法反查该页拥有者在 `blkio` 树或 `cpu` 树里对应哪个节点。
2. **线程级粒度破坏进程契约**：v1 允许把同一多线程进程的不同 TID 拆进不同 cgroup 的 `tasks` 文件。同一 Java 进程的线程共享 `mm_struct` 虚拟地址空间却分属两个 `memory` cgroup，缺页扣减与锁回收退化为随机竞争。
3. **中间节点进程与子组竞争混乱**：v1 允许非叶子节点 `/prod` 直接存放进程，同时在 `/prod/api` 下建子组；父组裸进程与子组之间如何折算权重毫无统一标准。

### 1.2 缓冲写限流失明之谜：Page Cache 脏页刷盘在 v1 中为何丢失源容器身份

多树分裂在生产线上酿成的最典型故障，是 cgroups v1 对文件系统缓冲写（Buffered Write）的磁盘 I/O 限流完全失效 [[4]](https://lwn.net/Articles/648292/)。

回顾 `SYS-04` 存储栈：除数据库显式开启 `O_DIRECT` 外，日志采集、镜像解压与模型转储均走标准缓冲 `write()`。在 v1 节点给日志容器设 `blkio.throttle.write_bps_device = "259:0 52428800"`（限速 `50 MiB/s`，约 `52.4 MB/s`），实际执行路径如下：

1. **用户态写入立即返回**：容器调用 `write()`，VFS 仅在内存分配 `4 KiB` Page Cache 拷贝数据并标 `PG_dirty` 即返回成功，完全不经过块层，`blkio` 连一次请求都看不见。
2. **异步刷盘丢失归属**：脏页达水线后，后台刷盘线程（如 `kworker/u128:2-flush-259:0`）或 `kswapd0` 构造 `struct bio` 提交 NVMe 驱动。`blkio` 检查 `current` 所属组，答案永远是宿主机根组（`/`）。
3. **跨树指针断裂**：即便去查脏页的 `page->mem_cgroup`，v1 中 `memory` 树与 `blkio` 树毫无拓扑映射，`mem_cgroup` 根本找不到对应 `blkcg`。结果 `50 MiB/s` 限流形同虚设，日志容器借根组 `kworker` 跑满 `1.8 GB/s` 带宽卡死同盘数据库。

### 1.3 cgroups v2 统一层级树（Unified Hierarchy）的两条规则与 K8s `1.31` 演进

为拔除上述病根，Tejun Heo 在 `2016` 年 Linux `4.5` 正式推出 cgroups v2（Unified Hierarchy） [[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。宿主机在 `/sys/fs/cgroup` 下仅挂载唯一一棵 `cgroup2fs` 树，并确立两条规则：

第一条规则：非叶子节点禁止存放业务进程（No Internal Process Constraint）。
除根组 `/` 外，任何中间目录只要向 `cgroup.subtree_control` 写入 `+cpu +memory +io` 向下启用控制器，就不能向自身的 `cgroup.procs` 塞入进程（强写返回 `-EBUSY`）。业务进程只能驻留在叶子节点，中间目录纯做配额汇聚与切分，消除父组进程与子组抢权重的歧义。Linux `4.14` 引入了 `threaded` 模式，写入 `echo threaded > cgroup.type` 可受控放开进程内线程池 CPU 细分，但仍不能跨组分裂 `memory` 与 `io` 域。

第二条规则：进程粒度绑定与跨控制器协同（Cross-Controller Cooperation）。
默认 `domain` 模式下读写 `cgroup.procs` 原子迁移整进程。由于全机只有唯一一棵树，容器在 `cpu`、`memory`、`io` 中身份完全统一：缓冲 `write()` 弄脏 `struct folio` 时直接绑定该 cgroup；后台 `bdi_writeback` 刷盘时读取脏页归属，组装携带原组 `blkcg` 的 BIO 交由 `io` 控制器限流回压 [[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[4]](https://lwn.net/Articles/648292/)。

![十六年演进终结双轨制，K8s 1.31 起 v1 退入维护模式](assets/11-cgroups-v2-psi/fig-02.svg)

如上图所示，从 `2008` 年 Linux `2.6.24` 合入 v1、`2016` 年 `4.5` 推出 v2、`2018` 年 `4.20` 合入 PSI、`2019` 年 `5.4` 修复 CFS `5 ms` 切片漏扣、`2021` 年 `5.14` 合入 `cpu.max.burst`，行业走完了十六年统一之路。Meta 在其机群上用 cgroup2 做工作负载隔离（fbtax2 项目）[[5]](https://facebookmicrosites.github.io/cgroup2/docs/overview)；RHEL 9、Ubuntu 22.04、Debian 11+ 均已默认纯 v2。Kubernetes 经 `KEP-2254` 在 `1.25` 将 v2 推至 GA [[6]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2254-cgroup-v2)，并于 `2024` 年发布的 Kubernetes `1.31`（`KEP-4569`）正式将 cgroups v1 移入维护模式，Memory QoS 等新能力仅支持 v2 [[7]](https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/)。

在任意生产节点上敲入以下两条命令，即可三秒内验明当前宿主机的 cgroup 代际与已激活的控制器集合：

```bash
# 1. 检查挂载文件系统类型：输出 cgroup2fs 代表纯正 cgroups v2；输出 tmpfs 代表仍是旧版 v1！
$ stat -fc %T /sys/fs/cgroup
cgroup2fs

# 2. 查看根组可用的控制器列表，以及向下一级（如 kubepods.slice）已开启的控制器
$ cat /sys/fs/cgroup/cgroup.controllers
cpuset cpu io memory hugetlb pids rdma misc
$ cat /sys/fs/cgroup/kubepods.slice/cgroup.subtree_control
cpuset cpu io memory hugetlb pids
```

## 第 2 章 · CPU 控制器与 CFS Bandwidth Control 节流（Throttling）真相

线上排障中，CPU 控制面制造的误判远多于内存 OOM：OOM 杀进程至少留下一行内核日志，而 CFS 周期节流（Throttling）则是无声的数十毫秒周期性停顿。进程不退、分钟级平均 CPU 平缓，唯独上游网关 P99 响应时间锯齿般冲上百毫秒 [[11]](https://home.robusta.dev/blog/stop-using-cpu-limits)。

### 2.1 `cpu.weight` 与 `cpu.max`：工作保守型份额分配与硬上限配额的本质分野

cgroups v2 的 `cpu` 控制器暴露两个正交接口，分别映射 Kubernetes 的 `requests.cpu` 与 `limits.cpu`：

1. **`cpu.weight`（范围 `[1, 10000]`，默认 `100`）**：替代 v1 的 `cpu.shares`（默认 `1024`），执行工作保守型（Work-Conserving）比例权重调度。物理核空闲时，`cpu.weight` 仅 `10` 的容器也能跑满全机空闲核；仅当多个 cgroup 争抢同核时，CFS / EEVDF（见 `SYS-02`）才按权重比推进组实体 `vruntime`。
2. **`cpu.max`（格式 `"$MAX $PERIOD"`，默认 `"max 100000"`，单位 `μs`）**：替代 v1 的 `cfs_quota_us/cfs_period_us`，执行非工作保守硬天花板（CFS Bandwidth Control） [[8]](https://docs.kernel.org/scheduler/sched-bwc.html)。声明 `limits.cpu: "2"` 即写入 `200000 100000`：每 `100 ms` 墙钟周期内，组内所有线程在所有核上消耗的 CPU 时间总和不得超过 `200 ms`。一旦提前耗尽，哪怕 `64` 核宿主机其余 `62` 核 `100% idle`，内核也会调用 `throttle_cfs_rq()` 冻结全组运行队列，等待当前 `100 ms` 周期结束。

为避免多核每次时钟滴答争抢全局锁，`kernel/sched/fair.c` 采用「全局配额池 + Per-CPU 本地切片」两级扣减：

```c
/* Linux 6.6: kernel/sched/sched.h — cgroup 全局带宽池 */
struct cfs_bandwidth {
    raw_spinlock_t lock;
    ktime_t period;         /* 补充周期，K8s 默认 100 ms (100,000 us) */
    u64     quota;          /* 每周期配额上限，如 2 核为 200,000 us */
    u64     runtime;        /* 当前周期全局池剩余可分配时间 (ns) */
    u64     burst;          /* Linux 5.14+ 跨周期积攒的最大突发量 (ns) */
    int     nr_periods;     /* 活跃周期总数 */
    int     nr_throttled;   /* 触发整组节流冻结的周期数 */
    u64     throttled_time; /* 累计被冻结时长 (ns) */
    struct hrtimer period_timer; /* 每 100 ms 触发充池的高精度定时器 */
};
```

每颗物理核的 `cfs_rq->runtime_remaining` 耗尽时，持锁向全局池批发一片默认 `5 ms` 的配额（`sched_cfs_bandwidth_slice_us = 5000 μs`）。全局池与本地切片双双归零时，`throttle_cfs_rq()` 将该组从运行队列红黑树摘除，直至 `period_timer` 到期充池才解封唤醒。

### 2.2 精确算例：`limits.cpu=2` 遇上 `16` 线程突发，为何 `12.50 ms` 后被强制挂起 `87.50 ms`？

常见误区是认为 `limits.cpu: "2"` 会把容器限制在 `2` 颗物理核上排队跑。事实截然相反：`cpu.max` 不限制并发上核颗数（那是 `cpuset.cpus` 的职责），它只扣减多核累计时间。

设 `64` 核空闲宿主机上某微服务容器设 `limits.cpu=2`（即 `cpu.max = 200000 100000`，周期 $`P = 100\text{ ms}`$，配额 $`Q = 200\text{ ms}`$，等效 `2.00` 核），内部持有 $`N = 16`$ 个工作线程（四组 `T1–T4`、`T5–T8`、`T9–T12`、`T13–T16`）。当微突发请求在 $`t = 0`$ 唤醒全部 `16` 个线程并行上核时，配额燃烧速率达墙钟的 `16` 倍：

$$T_{\text{burn}} = \min\!\left(P,\ \frac{Q}{N}\right), \qquad T_{\text{stall}} = \max\!\left(0,\ P - T_{\text{burn}}\right)$$

运行配套算术脚本复算：

```bash
$ python3 tools/arith.py cfs 200 100 16
effective 2.00 cores, burn 12.50 ms, throttle stall 87.50 ms
```

四组线程（`T1–T4` 至 `T13–T16`）每 `4` 个线程在 `12.50 ms`（图轴 `12.5` 刻度）内烧掉 `50 ms`，合计烧光 `200 ms`。$`t = 12.50\text{ ms}`$ 起全部 `16` 个线程被原地冻结 `87.50 ms`。$`t = 13\text{ ms}`$ 抵达的请求哪怕只需 `1 ms` 计算，也得硬等至 $`t = 100\text{ ms}`$ 充池，单跳尾延迟直破 `90 ms`。

![16 线程并发仅 12.50 ms 烧光配额，整组被挂起 87.50 ms](assets/11-cgroups-v2-psi/fig-03.svg)

更隐蔽的是监控面板的「低利用率假象」：若突发落在某周期第 `88 ms` 处（前半周期未用配额无法跨周期结转），或每分钟仅 `15%` 周期遇突发，Prometheus 算出的 `1m` 均值不到 `30%`（常低至 `15%`）。然而在微观尺度下，容器反复经历「`12.50 ms` 运行 + `87.50 ms` 停顿」。固定 `cpu.max = 200000 100000`（`2` 核配额），活跃线程数 $`N = 1..32`$ 的停顿演化如下：

| 并发活跃线程数 $`N`$ | 等效核数 | 配额运行窗口 $`T_{\text{burn}}`$ | 强制节流停顿 $`T_{\text{stall}}`$ | 在线 P99 影响 |
|---|---|---|---|---|
| `1` / `2` 线程 | `2.00` 核 | `100.00 ms`（`100` ms） | `0.00 ms`（`0` ms） | 全周期无节流 |
| `4` 线程 | `2.00` 核 | `50.00 ms`（`50` ms） | `50.00 ms`（`50` ms） | 半周期冻结，毛刺 `50 ms+` |
| `8` 线程 | `2.00` 核 | `25.00 ms`（`25` ms） | `75.00 ms`（`75` ms） | 停顿达 `75 ms+` |
| `16` 线程 | `2.00` 核 | `12.50 ms`（`12.5` ms） | `87.50 ms`（`87.5` ms） | P99 超过 `90 ms` |
| `32` 线程 | `2.00` 核 | `6.25 ms` | `93.75 ms` | 略超 `5 ms` 切片即停顿 `93.75 ms` |

![并发线程超配额核数后，单周期节流停顿逼近 93.75 ms](assets/11-cgroups-v2-psi/fig-04.svg)

### 2.3 Linux `5.4` 修复的 `5 ms` 切片过期漏扣 Bug 与 Linux `5.14` `cpu.max.burst` 突发桶

早于 `2019` 年 Linux `5.4` 的部分稳定内核（如合入 `512ac999d275` 后的 `4.14`、`4.19`）存在 Dave Chiluk 修复的调度器缺陷（Commit `de53fd7aedb1`）[[9]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425)。当辅助线程散落在数十颗物理核上短暂运行即睡眠时，每核出队虽会经 `__return_cfs_rq_runtime()` 归还超出 `min_cfs_rq_runtime`（`1 ms`）的余量，但每核仍会保留最多 `1 ms` 本地切片（未出队时则持有当前未用切片）。此前 `512ac999d275` 恢复了 `expire_cfs_rq_runtime()` 按周期过期机制，跨周期边界时各核未用本地切片被统一作废，导致高核数低配额容器远未耗尽名义配额（如均值仅约 `15%`）即掏空全局池并频繁节流。`de53fd7aedb1` 移除了本地切片过期机制以根治该问题。

即便修掉漏洞，传统 `cpu.max` 仍是无记忆模型。`2021` 年 Linux `5.14` 合入 `cpu.max.burst` 令牌桶机制 [[10]](https://lwn.net/Articles/844976/)：允许将空闲周期省下的配额结转存入 `burst` 池。如 `cpu.max = 200000 100000` 配 `cpu.max.burst = 200000`，空闲后首周期可动用 `400 ms` 时间片，`16` 线程运行窗口翻倍至 `25.00 ms`。生产上对延迟敏感型在线服务遵循三条准则：
- **首选：只设 `requests.cpu`（`cpu.weight`），取消 `limits.cpu`（`cpu.max = "max 100000"`）**，闲时无损吃突发、忙时按权重保底 [[11]](https://home.robusta.dev/blog/stop-using-cpu-limits)。
- **次选（强隔离必设 Limit）：收敛 `GOMAXPROCS`/`ActiveProcessorCount` 线程数 + 放宽 Limit 至 `3`–`4` 倍或开 `cpu.max.burst`**（极低延迟场景用 Static CPU Manager 绑核，见 `SYS-14`）。
- **离线批处理：严设 `cpu.max` 或归入 Linux `5.15+` `cpu.idle`（`SCHED_IDLE`）**。

## 第 3 章 · Memory 控制器四道水线与 Dying `mem_cgroup` 僵尸泄漏

CPU 时间片是可立即抢占的无状态资源，物理内存页则是强粘滞的有状态资源：无 Swap 时匿名页一旦分出，除非进程主动释放或被 OOM Killer 处决，否则无法强行剥夺。

### 3.1 `memory.current` 统计边界与四道水线（`min / low / high / max`）协同机制

cgroups v1 将用户态内存与 `kmem` 拆成两套开关，常导致 `dentry`/Socket 逃逸撑爆整机。cgroups v2 将全部可归属物理页统一纳入只读的 `memory.current`，并由 `memory.stat` 拆解细项：
- **`anon`**：堆与匿名映射页，无 Swap 时完全不可回收。
- **`file`**：普通文件 Page Cache（可刷盘丢弃），但注意 `tmpfs` 与 `/dev/shm` 亦计入 `file` 及 `shmem` 子项，无 Swap 时无法落盘回收（与 Kubelet WorkingSet 的差异见 `SYS-15`）。
- **`kernel`（`slab_*`、`kernel_stack`、`pagetables`、`sock`）**：内核栈、PTE 页表（见 `SYS-03`）、VFS 缓存与 Socket 缓冲区默认受控，再无盲区。

针对 v1 撞上 `limit_in_bytes` 即被杀（退出码 `137`）的弊端，Linux `6.6` 等现代内核在 v2 中建立了梯次递进的四道水线（`min / low / high / max`） [[12]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos)：

![memory.high 在硬 OOM 前开辟节流回收缓冲带](assets/11-cgroups-v2-psi/fig-05.svg)

结合 `mm/memcontrol.c` 的 `try_charge_memcg()` 与 `mem_cgroup_handle_over_high()`，四级语义如下：
1. **`memory.min`（硬保护下界）**：水线内页面豁免全局回收，专供核心存储保底热缓存；全机累加不可过高，否则无页可收将触发宿主机 OOM。
2. **`memory.low`（尽力而为软保护）**：存在其他无保护可回收组时跳过本组，防离线任务冲刷在线热缓存；全机濒危时才退让回收。Kubernetes `KEP-2570` 将 `Burstable` Pod/容器的 `requests.memory` 映射至 `memory.low`，`Guaranteed` 映射至 `memory.min`；在 `systemd` 开启 `memory_recursiveprot` 时沿子树递归生效。
3. **`memory.high`（节流回收警戒线）**：突破 `memory.high` 不触发 OOM。内核在分配完成即将返回用户态前执行 `mem_cgroup_handle_over_high()`，罚线程同步回收组内页面并按超限幅度施加休眠减速，把毫秒级 OOM 退出转化为数秒至数十秒的渐进降速，为 Go `GOMEMLIMIT`/JVM GC 或 `oomd` 留出缓冲。`KEP-2570` 早期 `v1.22` Alpha 曾按 `0.8×limits` 设定 `memory.high`，自 `v1.27` 起改为按 `floor[(requests + 0.9×(limits - requests))/pageSize]×pageSize` 计算（默认节流因子 `0.9`）。
4. **`memory.max`（绝对硬上限墙）**：映射 `limits.memory`，越线且多轮紧急直接回收失败即触发 `mem_cgroup_out_of_memory()` 发送 `SIGKILL`（若设 `memory.oom.group=1`，则整组进程原子同杀，防多进程容器半残假活）。

```bash
$ cat /sys/fs/cgroup/kubepods.slice/kubepods-burstable.slice/.../memory.events
low 0
high 14820       # 越过 memory.high 被迫同步回收减速 14,820 次（产生毛刺但未死机）
max 3            # 撞上 memory.max 触发紧急回收 3 次
oom 1            # 进入 OOM 流程 1 次
oom_kill 1       # 实际杀死进程 1 个（oom_group_kill 记录整组清杀次数）
oom_group_kill 0
```

### 3.2 消失的容器与上涨的内核开销：`50,000+` 个 Dying `mem_cgroup` 如何拖垮 `kswapd`

在日均调度数万次构建 Pod 或 `CronJob` 的节点上，常出现隐性退化：`/sys/fs/cgroup` 下仅几十个活跃目录，`/proc/cgroups` 的 `memory` 计数却升至 `50,000+`（示意值；LSFMM 2019 实测单机运行一周约积累 `1,500` 个已删组，每组约 `200 KB` [[20]](https://lwn.net/Articles/787614/)）。此时不可回收内存多占十余 GiB，且 `kswapd0` 将 `sys` CPU 顶过 `40%`（示意），根源正是 Dying `mem_cgroup` 僵尸泄漏：

![残留缓存钉住销毁容器，Linux 5.9 用 obj_cgroup 解除 Slab 钉住](assets/11-cgroups-v2-psi/fig-06.svg)

1. **① 容器退出删组（`0 进程`）**：进程清空后 Kubelet 执行 `rmdir()`，VFS 目录消失，内核标记该组 `css_offline`。
2. **② 残留缓存钉住（`4 KiB`、`refcnt > 0`）**：该容器生前读写共享卷、动态库或管道留下的哪怕一页 `4 KiB` Page Cache 或 `dentry` Slab 只要仍在内存，其指针就钉住旧 `mem_cgroup` 令 `refcnt > 0`。
3. **③ 僵尸组堆积（`50,000+`）**：Linux `5.9` 前每个 `mem_cgroup` 独占整套 NUMA LRU 数组、克隆专属 `kmem_cache` 与 Percpu 槽位（单空壳占 `200`–`500 KiB`），攒满 `50,000+` 个即吞掉 `10`–`20 GiB` 内存。
4. **④ `kswapd` 退化（`40% sys`）**：`shrink_node_memcgs()` 被迫逐一空扫数万条僵尸死链表，Cache Miss 令 `sys` CPU 冲破 `40%`（`40% sys`）。
5. **⑤ Linux `5.9+` Slab 重归属减负（`-35%–45%`）**：`2020` 年 Roman Gushchin 在 Linux `5.9` 引入字节级间接指针 `struct obj_cgroup` 并改用全局共享 `kmem_cache` [[13]](https://github.com/torvalds/linux/commit/eedc4e5a142cc33fbb54f8d72b929a0e123c48c4)。容器 `rmdir` 下线时将 Slab 对应的 `obj_cgroup` 原地重归属（Reparenting）至父组，消除 `dentry`/`inode` 等 Slab 对象钉住旧 `mem_cgroup` 的问题，生产环境 Slab 内存占用最高可降约 `45%`（桌面冷启动 SLUB 测试降 `58%`、SLAB 降 `38%`）。需注意残留 Page Cache 文件页在 `5.9+` 中仍可能引用已删除组，未随 `obj_cgroup` 一并重归属。

## 第 4 章 · I/O 控制器协同回写与 PSI（Pressure Stall Information）停顿度量

单机混部的第三块拼图是存储块层隔离，以及一个核心观测命题：当 CPU、内存、I/O 发生争抢时，如何直接量化业务遭受的壁钟停顿损失？

### 4.1 `io.max`、`io.weight` 与 `blk-iocost` 线性成本模型：终结缓冲写噪声邻居

依托 v2 统一树，内核将脏页节流 `balance_dirty_pages()` 与刷盘引擎 `bdi_writeback` 贯通为 cgroup writeback 协同链路 [[4]](https://lwn.net/Articles/648292/)：

![v2 联动内存与 I/O 控制器，让脏页刷盘精准回压源容器](assets/11-cgroups-v2-psi/fig-07.svg)

同盘混部的在线容器 A（`io.weight = 500`）与狂写日志的容器 B（`io.weight = 50`）并发调用缓冲 `write()` 时，容器 B 弄脏的 `4 KiB` `folio` 会绑定 `memcg B` 并按本组配额独立核算脏页水线。一旦超速，内核在 `write()` 内直接阻塞容器 B，在线容器 A 不受波及；后台 `bdi_writeback` 按组切片组装携带 `blkcg` 的 BIO，由块层按 `500 : 50`（`10:1`）带宽比落盘。

cgroups v2 的 `io` 控制器提供三类限流原语：
- **`io.max`（绝对带宽/IOPS 硬墙）**：如写 `"259:0 wbps=104857600 wiops=5000"` 即可锁死 `100 MiB/s` 与 `5000` IOPS（同步管住 `O_DIRECT` 与缓冲写），但盘闲时无法借用带宽。
- **`io.weight`（比例权重接口，`[1, 10000]`，默认 `100`）**：工作保守，可由 BFQ 或 `blk-iocost` 实现；其中传统 BFQ 调度器锁开销大，难以跑满百万 IOPS 的多队列 NVMe。
- **`io.cost`（`blk-iocost` 线性成本模型）**：Linux `5.4` 合入（Commit `7caa47151ab2`）[[19]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=7caa47151ab2e644dd221f741ec7578d9532c9a3)，通过 `io.cost.model` 为 `4 KiB` 随机读与大块顺序写建立差异化虚拟时间成本。同时由 `io.cost.qos` 监测设备 `rlat`/`wlat` 延迟分位数：延迟健康时拉高 `vrate` 跑满带宽；一旦批处理写推高在线读延迟越线，立即下调 `vrate` 压制低权重组。

### 4.2 PSI（Pressure Stall Information）原理：为什么 Load Average、`free` 与 `%util` 会集体失真

`2018` 年 Linux `4.20` 合入 Johannes Weiner 发明的 PSI 之前 [[16]](https://lwn.net/Articles/759781/)，三大传统指标常令排障误判。`Load Average` 混算运行态与 `D` 态磁盘等待：`64` 核机器因 NFS 卡死 Load 升至 `200` 时 CPU 实则 `99%` 空闲，而容器遭 `cpu.max` 冻结 `87.50 ms` 时 Load 却极低。`free/available` 看不出热页被反复踢出又重读的内存抖动（Thrashing），剩余 `4 GiB` 时吞吐可能已跌八成。`iostat %util` 在 `64` 队列 NVMe 上仅凭单线程串行 `4 KiB` I/O 就显示 `100%`，实际带宽尚不足 `5%`。

PSI 改为直接在调度与回收/块层测量任务因等待资源而损失的壁钟生产力占比 [[15]](https://docs.kernel.org/accounting/psi.html)，在 `/proc/pressure/{cpu,memory,io}` 与 cgroup 级 `*.pressure` 输出：

```bash
$ cat /sys/fs/cgroup/kubepods.slice/.../memory.pressure
some avg10=18.42 avg60=9.15 avg300=3.20 total=48921045
full avg10=6.85  avg60=2.40 avg300=0.55 total=12045890
```

观测窗口 $`T_{\text{win}}`$ 内的严格定义为：

$$\text{some} = \frac{T(\text{至少 1 个任务因等该资源停顿})}{T_{\text{win}}} \times 100\%, \qquad \text{full} = \frac{T(\text{所有非空闲任务同时停顿、有效进展为 0})}{T_{\text{win}}} \times 100\%$$

`some` 反映局部线程受阻引发的尾延迟抬头；`full` 反映全组线程停摆造成的绝对吞吐损失，且 cgroup 级 `cpu.pressure` 的 `full` 能直接捕捉 `cpu.max` 整组冻结。内核每 `2 s` 更新 `avg10/60/300` 指数移动均值，并以 `total` 累加微秒数供监控求导或用户态 `poll()` 亚秒级触发。

### 4.3 用户态主动防护机制：Meta `oomd`、TMO 透明内存卸载与 `systemd-oomd`

内核原生 OOM Killer 仅在物理页完全耗尽的时刻才介入；若机器配有高速 Swap 或大量文件页，泄漏容器会令 `sshd`、`kubelet` 代码页被疯狂置换，陷入长达数分钟的活锁抖动（Livelock）却迟迟不触发 OOM。

![PSI 提前数十秒捕捉停顿，驱动 oomd 在锁死前精准摘除](assets/11-cgroups-v2-psi/fig-08.svg)

Meta `oomd` [[17]](https://github.com/facebookincubator/oomd) 与 `systemd-oomd` [[18]](https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html)（自身以 `MemoryMin=64M` 等配置受 `memory.min` 保护）构建了五步主动防护流程：越过 `memory.high` 同步减速 → 内核累加 `some`/`full` 停顿 → 每 `2 s` 刷新 `avg10/60/300` → 监测到 `full avg10 > 60%` 持续越线（如 `systemd-oomd` 默认持续 `30 s`）→ 提前向异常 cgroup 发 `SIGKILL` 释放内存保住整机。此外，Weiner 等人在 ACM ASPLOS `2022` 提出的 TMO（透明内存卸载） [[14]](https://doi.org/10.1145/3503222.3507731) 以 `PSI_some` 阈值 `0.1%` 为生产负反馈目标，经 `memory.reclaim` 将冷页卸载至 `zswap`/SSD，在不引发明显性能退化的前提下节省了全网 `20%`–`32%` 服务器内存。

## 第 5 章 · 典型故障复盘：节流假象、缓冲写打爆 NVMe 与僵尸 `memcg` 退化

### 5.1 【公开事件·审计报告】案例一：Indeed（`2019`）排查 Linux `4.18+` CFS 配额节流回归，最坏延迟从逾 `2 s` 压至 `30 ms`

- **现场**：Linux `v4.18` 发布后，Indeed 工程团队观察到容器化 Web 服务的尾部响应时间明显升高，但查看容器平均 CPU 使用率却一切正常 [[21]](https://engineering.indeedblog.com/blog/2019/12/unthrottled-fixing-cpu-limits-in-the-cloud/)。进一步对比 `cpu.stat` 发现，高延迟时段与 `nr_throttled / nr_periods`（节流周期占比）激增高度吻合——即使未用满名义 CPU 配额，容器线程依然频繁遭到冻结。
- **根因**：Dave Chiluk 与团队编写最小复现程序并做内核 `git bisect`，定位到此前修复带宽定时器时钟漂移的提交重新暴露了 CFS cgroup 带宽控制中「每 CPU 局部切片在周期边界过期作废」的缺陷，导致多线程容器散落在多核上的剩余配额在跨周期时被提前损耗，波及 Kubernetes、Docker 与 Mesos 等几乎全部启用硬 CPU 限额的编排平台 [[9]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425) [[21]](https://engineering.indeedblog.com/blog/2019/12/unthrottled-fixing-cpu-limits-in-the-cloud/)。
- **根治**：团队向 Linux 主线提交补丁 `de53fd7aedb1`（移除 CPU 局部切片过期逻辑，合入 Linux `5.4+` 并回移至各稳定分支），上线后 Indeed 某生产应用的最坏响应延迟从超过 `2 s` 降至 `30 ms`。生产上还应把 `nr_throttled / nr_periods` 设为一级指标，并为延迟敏感在线服务慎设硬 CPU `limits`。

### 5.2 【示意】案例二：cgroups v1 下设 `blkio` 写上限 `50 MiB/s`，日志容器仍以 `1.8 GB/s` 打满宿主机 NVMe

- **现场**：cgroups v1（`tmpfs`）存储节点同盘混部在线状态库与日志转储 DaemonSet。虽设 `blkio.throttle.write_bps_device` 为 `50 MiB/s`，凌晨归档启动时 NVMe 写吞吐仍冲至 `1.8 GB/s`，拖累状态库 `fdatasync` P99 从 `2 ms` 升至 `240 ms` 触发主从切换。
- **根因**：`bpftrace` 确认日志容器走缓冲 `write()`，以 `1.8 GB/s` 速率刷盘的是根组 `kworker/u128:2-flush-259:0`，v1 分裂树下 `blkio` 完全失明。
- **根治**：节点迁入 cgroups v2（`cgroup2fs`），对日志组设 `io.max` `wbps=52428800`（`50 MiB/s`）及 `10:1` 权重压制（`500` vs `50`），缓冲写脏页在 `balance_dirty_pages()` 即被精准回压在 `50 MiB/s`。

### 5.3 【公开事故】案例三：Shopify KateSQL（`2021`）GKE 节点堆积约 `50,000` 个泄露 `mem_cgroup`，MySQL 启动拖慢至 `10`–`30 min`

- **现场**：`2021` 年 `10` 月，Shopify 工程团队公开了其运行在 GKE 上的 MySQL 数据库平台 KateSQL（管理数百个生产 MySQL 实例）遭遇的异常退化：执行实例替换时，同资源同数据集的 MySQL Pod 创建耗时极不稳定，拉长至 `10`–`30 min` [[22]](https://shopify.engineering/debugging-systems-cloud-mysql-kubernetes-cgroups)。对照实测中，受影响节点上的 `katesql-n4sx0` 的 `mysql-init` 耗 `2120 s`、启动耗 `1104 s`，而健康节点上的 `katesql-jxijq` 仅分别耗 `74 s` 与 `17 s`，且受影响实例使用内存临时表的慢查询也逐步增多。
- **根因**：`strace` 显示 `mysqld` 初始化单线程跑满 `100%` CPU，每次申请约 `128 MB` 块的 `mmap()` 竟耗时约 `100 ms`；On-CPU `perf` 火焰图锁定 `jemalloc` 初始化 InnoDB 缓冲池时将大部分时间花在内核函数 `mem_cgroup_commit_charge` 内。同时 `slabtop` 测得约 `64` 个 Pod 的节点 `dentry` 缓存高达约 `20 GB`，统计系统内存 cgroup 数量更达约 `50,000` 个——大量已退出容器的泄露（Dying）`mem_cgroup` 未被回收，迫使每次页计费与 LRU 锁遍历承受巨大开销 [[20]](https://lwn.net/Articles/787614/) [[22]](https://shopify.engineering/debugging-systems-cloud-mysql-kubernetes-cgroups)。
- **根治**：短期通过 `cordon` 排空并替换运行数月的老旧 GKE 节点止血（期间也验证了清理 `dentry` 缓存可立即缓解）；长期推动升级至合入共享 Slab 与 `obj_cgroup` 重归属的现代内核（Linux `5.9+` / `5.15+` LTS）[[13]](https://github.com/torvalds/linux/commit/eedc4e5a142cc33fbb54f8d72b929a0e123c48c4)，并持续监控 `/proc/cgroups` 中的 `memory` 计数。

## 第 6 章 · Runbook：容器 CPU 节流、Memory QoS 与 PSI 压力排障清单

当线上出现「容器 CPU 均值不高但接口 P99 上涨」、「容器无故退出码 `137`」、「混部磁盘延迟上升」或「宿主机 `kswapd` / `sys` CPU 异常冲高」时，切勿凭经验盲调副本数。请顺着下图所示的四路决策树与 12 项量化核查清单，十分钟内完成定界与止血：

![容器延迟毛刺与异常退出：按四类控制面指标十分钟定界](assets/11-cgroups-v2-psi/fig-09.svg)

- [ ] **1. 验明宿主机 cgroup 代际与控制器委托完整性**：执行 `stat -fc %T /sys/fs/cgroup` 与 `cat /sys/fs/cgroup/kubepods.slice/cgroup.subtree_control`。判定阈值：文件系统类型必须为 `cgroup2fs`（若输出 `tmpfs` 说明仍在跑无法限流缓冲写的旧版 cgroups v1），且 `subtree_control` 必须包含 `cpu io memory pids`。处置动作：存量 v1 节点列入滚动重建计划，在内核启动参数配置 `systemd.unified_cgroup_hierarchy=1` 并切换 Kubelet `cgroupDriver: systemd` 迁入 v2。
- [ ] **2. 用 `systemd-cgtop` 三秒定位实时资源与 I/O 霸主**：在宿主机执行 `systemd-cgtop -d 2 --order=cpu`（或切换 `--order=memory` / `--order=io`）。判定阈值：单个非预期容器在 `2 s` 刷新周期内持续吃满配额核数或产生百 MB/s 级块层读写（v2 下含缓冲写刷盘）。处置动作：锁定异常 Pod 对应的 Slice 路径（如 `kubepods-burstable-pod<uid>.slice`），进入对应 `/sys/fs/cgroup/...` 子目录做下钻取证。
- [ ] **3. 核查容器 CPU 周期节流率（`nr_throttled / nr_periods`）**：对延迟毛刺容器相隔 `10 s` 两次读取 `cat cpu.stat`，计算增量比值 $`\Delta\text{nr\_throttled} / \Delta\text{nr\_periods}`$ 与每秒被冻结时长 $`\Delta\text{throttled\_usec}`$。判定阈值：节流率 `> 5%` 或单秒 `throttled_usec > 50,000 μs`（`50 ms/s`），即可确诊 CFS 带宽节流为 P99 毛刺根因。处置动作：对延迟敏感在线服务移除 `limits.cpu`（`cpu.max` 写 `"max 100000"`，靠 `cpu.weight` 保底），或在多租户场景将 `limits.cpu` 放宽至 `3`–`4` 倍。
- [ ] **4. 校验容器活跃线程数与配额核数是否严重倒挂**：检查容器内进程线程数 `ls /proc/<pid>/task | wc -l` 及环境变量 `GOMAXPROCS` / JVM `ActiveProcessorCount`（对照 `cat cpu.max` 折算核数）。判定阈值：活跃工作线程数超过等效配额核数的 `4` 倍以上（如 `2` 核配额跑 `16`–`64` 线程），且宿主机内核版本低于 Linux `5.4`。处置动作：接入 `uber-go/automaxprocs` 或显式对齐线程池核数；立即将低于 `5.4` 的旧内核升级至 `5.15+` / `6.6` 以消除 `5 ms` 切片过期漏扣漏洞。
- [ ] **5. 评估开启 Linux `5.14+` `cpu.max.burst` 吸收微突发**：在必须保留硬性 `cpu.max` 的 Linux `5.14+` 节点上，检查 `cat cpu.max.burst`。判定阈值：默认值为 `0`（零突发缓冲）且容器流量呈典型脉冲型微突发、`nr_throttled` 集中在尖峰秒。处置动作：按周期配额的 `50%`–`100%` 注入突发桶容量，如 `cpu.max` 为 `200000 100000` 时写入 `echo 100000 > cpu.max.burst`，在不破坏长期均值上限的前提下削平单周期停顿。
- [ ] **6. 区分 `memory.high` 同步回收减速与 `memory.max` 硬 OOM**：读取目标容器 `cat memory.events` 与 `cat memory.current`。判定阈值：若 `oom_kill > 0`（或 `max` 持续增长），说明已撞穿硬上限发生进程处决；若 `oom_kill == 0` 但 `high` 计数每分钟激增数百至数千次，说明容器卡在 `memory.high` 减速带反复做同步直接回收，引发 GC/分配毛刺。处置动作：`high` 频繁触发时检查 Kubelet Memory QoS 节流比例（如 `0.8×limits` 是否距业务常驻水位过近），适度上调 `limits.memory` 留出至少 `25%` 缓冲带；多进程容器建议设 `echo 1 > memory.oom.group` 防半残假活。
- [ ] **7. 拆解 `memory.stat` 揪出不可回收匿名页、`shmem` 与内核泄漏**：执行 `grep -E '^(anon|file|inactive_file|shmem|slab_unreclaimable|sock|pagetables) ' memory.stat`。判定阈值：`anon + shmem + slab_unreclaimable + sock` 之和已超过 `memory.max` 的 `85%`。处置动作：注意 `shmem`（含 `/dev/shm` 与 `emptyDir: Memory`）在无 Swap 节点上计入 `file` 却无法刷盘回收。若 `shmem` 上涨则清理临时内存卷文件；若 `anon` 上涨则抓 Heap Profile（`pprof` / `jmap`）查堆泄漏。
- [ ] **8. 校验 `memory.low` / `memory.min` 软硬保底配置合规性**：巡检节点 `kubepods.slice` 下核心在线容器的 `memory.low` 与 `memory.min`，并校验挂载参数 `mount | grep cgroup2` 是否含 `memory_recursiveprot`。判定阈值：全节点所有容器 `memory.min` 累加和不得超过节点物理内存的 `50%`（否则极易诱发宿主机全局 OOM），且在线核心 Pod 应具备非零 `memory.low` 免受离线刷盘冲刷热缓存。处置动作：启用 Kubelet `MemoryQoS` 按 QoS 自动将 `Guaranteed` 映射至 `memory.min`、`Burstable` 映射至 `memory.low`，并收敛额外滥用的 `memory.min`。
- [ ] **9. 监控宿主机与容器级 PSI 停顿率（`*.pressure`）定界真实瓶颈**：采集 `/proc/pressure/{cpu,memory,io}` 与目标容器目录下的 `{cpu,memory,io}.pressure`。判定阈值：容器 `cpu.pressure` `some avg10 > 20%`（决策树 `PSI CPU > 20%`）代表调度饥饿或严重节流；`memory.pressure` `full avg60 > 10%` 代表陷入严重回收抖动（`> 60%` 则濒临活锁）；`io.pressure` `full avg10 > 10%` 代表存储阻塞卡停全部业务线程。处置动作：以 PSI `full` 替代传统 `%util` / `free` 作为一级告警与混部离线压制触发器，压降离线池配额或触发摘流。
- [ ] **10. 用 `io.cost` 或 `io.max` 隔离同盘噪声容器的缓冲写洪峰**：检查 `cat /sys/fs/cgroup/io.stat` 与问题容器的 `io.max` / `io.weight`。判定阈值：同机离线/日志容器 `wbytes` 持续飙高导致在线存储容器 `io.pressure` `some avg10 > 5%`。处置动作：在 NVMe 设备上启用 `io.cost.qos`（设定在线敏感延迟阈值 `rlat`/`wlat`）并为在线与批处理容器配置 `10:1` 级差权重（如 `500` vs `50`），或直接向噪声容器 `io.max` 写入 `wbps` 硬上限。
- [ ] **11. 巡检 `/proc/cgroups` 与 `cgroup.stat` 拦截 Dying `mem_cgroup` 僵尸泄漏**：在宿主机对比 `awk '$1=="memory"{print $3}' /proc/cgroups` 与 `find /sys/fs/cgroup -type d | wc -l`（在线目录数），或在 cgroups v2 下直查 `/sys/fs/cgroup/cgroup.stat` 中的 `nr_dying_descendants`。判定阈值：差值或 `nr_dying_descendants > 10,000`（如达 `50,000+`）且伴随 `kswapd` `sys` CPU 偏高或 `Slab`/`Percpu` 上涨。处置动作：升级宿主机内核至 Linux `5.9+`（推荐 `5.15` / `6.6` LTS）启用 `obj_cgroup` 消除 Slab 钉住；若因残留页缓存堆积，排空摘流后维护性回收孤儿页缓存。
- [ ] **12. 验证用户态 `systemd-oomd` / `oomd` 保活配置就绪状态**：执行 `oomctl` 或 `systemctl status systemd-oomd`，检查守护进程自身的 cgroup 保护配置。判定阈值：守护进程未运行，或守护进程自身所在的 `system.slice` 未配置 `MemoryMin` 保底而在整机内存风暴中被一并阻塞。处置动作：为 `oomd` / `systemd-oomd` 单独配置至少 `64 MiB`–`128 MiB` 的 `MemoryMin` 硬保底与高 `CPUWeight`，对批处理 Slice 开启基于 `memory.pressure` 的自动择优清理，确保宿主机 `sshd` 与 `kubelet` 持续可用。

## 延伸阅读

- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：深入 CFS `vruntime` 红黑树、Linux `6.6+` EEVDF 延迟请求机制与 `Load Average` 源码计算细节。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：补齐全局 `kswapd` 水线、双 LRU 链表回收动力学与内核原生 OOM 打分算法。
- [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：拆解全局 `dirty_background_ratio`、`blk-mq` 多队列块层与 NVMe 硬件队列深度关系。
- [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：对照本篇配额控制，理解为何未虚拟化的 `/proc/cpuinfo` 会诱发容器开启超额线程自陷 CFS 节流。
- [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：追踪 `kubelet -> containerd -> runc` 如何通过 `systemd` 创建 Slice 并将 OCI Spec 落盘写入 cgroups v2 接口。
- [SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)：当 `cpu.weight` 仍不足以满足微秒级确定性延迟时，使用 Static CPU Manager 与 `cpuset` 完成物理核独占对齐。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：详解 Guaranteed / Burstable / BestEffort 三级 QoS 如何映射 cgroup 路径，以及 Kubelet `WorkingSet` 与内核 `memory.current` 的口径错位。
- [SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md)：在 cgroups v2 软件配额之上，进一步补齐 Intel RDT / AMD QoS 对最后一级缓存（LLC）与内存总线带宽的硬件级隔离。

## 参考文献

[1] Tejun Heo & Linux Kernel Organization. Control Group v2 Documentation (Documentation/admin-guide/cgroup-v2.rst, 2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[2] Paul Menage & Linux Kernel Organization. Control Groups (Documentation/admin-guide/cgroup-v1/cgroups.rst, 2024) [https://docs.kernel.org/admin-guide/cgroup-v1/cgroups.html](https://docs.kernel.org/admin-guide/cgroup-v1/cgroups.html)

[3] Jonathan Corbet. The unified control group hierarchy in 3.16 (LWN.net, 2014) [https://lwn.net/Articles/601840/](https://lwn.net/Articles/601840/)

[4] Jonathan Corbet. Writeback and control groups (LWN.net, 2015) [https://lwn.net/Articles/648292/](https://lwn.net/Articles/648292/)

[5] Meta (Facebook). Maximizing Resource Utilization with cgroup2 (cgroup2 documentation site) [https://facebookmicrosites.github.io/cgroup2/docs/overview](https://facebookmicrosites.github.io/cgroup2/docs/overview)

[6] Kubernetes SIG-Node. KEP-2254: cgroup v2 Support in Kubernetes (GitHub, 2022) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2254-cgroup-v2](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2254-cgroup-v2)

[7] Harshal Patil. Kubernetes 1.31: Moving cgroup v1 Support into Maintenance Mode (Kubernetes Blog, 2024) [https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/](https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/)

[8] Paul Turner, Bharata B. Rao & Nikhil Rao. CFS Bandwidth Control (Documentation/scheduler/sched-bwc.rst, 2024) [https://docs.kernel.org/scheduler/sched-bwc.html](https://docs.kernel.org/scheduler/sched-bwc.html)

[9] Dave Chiluk. sched/fair: Fix low cpu usage with high throttling by removing expiration of cpu-local slices (Linux Kernel Commit de53fd7aedb1, 2019) [https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425)

[10] Jonathan Corbet. The burstable CFS bandwidth controller (LWN.net, 2021) [https://lwn.net/Articles/844976/](https://lwn.net/Articles/844976/)

[11] Natan Yellin & Robusta Engineering. For the Love of God, Stop Using CPU Limits on Kubernetes (2022) [https://home.robusta.dev/blog/stop-using-cpu-limits](https://home.robusta.dev/blog/stop-using-cpu-limits)

[12] Kubernetes SIG-Node. KEP-2570: Support Memory QoS with cgroups v2 (GitHub, 2023) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/2570-memory-qos)

[13] Roman Gushchin. Patch series "The new cgroup slab memory controller", v7 (Linux Kernel Commit eedc4e5a142c, 2020) [https://github.com/torvalds/linux/commit/eedc4e5a142cc33fbb54f8d72b929a0e123c48c4](https://github.com/torvalds/linux/commit/eedc4e5a142cc33fbb54f8d72b929a0e123c48c4)

[14] Johannes Weiner, Niket Agarwal, Dan Schatzberg et al. TMO: Transparent Memory Offloading in Datacenters (ACM ASPLOS, 2022) [https://doi.org/10.1145/3503222.3507731](https://doi.org/10.1145/3503222.3507731)

[15] Johannes Weiner & Linux Kernel Organization. PSI — Pressure Stall Information (Documentation/accounting/psi.rst, 2024) [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

[16] Jonathan Corbet. Tracking pressure-stall information (LWN.net, 2018) [https://lwn.net/Articles/759781/](https://lwn.net/Articles/759781/)

[17] Meta Open Source. oomd — Userspace Out-Of-Memory Killer Powered by cgroup2 and PSI (GitHub, 2024) [https://github.com/facebookincubator/oomd](https://github.com/facebookincubator/oomd)

[18] systemd Project. systemd-oomd.service(8) — A Userspace Out-Of-Memory (OOM) Killer Using PSI (freedesktop.org, 2024) [https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html](https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html)

[19] Tejun Heo. blkcg: implement blk-iocost (Linux Kernel Commit 7caa47151ab2, 2019) [https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=7caa47151ab2e644dd221f741ec7578d9532c9a3](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=7caa47151ab2e644dd221f741ec7578d9532c9a3)

[20] Jonathan Corbet. Cleaning up after dying control groups (LWN.net, LSFMM 2019) [https://lwn.net/Articles/787614/](https://lwn.net/Articles/787614/)

[21] Dave Chiluk (Indeed Engineering). Unthrottled: Fixing CPU Limits in the Cloud (Indeed Engineering Blog, December 5, 2019) [https://engineering.indeedblog.com/blog/2019/12/unthrottled-fixing-cpu-limits-in-the-cloud/](https://engineering.indeedblog.com/blog/2019/12/unthrottled-fixing-cpu-limits-in-the-cloud/)

[22] Rodrigo Saito, Akshay Suryawanshi & Jeremy Cole (Shopify Engineering). Debugging Systems in the Cloud: MySQL, Kubernetes, and Cgroups (Shopify Engineering Blog, October 21, 2021) [https://shopify.engineering/debugging-systems-cloud-mysql-kubernetes-cgroups](https://shopify.engineering/debugging-systems-cloud-mysql-kubernetes-cgroups)

---

上一篇：[SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md) · [目录](./README.md) · 下一篇：[SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)

