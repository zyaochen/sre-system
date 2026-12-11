# SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer

> **一句话**：单机爆出百毫秒尾延迟毛刺，或看似剩余数十 GiB 空闲内存却突然触发 OOM Killer，病根往往藏在虚拟地址落地物理页帧的五道内核关卡——虚拟内存区（VMA）锁争用、四级/五级页表与 `1536` 项 TLB 覆盖缺口、透明大页（THP）缺页期的同步内存规整、Buddy 伙伴系统三水线（`WMARK_HIGH / LOW / MIN`）失守引发的 Direct Reclaim（直接内存回收），以及 `order <= 3` 连续块外碎片与不可回收 Slab 黑洞；脱离页表算术与水线机制盲敲 `drop_caches` 或 `swapoff -a`，只会把局部抖动放大为整机雪崩。
>
> 🎯 **这篇文档解决什么问题**：线上排障最棘手的三类内存症状莫过于：`free -h` 显示 `available` 充裕且 CPU/磁盘负载不高，数据库或 RPC 服务却周期性出现 `50–200 ms` 尾延迟尖刺；Redis 执行 `bgsave` 派生子进程瞬间报 `Cannot allocate memory`，或在写高峰期内存翻倍被强杀；整机用户态进程 `RSS` 总和不到物理内存三分之一，节点却因 `Slab` 膨胀或低阶连续块枯竭触发 `Out of memory`。本篇深入 Linux 6.6 内存管理子系统（`mm/`），逐站拆解地址翻译、大页选型、Buddy/SLUB 分配器、MGLRU 回收水线与 OOM Killer 裁决逻辑。
>
> 使用方式：第 1 章剖析 `mm_struct`、Maple Tree（Linux 6.1+）、四级/五级页表按需调页、`RSS/PSS/USS` 口径与 `vm.overcommit_memory` 契约；第 2 章复算 `4 KiB` 与 `2 MiB` 大页下的页表体积与 TLB 覆盖率，给出 THP `madvise` 生产基线；第 3 章推导 Buddy + SLUB 物理分配、三水线间隔算术、Linux 6.1 多代 LRU（MGLRU）与 `zram` 取舍；第 4 章追踪 `__alloc_pages_slowpath()` 到 `oom_badness()` 的打分算术及碎片/Slab 黑洞；第 5 章复盘三起典型故障。线上定位故障可直接跳至第 6 章执行 12 步排障 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **高并发多线程进程的 `mmap_lock` 读写锁瓶颈，在 Linux 6.1 Maple Tree 与 6.4 Per-VMA Lock 下得到大幅缓解**。旧内核用红黑树（`mm_rb`）索引虚拟内存区（VMA），高频 `mmap`/`madvise` 写锁与多线程缺页、监控读取 `/proc/<pid>/smaps` 的读锁互相阻塞 [[4]](https://lwn.net/Articles/845507/) [[5]](https://lwn.net/Articles/906852/)；采集进程内存指标严禁扫描全量 `smaps`，应统一改读内核态聚合接口 `smaps_rollup` [[21]](https://docs.kernel.org/filesystems/proc.html)。
- **`512 GiB` 工作集用 `4 KiB` 标准页时，仅末级页表就占 `1024.00 MiB`，`1536` 项 TLB 仅覆盖 `6.00 MiB`**。换用 `2 MiB` 大页后，总页数从 `134,217,728` 降至 `262,144`，末级页表压至 `2.00 MiB`（缩小 `512` 倍），TLB 覆盖暴增至 `3072.00 MiB` [[9]](https://docs.kernel.org/admin-guide/mm/hugetlbpage.html)；但全局 `THP=always` 会引发数十到上百毫秒的同步内存规整并在 Linux 5.8 之前的内核上把 `fork()` 写时复制放大 `512` 倍，本文建议 `enabled=madvise` 配合 `defrag=defer+madvise`（Redis 文档对 Redis 的要求是 `enabled=never`）[[7]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/) [[8]](https://docs.kernel.org/admin-guide/mm/transhuge.html)。
- **内存尾延迟尖刺的首要元凶是同步 Direct Reclaim，治本之策是拉宽 `WMARK_LOW` 与 `WMARK_MIN` 间的异步缓冲带**。`256 GiB` 主机在默认 `vm.watermark_scale_factor=10`（`0.1%`）下仅留 `262.14 MiB` 异步缓冲，微突发几十毫秒即可击穿 `WMARK_MIN` 迫使业务线程同步回收、卡顿到毫秒级（示意量级） [[12]](https://docs.kernel.org/admin-guide/sysctl/vm.html)；将其调至 `100–200` 并开启 Linux 6.1+ MGLRU（`enabled=0x0007`；Google 在 ChromeOS / Android 设备上统计 `kswapd` CPU 降 `40%`）可减轻阻塞 [[13]](https://docs.kernel.org/admin-guide/mm/multigen_lru.html) [[15]](https://github.com/torvalds/linux/commit/e1fd09e3d1dd4a1a8b3b33bc1fd647eee9f4e475)。
- **OOM Killer 仅在 `order <= 3`（`<= 32 KiB`）且经 `16` 轮回收规整无果后触发，按物理实占加 `oom_score_adj` 线性打分**。`oom_badness()` 统计 `RSS + Swapents + PageTables` 占比并叠加 `-1000..+1000` 调节分 [[18]](https://lwn.net/Articles/391222/)；业务进程不应设为 `-1000` 免死，否则全局内存枯竭且无进程可杀时会触发 `Kernel panic`。
- **`free -h` 充裕却报 OOM，必查 `/proc/buddyinfo` 低阶外碎片与 `slabtop` 目录项黑洞**。当 `24 GiB` 空闲页全碎在 `order=0..1` 而 `order=2`（`16 KiB` 内核栈）归零，或异常探测生成数亿条负 `dentry` 撑爆 `Slab` 时，必须下沉到伙伴系统阶数与内核对象池排障 [[21]](https://docs.kernel.org/filesystems/proc.html) [[20]](https://bugzilla.redhat.com/show_bug.cgi?id=1779325)。

本文把全书四个核心维度落到单机内存子系统：地址与容量贯穿多级页表翻译、大页 TLB 覆盖率、`overcommit` 边界与 Slab/Buddy 容量核算；执行与调度聚焦 `mmap_lock` 排队、同步 Direct Compaction 与 Direct Reclaim 对业务线程的阻塞；持久化与吞吐拆解 Major Fault 读盘延迟及 `zram` 压缩与磁盘 Swap 的取舍；隔离与护栏厘清 `oom_score_adj` 保护与 `oom_reaper` 异步收页防死锁。

![虚拟地址到物理页跨越五道关卡，失衡即引发毛刺或 OOM](assets/03-virtual-memory-oom/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内核机制与参数 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 地址空间与按需调页 | 多线程缺页为何等锁？`bgsave` 为何报 `ENOMEM` 或内存翻倍？ | Maple Tree、Per-VMA Lock、4/5 级页表、`overcommit_memory` | `cat /proc/<pid>/smaps_rollup`、`sar -B` |
| 第 2 章 · 页表、TLB 与大页 | `PageTables` 占数 GiB、`dTLB-load-misses` 飙高怎么治？ | TLB 覆盖算术、`Hugetlbfs`、THP `madvise`、Direct Compaction | `perf stat -e dTLB-load-misses`、`/proc/meminfo` |
| 第 3 章 · Buddy、SLUB 与水线 | `free` 有余量为何偶发卡顿 `100 ms`？该关 Swap 还是开 `zram`？ | Buddy `order 0..10`、三水线、`watermark_scale_factor`、MGLRU | `sar -B`（看 `pgscand/s`）、`/proc/zoneinfo` |
| 第 4 章 · OOM Killer 与黑洞 | OOM 怎么打分？剩 `24 GiB` 空闲为何还报 `order=2` OOM？ | `PAGE_ALLOC_COSTLY_ORDER`、`oom_badness`、`buddyinfo`、负 `dentry` | `dmesg -T`、`/proc/buddyinfo`、`slabtop -sc` |
| 第 5–6 章 · 复盘与 Runbook | 数据库 THP 毛刺、`dentry` 吃光 `42 GiB`、`smaps` 锁雪崩怎么治？ | 三起典型故障复盘、12 步量化排障清单 | `vmstat 1`、`offcputime-bpfcc`、`slabtop` |

## 第 1 章 · 虚拟地址空间、多级页表与按需调页决定了内存承诺边界

进程调用 `malloc()` 或 `mmap()` 拿到 `1 GiB` 缓冲指针的那一刻，Linux 内核并未分配任何一个 `4 KiB` 物理页框，仅在进程地址空间目录登记了一段虚拟区间契约 [[1]](https://www.kernel.org/doc/gorman/html/understand/)。理解这套“申请记契约、访问补物理页”的延迟兑付模型，是拆解 `mmap_lock` 争用、内存统计口径与 `fork()` 翻倍事故的基础。

### 1.1 `mm_struct`、VMA 与红黑树到 Linux 6.1 Maple Tree 的无锁演进

内核用 `struct mm_struct` 统管进程的虚拟地址空间，其中每段权限相同的连续虚拟区间（代码段、堆、动态库映射、栈或匿名 `mmap` 区）表示为一个 `struct vm_area_struct`（VMA）[[1]](https://www.kernel.org/doc/gorman/html/understand/)。

在 Linux 6.1 之前，内核用红黑树（`mm->mm_rb`）加双向链表管理全部 VMA，并靠进程级读写信号量 `mmap_sem`（Linux 5.8 改名 `mmap_lock`）保护并发：
- **写锁（`down_write`）**：`mmap()`、`munmap()`、`mprotect()`、`brk()`，以及需要改 VMA 属性的 `madvise`（如 `MADV_HUGEPAGE`、`MADV_DONTFORK`），拆分合并 VMA 时独占写锁；分配器（jemalloc / tcmalloc / Go runtime）高频调用的 `madvise(MADV_DONTNEED / MADV_FREE)` 只取读锁。
- **读锁（`down_read`）**：工作线程触发缺页异常（Page Fault）查找地址所属 VMA，或外部读取 `/proc/<pid>/maps`、`/proc/<pid>/smaps` 时持读锁。

在百核机器运行大型 JVM、Go 或检索服务时，单进程 VMA 常达数万个（默认上限 `vm.max_map_count = 65530`）。红黑树指针跳转易引发 Cache Miss 且不支持 RCU 无锁读；一旦某线程调 `mmap` / `munmap` 等写锁，`rw_semaphore` 防写者饥饿机制会把后续所有触发次缺页的业务线程全拦在写者身后排队，制造百毫秒级并发停顿。内核社区分两步缓解了这一瓶颈：
1. **Linux 6.1 合入 Maple Tree（Liam Howlett）** [[4]](https://lwn.net/Articles/845507/)：废弃红黑树与链表，改用面向区间设计的缓存行对齐 B-Tree 变体 Maple Tree，原生支持 RCU 无锁读遍历。
2. **Linux 6.4 合入 Per-VMA Lock（Suren Baghdasaryan）** [[5]](https://lwn.net/Articles/906852/)：在 `vm_area_struct` 内置细粒度锁；线程发生缺页时经 RCU 在 Maple Tree 无锁定位 VMA 并仅锁住该单个 VMA 补页，在这条路径上旁路全局 `mmap_lock`（LWN 介绍的版本只处理未换出的匿名页缺页，其余仍回退 `mmap_lock`）；原型阶段的性能收益约为推测式缺页补丁的 `75%`。

### 1.2 四级/五级页表硬件遍历与按需调页（Minor vs Major Fault）

主流 `x86_64` 架构提供四级页表（48-bit 寻址，单进程虚拟空间 `256 TiB`，用户与内核各 `128 TiB`）与 Ice Lake / Zen 4+ 支持的五级页表（LA57，57-bit 寻址，虚拟空间 `128 PiB`，物理寻址 `4 PiB`） [[2]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[3]](https://docs.kernel.org/arch/x86/x86_64/5level-paging.html)。标准 `4 KiB`（$`2^{12}\text{ B}`$）页下，最低 `12 bit` 为页内偏移，高位按每段 `9 bit` 切分——因单个页表页占 `4 KiB`、每项 `8 B`，恰好容纳 $`4096 / 8 = 512 = 2^9`$ 项：

$$\text{VA}_{57\text{-bit}} = \underbrace{\text{PGD}}_{9\text{ b}} \;\Vert\; \underbrace{\text{P4D}}_{9\text{ b}} \;\Vert\; \underbrace{\text{PUD}}_{9\text{ b}} \;\Vert\; \underbrace{\text{PMD}}_{9\text{ b}} \;\Vert\; \underbrace{\text{PTE}}_{9\text{ b}} \;\Vert\; \underbrace{\text{Offset}}_{12\text{ b}}$$

（48-bit 四级模式下 `P4D` 折叠，使用 `PGD → PUD → PMD → PTE` 共 $`4 \times 9 + 12 = 48\text{ bit}`$。）

![TLB 未命中走多级页表，缺页按页状态分流快慢路径](assets/03-virtual-memory-oom/fig-02.svg)

CPU 发起访存时，地址翻译按快慢走三条分支 [[2]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[22]](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)：
1. **dTLB 命中（约 `0.5–2 ns`）**：核内 L1/L2 dTLB（见 [SYS-01](./01-cpu-cache-hw.md)）直接命中虚拟页号到物理页帧号（PFN）映射，零额外访存。
2. **TLB Miss 但 PTE 有效（硬件遍历，多付 `4–5` 次内存引用）**：硬件页表遍历器从 `CR3` 寄存器取 `PGD` 物理基址逐级查至 `PTE`；若穿透 CPU Cache 落到 DRAM，单次未命中多付 `4–5` 次主存引用（数十至上百纳秒）后回填 TLB。
3. **缺页异常（`#PF` 陷入 `arch/x86/mm/fault.c`）**：当 `PTE` 驻留位 `Present=0` 或写操作撞上只读位，进入内核 `do_user_addr_fault()` 按需调页（Demand Paging）：
   - **次缺页（Minor Fault，约 `1–3 μs`）**：无磁盘 I/O。含首次写入匿名页分配清零物理页、`mmap` 文件页已在 Page Cache 补填 `PTE`，或 `fork()` 写时复制（CoW）拷贝私有 `4 KiB` 页。由 `sar -B` 的 `fault/s - majflt/s` 观测。
   - **主缺页（Major Fault，NVMe 约 `50–200 μs`，云盘可达毫秒级）**：目标页不在内存（冷代码/数据文件 `mmap` 读取，或换出至磁盘 Swap 的匿名页），线程睡眠等待块 I/O 读盘回填（见 [SYS-02](./02-process-scheduler.md)）。在线服务 `majflt/s` 持续飙高必伴随尾延迟劣化。

### 1.3 `VSZ`、`RSS`、`PSS`、`USS` 口径辨析与 `smaps_rollup`

多进程共享动态库、`mmap` 文件或 `fork()` 父子共享页时，四种统计口径差异显著 [[21]](https://docs.kernel.org/filesystems/proc.html)：
- **`VSZ`（`VIRT`）**：所有 VMA 声明的虚拟地址总长，未触碰区不占物理页，不可用于判定内存泄漏。
- **`RSS`（`RES`）**：页表实际指向物理内存的页数（`RssAnon + RssFile + RssShmem`）。若 `N` 个进程共享 `1 GiB` 内存，每个进程 `RSS` 均计入 `1 GiB`，直接累加会虚增 `N` 倍。
- **`PSS`（按比例分摊驻留集）**：私有页 `100%` 计入，被 `k` 个进程共享的页按 $`1 / k`$ 均摊。全机进程 `PSS` 之和严格等于用户态总物理占用，是容量核算的黄金标准。
- **`USS`（独占驻留集，`Private_Clean + Private_Dirty`）**：仅该进程独占的物理页，精确对应 `kill -9` 该进程后宿主机能立即回收的物理内存量。

线上严禁对大进程高频执行 `cat /proc/<pid>/smaps`（持锁遍历数万 VMA 会阻塞缺页百毫秒），应使用 Linux 4.14+ 内核预汇总接口 `/proc/<pid>/smaps_rollup` [[21]](https://docs.kernel.org/filesystems/proc.html)：

```bash
$ cat /proc/18420/smaps_rollup
55a8c1200000-7fff9d3f1000 ---p 00000000 00:00 0          [rollup]
Rss:            41943040 kB
Pss:            23068672 kB
Shared_Dirty:   36700160 kB
Private_Clean:     65536 kB
Private_Dirty:   4128768 kB
Swap:                  0 kB
```

该快照为 `fork()` 持久化子进程：虽 `Rss` 达 `40 GiB`（`41,943,040 kB`），但 `35 GiB` 为父子共用的 `Shared_Dirty`，`Pss` 为 `22 GiB`，独占 `USS` 仅 `4.00 GiB`。

### 1.4 `vm.overcommit_memory` 三档契约与 `fork()` 写时复制陷阱

内核是否允许开出超过物理内存总额的虚拟地址支票，由 `vm.overcommit_memory` 控制 [[6]](https://docs.kernel.org/mm/overcommit-accounting.html)：
- **`0`（默认启发式 `OVERCOMMIT_GUESS`）**：Linux 5.2 起单次申请只与 RAM 总量加 Swap 总量比较，仅拦截超过这一总额的离谱单次申请（5.2 之前才比较空闲页、可回收缓存与 Swap 余量），但允许累计虚拟承诺超卖。
- **`1`（无条件放行 `OVERCOMMIT_ALWAYS`）**：所有虚拟空间申请无条件放行，缺页时交由回收器兜底；Redis 管理文档要求设为 `1` [[23]](https://redis.io/docs/latest/operate/oss_and_stack/management/admin/)。
- **`2`（严格禁止超卖 `OVERCOMMIT_NEVER`）**：要求全机已承诺私有可写虚拟空间 `Committed_AS` 不得超过硬上限 `CommitLimit`（超限即返回 `-ENOMEM`）：

$$\text{CommitLimit} = \text{Swap}_{\text{total}} + \text{RAM}_{\text{total}} \times \frac{\text{vm.overcommit\_ratio}}{100}$$

在 `fork()` 派生子进程时需警惕两重风险 [[7]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)：其一，在 `64 GiB` 无 Swap 主机上，`40 GiB` RSS 的 Redis 执行 `BGSAVE`（或大堆 JVM 旧版 `fork` 调外部命令），`fork()` 要为子进程的私有可写映射再记入约 `40 GiB` 承诺：`overcommit_memory=2` 下 `Committed_AS` 超过 `CommitLimit` 即报 `Cannot allocate memory`，Linux 5.2 之前的 `overcommit_memory=0` 启发式也可能因空闲内存不足拒绝（Redis 需配 `overcommit_memory=1`，应用调子进程改用 `posix_spawn` / `vfork`）；其二，即便 `fork` 成功，若快照写出期间主线程高频写入改写 `30%` 键空间，CoW 将真实新分配 `12 GiB` 物理页，故依赖 `fork()` 快照的实例单机内存上限应控在物理内存的 `50%–60%` 以内。

## 第 2 章 · 页表内存开销、TLB 覆盖率与 HugePages / THP 双刃剑

当单机内存迈入 `512 GiB`–`2 TiB` 时代，传统的 `4 KiB` 页粒度面临严峻的算术瓶颈：页表自身消耗数 GiB 内核内存，而微小的硬件 TLB 因覆盖率过低频繁穿透主存 [[2]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) [[9]](https://docs.kernel.org/admin-guide/mm/hugetlbpage.html)。

### 2.1 页表体积与 TLB 覆盖算术：`4 KiB` vs `2 MiB` / `1 GiB` 大页

设进程驻留集为 $`M`$（`GiB`）、页大小为 $`P`$（`KiB`）、单核二级共享 TLB（STLB）容量为 $`E_{\text{TLB}}`$（现代 Xeon / EPYC 单核典型值 `1536` 项），总页数 $`N_{\text{pages}}`$、末级页表（每项 `8 B`）开销 $`S_{\text{PTE}}`$ 与 TLB 最大覆盖范围 $`R_{\text{TLB}}`$ 为：

$$N_{\text{pages}} = \frac{M \times 1024^2}{P}, \qquad S_{\text{PTE}} = \frac{N_{\text{pages}} \times 8}{1024^2}\text{ (MiB)}, \qquad R_{\text{TLB}} = \frac{E_{\text{TLB}} \times P}{1024}\text{ (MiB)}$$

使用 `tools/arith.py pagetable` 对 `512 GiB` RSS、`1536` 项 TLB 复算：

```bash
$ python3 tools/arith.py pagetable 512 4 1536
pages 134,217,728, leaf PTE 1024.00 MiB, TLB reach 6.00 MiB

$ python3 tools/arith.py pagetable 512 2048 1536
pages 262,144, leaf PTE 2.00 MiB, TLB reach 3072.00 MiB
```

对比可见两项数量级跃迁：
1. **末级页表压降 `512` 倍**：`4 KiB` 页下 `512 GiB` 拆成 `134,217,728` 页，单进程末级 `PTE` 即占 `1024.00 MiB` 不可交换内存；若 PostgreSQL 启动 `200` 个连接进程各自映射共享缓冲且未共享页表，`/proc/meminfo` 的 `PageTables` 将涨至近 `200 GiB`。换用 `2 MiB`（`2048 KiB`）大页后，映射在第三级 `PMD` 直接终止，总页数降至 `262,144`，末级页表降至 `2.00 MiB`（静态 `Hugetlbfs` 还支持多进程共享同一物理 `PMD` 页表页）[[9]](https://docs.kernel.org/admin-guide/mm/hugetlbpage.html)；若用 `1 GiB` 大页（第二级 `PUD` 终止），仅 `512` 页、表项仅占 `4.00 KiB`。
2. **TLB 覆盖从 `6.00 MiB` 扩至 `3072.00 MiB`（`1 GiB` 大页 `512` 页即可实现 `512 GiB` 全覆盖）**：`4 KiB` 页下 `1536` 项 TLB 仅覆盖 `6.00 MiB`，随机访存几乎全走 `4` 级页表遍历；换成 `2 MiB` 大页后单槽覆盖扩大 `512` 倍达 `3072.00 MiB`，遍历层级减至 `3` 级（`1 GiB` 减至 `2` 级）。可用 `perf stat` 量化硬件页表遍历惩罚 [[22]](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)：

```bash
$ perf stat -e dTLB-loads,dTLB-load-misses,dtlb_load_misses.walk_active,cycles -p $(pidof java) -- sleep 10
    48,210,492,110      dTLB-loads
     1,928,419,684      dTLB-load-misses          #  4.00% of all dTLB accesses
    34,711,554,312      dtlb_load_misses.walk_active
   152,390,118,400      cycles                    #  22.78% walk_active / cycles
```

当 `walk_active / cycles` 超过 `5%`（上例达 `22.78%`），开启 `2 MiB` 大页通常能换来可观的吞吐提升，具体幅度要在本机压测里量。

![512 GiB 内存换用 2 MiB 大页可将末级页表压降 512 倍](assets/03-virtual-memory-oom/fig-03.svg)

### 2.2 静态 `Hugetlbfs` vs 透明大页（THP）与 `always` 的三大病灶

Linux 提供两套大页机制 [[8]](https://docs.kernel.org/admin-guide/mm/transhuge.html) [[9]](https://docs.kernel.org/admin-guide/mm/hugetlbpage.html)：
- **静态 `Hugetlbfs`（`2 MiB` / `1 GiB`）**：启动期预留专用池（`1 GiB` 通过内核引导参数 `hugepagesz=1G hugepages=512`，`2 MiB` 通过 `vm.nr_hugepages`），应用显式通过 `MAP_HUGETLB` 或挂载 `hugetlbfs` 使用。物理页永不拆散、无在线规整停顿、永不 Swap 且支持 PMD 共享，适合 DPDK、PostgreSQL、KVM 虚机（见 [SYS-07](./07-kvm-qemu-memory.md)）；代价是预留空闲页无法借给常规 `4 KiB` 分配。
- **透明大页（THP，`2 MiB`）**：无需改代码。匿名页缺页时自动尝试申请 `order=9`（$`2^9 \times 4\text{ KiB} = 2\text{ MiB}`$）连续页，不足时回退 `4 KiB` 并由后台 `khugepaged` 扫描合并，回收时可经 `split_huge_page` 拆回 `512` 个 `4 KiB` 页。

为何数据库与 Redis 严禁全局开启 `THP = always` [[7]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/) [[10]](https://lwn.net/Articles/368869/)？
1. **同步 Direct Compaction 造成数十到上百毫秒的毛刺**：节点长期运行碎片化后 `order=9` 连续块耗尽，在 `enabled=always` 叠 `defrag=always` 下，业务线程一次普通缺页就会陷入 `__alloc_pages_direct_compact()` 同步搬移上千个 `4 KiB` 页并广播 TLB 刷新中断，单次卡顿可达数十到上百毫秒（示意量级，`/proc/vmstat` 中 `compact_stall` 激增）。
2. **`fork()` CoW 写放大 `512` 倍**：Redis `BGSAVE` 期间改写 `64 B` 键值，在 Linux 5.8 之前的内核上会触发整块 `2 MiB` 大页拷贝（写放大 `512` 倍），5.8 起改为先拆 PMD 再按 `4 KiB` 复制，代价变为拆页与锁竞争，瞬时打满内存带宽并令 RSS 翻倍冲顶 OOM。
3. **稀疏对象内部碎片与 `khugepaged` 锁干扰**：多 Arena 分配器里仅含少量有效 `4 KiB` 页的 `2 MiB` 区间被合并后物理占用虚胖，且合并期间短暂冻结页表映射。

### 2.3 生产基线：`enabled=madvise` 配合 `defrag=defer+madvise`

![THP 设为 madvise 兼顾大页吞吐收益与数据库低尾延迟](assets/03-virtual-memory-oom/fig-04.svg)

一刀切设为 `enabled=never`（`0 ms` 规整、`1` 倍无额外放大）虽能避坑，却让同机混部的 JVM 与 AI 推理痛失大页红利。本文建议的组合为（参数语义见 [[8]](https://docs.kernel.org/admin-guide/mm/transhuge.html)）：

```bash
echo madvise > /sys/kernel/mm/transparent_hugepage/enabled
echo defer+madvise > /sys/kernel/mm/transparent_hugepage/defrag
```

该配置下，未声明 `MADV_HUGEPAGE` 的 Redis / MySQL 稳守 `4 KiB` 页免受规整与 CoW 膨胀；而开启 `-XX:+UseTransparentHugePages` 的 OpenJDK、vLLM / ClickHouse 在显式标记区独享 `2 MiB` 大页，但碎片不足时这些 `MADV_HUGEPAGE` 区仍会像 `always` 一样进入同步直接回收与规整，只有未声明区才交给 `kswapd` / `kcompactd` 后台处理。

## 第 3 章 · Buddy 伙伴系统、SLUB 分配器与内存回收三水线

缺页与内核对象申请最终落向物理层：Buddy 伙伴系统按 `4 KiB`–`4 MiB` 批发连续页框，SLUB 分配器将页框切分为百字节级内核结构体，而三道水线与 LRU 引擎决定了内存吃紧时系统是后台平滑腾退还是前台同步卡死 [[11]](https://docs.kernel.org/mm/physical_memory.html) [[12]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。

### 3.1 Buddy 伙伴系统（`order 0..10`）与 SLUB 三级缓存

物理内存按 NUMA 节点（`pglist_data`）→ 内存域（`Zone`：`ZONE_DMA`、`ZONE_DMA32` 及管理 `4 GiB` 以上主力的 `ZONE_NORMAL`）划分（跨 NUMA 拓扑详见 [SYS-06](./06-numa-pcie-iommu.md)）。每个 Zone 由 Buddy 伙伴系统维护 `order = 0..10` 共 11 条空闲块链表，阶数 `k` 对应连续 $`2^k`$ 个 `4 KiB` 页：
- `order=0`（`4 KiB` 单页）：前置无锁 Per-CPU Pageset（PCP）链表，快路径取页仅约 `100 ns`；
- `order=2`（`16 KiB`）：传统连续内核线程栈 `THREAD_SIZE` 粒度；
- `order=3`（`32 KiB`）：内核高成本分水岭 `PAGE_ALLOC_COSTLY_ORDER` 及 SLUB 复合页常用上限；
- `order=9`（`2 MiB`）与 `order=10`（`4 MiB`）：THP 大页与常规 Buddy 最大连续块。

为防止不可移动的内核页把整片 `2 MiB` 钉死无法合并，Buddy 按迁移属性将页块分为 `MIGRATE_UNMOVABLE`（内核 Slab/页表）、`MIGRATE_MOVABLE`（用户匿名页与 Page Cache，可修改页表自由迁移规整）和 `MIGRATE_RECLAIMABLE`（可丢弃目录项缓存）[[10]](https://lwn.net/Articles/368869/)。在 Buddy 之上，SLUB 分配器管理 `dentry`（`192 B`）、`task_struct`、`sk_buff` 等对象池（`kmem_cache`），通过 Per-CPU 活跃页无锁分配 → Per-CPU Partial → Per-Node Partial 三级结构消除多核锁争用。

### 3.2 回收三水线算术：为何 `256 GiB` 节点默认仅留 `262.14 MiB` 异步缓冲？

每个 Zone 靠三道水线（`WMARK_HIGH`、`WMARK_LOW`、`WMARK_MIN`）调度回收节奏 [[12]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。在 Linux 6.6 中，水线间距由 `vm.min_free_kbytes` 与 `vm.watermark_scale_factor`（范围 `1..3000`，单位万分之一，默认 `10` 即受管内存 $`M_{\text{managed}}`$ 的 `0.1%`）决定：

$$\text{gap} = \max\left(\frac{\text{WMARK\_MIN}}{4},\ M_{\text{managed}} \times \frac{\text{vm.watermark\_scale\_factor}}{10000}\right)$$

$$\text{WMARK\_LOW} = \text{WMARK\_MIN} + \text{gap}, \qquad \text{WMARK\_HIGH} = \text{WMARK\_MIN} + 2 \times \text{gap}$$

![空闲页跌破三水线，分配从纳秒快路径退化为同步阻塞](assets/03-virtual-memory-oom/fig-05.svg)

以一台 `256 GiB`（`262,144 MiB`）服务器配置 `vm.min_free_kbytes = 262144`（`256.00 MiB`）且保留默认 `scale_factor = 10` 为例：
- 步长 $`\text{gap} = 262,144 \times 0.001 = \mathbf{262.14\text{ MiB}}`$；
- **`WMARK_MIN = 256.00 MiB`**（普通线程禁入底线）、`WMARK_LOW = 518.14 MiB`（唤醒 `kswapd0` 线）、`WMARK_HIGH = 780.29 MiB`（`kswapd0` 停工线）。

这意味着从唤醒后台 `kswapd0` 到跌破救命底线之间，异步缓冲带仅有 `262.14 MiB`。在 `25 Gbps` 线速收包（`3.125 GB/s`）或并发反序列化冲击下，约 `88 ms` 即可击穿 `WMARK_MIN`，迫使所有申请内存的前台业务线程陷入 `__alloc_pages_slowpath()` 执行同步 Direct Reclaim，单次分配从百纳秒级拖到毫秒级（示意量级）。通过 `/proc/zoneinfo` 与 `sar -B` 可精准捕获取证：

```bash
$ sar -B 1 2
10:15:01 AM  pgpgin/s pgpgout/s   fault/s  majflt/s  pgfree/s pgscank/s pgscand/s pgsteal/s    %vmeff
10:15:02 AM      0.00  48120.00 142810.00      0.00 158200.00  32400.00 118500.00 149100.00     98.81
```

`pgscank/s` 为后台 `kswapd` 扫页，而 `pgscand/s > 0`（对应 `/proc/vmstat` 的 `allocstall_normal`）即前台业务正在承受同步直接回收阻塞。调优正解：保持 `min_free_kbytes` 在 `256 MiB–1 GiB`，将 `vm.watermark_scale_factor` 上调至 `100..200`（`1%–2%`）——设为 `150` 时 `gap` 扩至 `3.84 GiB`，`kswapd0` 提前数 GiB 温和回收即可将 `pgscand/s` 压归零。

### 3.3 Linux 6.1 多代 LRU（MGLRU）与 `vm.swappiness` / `zram` 取舍

传统内核维护匿名与文件各两条 `Active / Inactive` 双链表（Gorman 描述的 2.4 内核还只有一对 `active_list / inactive_list` [[1]](https://www.kernel.org/doc/gorman/html/understand/)），回收时需通过反向映射（`rmap`）逐页反查进程页表 `Accessed` 位，锁竞争重且易被大文件顺序扫描冲垮热缓存。Linux 6.1 合入的 MGLRU（`CONFIG_LRU_GEN`）彻底革新了页面老化机制 [[13]](https://docs.kernel.org/admin-guide/mm/multigen_lru.html) [[14]](https://lwn.net/Articles/856931/)：

![MGLRU 批量扫描页表维护四代队列，压低回收开销](assets/03-virtual-memory-oom/fig-06.svg)

- **四代梯度环（`gen 0`..`gen 3`）与页表批量扫描**：新缺页与二次命中热页归入最新代 `gen 3`，未访问页随代数递增自然滑向 `gen 2 → gen 1`，驱逐只动最老代 `gen 0`；老化阶段顺着进程 `mm_struct` 页表正扫 `Accessed` 位，并用 Bloom Filter 跳过冷页表子树。Google 在数千万 ChromeOS 与约百万 Android 设备上启用 MGLRU 后，全机群剖析显示 `kswapd` CPU 消耗总体降低 `40%` [[15]](https://github.com/torvalds/linux/commit/e1fd09e3d1dd4a1a8b3b33bc1fd647eee9f4e475)；`min_ttl_ms` 是给没有 `oomd` 的笔记本与台式机防抖用的，最近 `N` 毫秒的工作集保不住时会直接触发 OOM [[13]](https://docs.kernel.org/admin-guide/mm/multigen_lru.html)。

同时需纠正关于 `vm.swappiness`（Linux 5.8+ 范围 `0..200`）的陈旧误区 [[12]](https://docs.kernel.org/admin-guide/sysctl/vm.html) [[17]](https://chrisdown.name/2018/01/02/in-defence-of-swap.html)：它并非触发 Swap 的容量百分比，而是匿名页扫描权重 `anon_prio = swappiness` 与文件页权重 `file_prio = 200 - swappiness` 的比值。设为 `0` 会死保进程启动后再未触碰的数十 GiB 僵尸冷匿名页，反而踢空数据库热索引 Page Cache 引发读盘风暴。现代云节点虽应规避易陷 I/O 死锁的慢盘 Swap，但推荐启用纯内存压缩块设备 `zram`（`lz4`/`zstd` 压缩，压缩比与延迟随数据而变，上线前用本机数据实测）配合 `swappiness = 100..150` 将冷匿名页原地压缩腾出真内存（Meta TMO 用的是同类的 `zswap` 压缩内存加 SSD 后端 [[16]](https://dl.acm.org/doi/10.1145/3503222.3507731)）。

## 第 4 章 · OOM Killer 触发链路、打分算术与内核 Slab 黑洞

当异步与同步回收均无法满足页框申请时，内核启动最后一道防线 OOM Killer 发送 `SIGKILL` 强杀受害进程以保全系统 [[18]](https://lwn.net/Articles/391222/) [[19]](https://lwn.net/Articles/668126/)。线上排障必须看清两个反直觉事实：“压垮水线的触发者”未必是“得分最高的被杀者”，且整机剩余数十 GiB 空闲页时照样可能暴发 OOM。

### 4.1 `__alloc_pages_slowpath()`、`COSTLY_ORDER=3` 分水岭与 `oom_reaper`

追踪 Linux 6.6 `mm/page_alloc.c` 的慢路径 `__alloc_pages_slowpath()`，内核触发 OOM 前严格遵循四步判定 [[19]](https://lwn.net/Articles/668126/)：

![分配慢路径经回收与规整十六轮无果后触发 OOM](assets/03-virtual-memory-oom/fig-07.svg)

1. **异步唤醒**：快路径低于 `WMARK_LOW` 失败后，调用 `wake_all_kswapds()` 唤醒 `kswapd0` 并按 `WMARK_MIN` 重试。
2. **同步规整与回收（最多 `16` 轮）**：跌破 `WMARK_MIN` 后，业务线程交替执行直接规整与直接回收；连续重试满 `MAX_RECLAIM_RETRIES = 16` 轮仍无进展才判定回收失败。
3. **高阶分水岭 `PAGE_ALLOC_COSTLY_ORDER = 3`（`32 KiB`）**：申请阶数 `order > 3`（如 `order=9` 的 `2 MiB` THP 大页）失败时，内核直接返回 `NULL` 绝不触发全局 OOM；唯有 `order <= 3`（`4 KiB`..`32 KiB`，如 `order=2` 的 `16 KiB` 内核栈）失败且未带 `__GFP_NORETRY` 时，才调用 `out_of_memory()` 全局诛杀。
4. **异步收页线程 `oom_reaper`** [[19]](https://lwn.net/Articles/668126/)：为防止收到 `SIGKILL` 的受害进程正卡在 `D` 状态等锁无法退出释放内存（见 [SYS-02](./02-process-scheduler.md)），Linux 4.6 引入 `oom_reaper` 内核线程，旁路直接剥离回收受害进程的私有匿名页表映射。

### 4.2 `oom_badness()` 精确打分算术与 `-1000` 免死红线

内核在约束域（全局或超限 cgroup，见 [SYS-11](./11-cgroups-v2-psi.md)）内调用 `oom_badness()` 选出最高分进程处决 [[18]](https://lwn.net/Articles/391222/)。现代内核（Linux 2.6.36 至今）早已废弃运行时间或 `nice` 启发式，纯粹按物理驻留与页表总占比叠加 `oom_score_adj`（`-1000..+1000`）线性计算。设总可用页数为 $`T = \text{RAM}_{\text{pages}} + \text{Swap}_{\text{pages}}`$，进程占用页数为：

$$P = \text{RSS}_{\text{anon+file+shmem}} + \text{Swapents} + \text{PageTables\_pages}$$

$$\text{badness} = \left\lfloor \frac{P \times 1000}{T} \right\rfloor + \text{oom\_score\_adj}, \qquad \text{/proc/<pid>/oom\_score} = \left\lfloor \frac{(1000 + \text{badness}) \times 2}{3} \right\rfloor$$

算例：在 `128 GiB` RAM、`0 GiB` Swap 节点上，数据库 进程 A 占 `48 GiB` RSS + `1 GiB` 页表（`oom_score_adj = 0`），得分为 $`\lfloor 49 / 128 \times 1000 \rfloor = \mathbf{382}`$；批处理 进程 B 仅占 `16 GiB` RSS 但配了 `oom_score_adj = +500`，得分为 $`125 + 500 = \mathbf{625} > 382`$，OOM Killer 优先击毙进程 B 保住数据库（`/proc/<pid>/oom_score` 中两者分别显示为 `921` 与 `1082`）（对应 Kubernetes QoS 打分原理，见 [SYS-15](./15-kubelet-qos-eviction.md)）。

红线护栏：`oom_score_adj = -1000` 代表绝对免死（直接得 `0` 分），仅限授予 `sshd`、`kubelet`、`containerd` 等轻量守护进程；若误赋给业务大内存容器，全局内存枯竭时其他可杀进程会先被杀掉，最终无进程可杀时内核打印 `Out of memory and no killable processes...` 并以 `System is deadlocked on memory` 触发 panic 宕机（cgroup 内 OOM 不会 panic）。排查 OOM 必读 `dmesg -T` 四要素：

```text
[Thu Dec  3 03:42:18 2026] java invoked oom-killer: gfp_mask=0x140dca(GFP_HIGHUSER_MOVABLE|__GFP_COMP|__GFP_ZERO), order=0, oom_score_adj=0
[Thu Dec  3 03:42:18 2026] Node 0 Normal free:254812kB boost:0kB min:262144kB low:530576kB high:799008kB
[Thu Dec  3 03:42:18 2026] oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=/,mems_allowed=0,global_oom,task_memcg=/batch.slice,task=log-worker,pid=31044,uid=1001
[Thu Dec  3 03:42:18 2026] Out of memory: Killed process 31044 (log-worker) total-vm:25165824kB, anon-rss:16773120kB, file-rss:4096kB, shmem-rss:0kB, UID:1001 pgtables:34816kB oom_score_adj:500
```

依次核对：`order=0`（申请阶数）、`free < min`（水线失守）、`CONSTRAINT_NONE / global_oom`（全局枯竭而非 `CONSTRAINT_MEMCG` 容器限额）及末尾被杀者 `anon-rss` 与 `oom_score_adj`。

### 4.3 为什么 `free -h` 剩 `24 GiB` 空闲，系统仍报 OOM 或内存失踪？

1. **低阶外碎片耗尽 `order=2..3` 连续块**：某长期运行的 `128 GiB` 节点报 `order=2` OOM 时，查看 `/proc/buddyinfo` 各阶（`order=0..10`）块数：

```bash
$ cat /proc/buddyinfo
Node 0, zone   Normal 4194304 1048576     0      0      0      0      0      0      0      0      0
```

![剩余 24 GiB 全碎在低阶页，高阶归零照样触发 OOM](assets/03-virtual-memory-oom/fig-08.svg)

核算可知：`order=0`（`4 KiB` 单页）有 `4,194,304` 块（`16384 MiB`），`order=1`（`8 KiB` 双页）有 `1,048,576` 块（`8192 MiB`），合计剩余 `24 GiB`；但因不可移动 Slab 页穿插钉死，`order=2`（`16 KiB` 内核栈）、`order=3`（`32 KiB` 成本阈值）、`order=4..8`（`64–1024 KiB`）与 `order=9`（`2 MiB` 大页）全部为 `0` 块。新建线程申请连续 `16 KiB` 栈（未开 `CONFIG_VMAP_STACK` 时）因 `order=2 <= 3` 规整失败直接触发全局 OOM。现代内核应确认开启 `CONFIG_VMAP_STACK=y`。
2. **内核 Slab 黑洞（`SUnreclaim` 与负 `dentry`）**：当 `MemTotal - MemAvailable` 超出全机进程 `PSS` 之和 `10 GiB` 以上时，查 `/proc/meminfo` 的 `Slab` 与 `slabtop -sc` [[20]](https://bugzilla.redhat.com/show_bug.cgi?id=1779325)——`SUnreclaim` 上涨多为句柄/Socket/僵尸 `memcg` 泄漏；`SReclaimable` 高居不下则多为数亿条负目录项（Negative `dentry`）堆积。
3. **无盘 `tmpfs`（`/dev/shm`）与锁页内存（`Mlocked`）**：无 Swap 节点上写入 `/dev/shm`（计入 `Shmem`）的文件与 `mlock` / RDMA / GPU 锁页内存（见 [SYS-18](./18-ai-node-architecture.md)）均无法被 `kswapd` 回收。

## 第 5 章 · 反模式避坑与三起典型故障复盘

### 5.1 线上严禁触碰的三类调优反模式

- **定时跑 `echo 3 > /proc/sys/vm/drop_caches`**：瞬间清空百 GiB 数据库热 Page Cache 与 `dentry` 引发底层存储读 IOPS 雪崩，且遍历释放千万级节点持锁会造成数百毫秒整机卡顿 [[12]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。
- **业务容器配 `oom_score_adj = -1000`**：剥夺内核最后自救手段：容器触及限额时 OOM 无进程可杀，泄漏进程持续分配失败；宿主机全局枯竭且其他进程都被杀掉后会整机 `Kernel panic`。
- **拍脑袋设 `vm.min_free_kbytes = 32 GiB`**：`WMARK_MIN` 之下对普通业务等同报废内存；应锁在 `256 MiB–1 GiB`，改调 `vm.watermark_scale_factor = 100..200` 拉宽异步回收带。

### 5.2 【示意】案例一：数据库 `THP=always` 引发百毫秒 Direct Compaction 毛刺

某 `256 GiB` 文档数据库节点 CPU 仅 `35%`、NVMe `await 0.25 ms`，运行三周后晚高峰频发 `80–220 ms` P999 毛刺 [[8]](https://docs.kernel.org/admin-guide/mm/transhuge.html) [[10]](https://lwn.net/Articles/368869/)。排查 `sar -B` 见 `pgscand/s = 0`，而 `/proc/vmstat` 中 `compact_stall` 每分钟递增 `420` 次；`perf record` 抓到工作线程在匿名次缺页中陷入 `__alloc_pages_direct_compact → migrate_pages` 同步搬移页面拼凑 `2 MiB` 大页。将 THP 切为 `enabled=madvise`、`defrag=defer+madvise` 并滚动重启后，`compact_stall` 归零，P999 从 `210 ms` 回落至 `3.8 ms`。

### 5.3 【示意】案例二：TLS 随机路径探测致负 `dentry` 占用 `42 GiB` Slab 内存

一批 `64 GiB` 网关节点运行 `20` 天后 `MemAvailable` 跌破 `2 GiB` 频发 OOM，但 `ps` 统计全部用户进程 `RSS` 之和仅 `11.5 GiB` [[20]](https://bugzilla.redhat.com/show_bug.cgi?id=1779325)。查 `/proc/meminfo` 见 `Slab` 高达 `42.0 GiB`，`slabtop -o -sc` 显示 `dentry` 达 `2.28 亿` 个（单对象 `192 B` 占 `41.8 GiB`）。用 `bpftrace` 追踪 `access` / `faccessat` 发现：高频健康检查调用基于 NSS 的 `curl`，NSS softoken 的 `sdb_measureAccess()` 每次初始化都对随机命名、并不存在的 `.db` 文件做 `access()` 探测，留下大量 Negative `dentry`。设置 `NSS_SDB_USE_CACHE` 或升级修复后的 NSS（也可换用基于 OpenSSL 的 `curl`）消除无效探测并调 `vm.vfs_cache_pressure=150` 后，内存长期稳定在 `50 GiB+` 可用。

### 5.4 【示意】案例三：每 `10 秒` 读全量 `/proc/<pid>/smaps` 引爆 `mmap_lock` 雪崩

某 `128` 核 C++ 检索服务（`512` 线程、`58,000` 个 VMA、Linux 5.15）每隔整 `10 秒` P99 延迟便从 `7.5 ms` 跳刺至 `185 ms` [[4]](https://lwn.net/Articles/845507/) [[5]](https://lwn.net/Articles/906852/)。运行 `offcputime-bpfcc` 抓到整点时刻数百个检索线程阻塞在 `do_user_addr_fault → down_read(&mm->mmap_lock)` 达 `160 ms`：宿主机监控 Agent 每 `10 秒` 全量读取 `/proc/<pid>/smaps` 持读锁 `160 ms`，期间业务线程 `mmap` / `munmap` 等写锁触发 `rw_semaphore` 防饥饿拦截，堵死后续全部缺页读锁。将采集改为 `/proc/<pid>/smaps_rollup` [[21]](https://docs.kernel.org/filesystems/proc.html) 并升级 Linux 6.6（Maple Tree + Per-VMA Lock）后，周期毛刺不再出现。

## 第 6 章 · Runbook：内存抖动、Direct Reclaim 与 OOM 排障清单

遇到内存水位告警、无故尾延迟毛刺或进程 `SIGKILL`（Exit `137`）时，严禁盲敲 `drop_caches`，按以下 4 路径分流树与 12 步清单逐项收敛：

![内存故障排障先分清延迟毛刺与真假枯竭四条路径](assets/03-virtual-memory-oom/fig-09.svg)

- [ ] **1. 首查 `dmesg` 定性全局或容器 OOM 及申请阶数**：执行 `dmesg -T | grep -E -C 15 'Out of memory|oom-killer|Killed process'`。判据：`CONSTRAINT_MEMCG` 为容器 cgroups 触顶（转 [SYS-11](./11-cgroups-v2-psi.md)），`CONSTRAINT_NONE`（`global_oom`）为宿主机枯竭并记录首行 `order=N`；无日志转第 2–6 步查毛刺。
- [ ] **2. 查 `sar -B` 捕获取证同步 Direct Reclaim 与主缺页**：执行 `sar -B 1 5`。判据：在线服务 `pgscand/s` 必须为 `0`、稳态 `majflt/s < 10`；`pgscand/s > 0`（伴随 `/proc/vmstat` 的 `allocstall_normal` 增长）即跌破 `WMARK_MIN` 同步回收阻塞。
- [ ] **3. 调宽三水线间隔（`watermark_scale_factor`）**：执行 `sysctl vm.min_free_kbytes vm.watermark_scale_factor` 对照 `/proc/zoneinfo`。判据：`64 GiB+` 节点保持 `min_free_kbytes` 在 `262144..1048576`（`256 MiB–1 GiB`），存在 `pgscand/s > 0` 时设 `sysctl -w vm.watermark_scale_factor=150`（范围 `100..200`）提前唤醒 `kswapd0`。
- [ ] **4. 审计 THP 模式与 Direct Compaction 停顿**：检查 `/sys/kernel/mm/transparent_hugepage/{enabled,defrag}` 与 `grep compact_stall /proc/vmstat` 差值。判据：`compact_stall` 递增或运行数据库/Redis 时，切为 `enabled=madvise` 与 `defrag=defer+madvise`。
- [ ] **5. 核算页表开销与硬件 TLB 遍历惩罚**：查 `/proc/meminfo` 的 `PageTables` 并执行 `perf stat -e dTLB-loads,dTLB-load-misses,dtlb_load_misses.walk_active,cycles -p <PID> -- sleep 5`。判据：`PageTables > 4 GiB` 或 `walk_active / cycles > 5%` 时，用 `python3 tools/arith.py pagetable <GiB> 2048 1536` 复算并为 JVM/推理开启 `MADV_HUGEPAGE` 或静态 `Hugetlbfs`。
- [ ] **6. 排查 `mmap_lock` 排队与违规全量 `smaps` 读取**：用 `wc -l /proc/<PID>/maps` 与 `offcputime-bpfcc -p <PID> 5` 检查 `rwsem_down_read_slowpath`。判据：禁止监控高频读 `/proc/<PID>/smaps`，统一改读 `/proc/<PID>/smaps_rollup`，高并发节点升至 Linux 6.4+。
- [ ] **7. 审计 `fork()` CoW 翻倍余量与 `overcommit` 模式**：通过 `smaps_rollup` 核对 `Pss` 与 `Private_Dirty`。判据：Redis 节点必配 `vm.overcommit_memory=1` 防 `BGSAVE` 报 `ENOMEM`，且单实例内存控在物理内存 `50%–60%` 以内。
- [ ] **8. 核查 `overcommit_memory=2` 节点的 `CommitLimit` 余量**：执行 `grep -E 'CommitLimit|Committed_AS' /proc/meminfo`。判据：`Committed_AS / CommitLimit > 85%` 时及时扩容或上调 `vm.overcommit_ratio` 防新建线程报 `ENOMEM`。
- [ ] **9. 排查“空闲充足却报 OOM”的 `/proc/buddyinfo` 低阶外碎片**：当 `order=2..3` 报 OOM 时执行 `cat /proc/buddyinfo`。判据：若空闲页全堆在 `order=0..1` 而 `order=2..3` 为 `0`，确认内核开启 `CONFIG_VMAP_STACK=y`，低峰期触发异步规整并清理 Slab 钉子户。
- [ ] **10. 定位超过 `10 GiB` 的内核 Slab 黑洞**：查 `/proc/meminfo` 的 `Slab / SReclaimable / SUnreclaim` 并跑 `slabtop -o -sc | head -n 20`。判据：`dentry` 破数千万条时用 `bpftrace` 止住无效路径 `stat` 并设 `vm.vfs_cache_pressure=150`；`SUnreclaim` 单向增长则排查僵尸 `memcg` 或内核泄漏。
- [ ] **11. 清理无盘 `/dev/shm` 与核查锁页内存**：执行 `df -h /dev/shm` 与 `grep -E 'Shmem:|Mlocked:|Unevictable:' /proc/meminfo`。判据：删除孤儿共享内存文件并为容器配置 `--shm-size` 硬上限。
- [ ] **12. 巡检 `oom_score_adj` 免死红线、MGLRU 与 `zram`**：巡检大进程 `/proc/<PID>/oom_score_adj` 与 `/sys/kernel/mm/lru_gen/enabled`。判据：严禁业务进程设 `-1000`；Linux 6.1+ 开启 MGLRU（`0x0007`），`zram` 节点配 `vm.swappiness=100..150` 避免 `0` 误踢热文件缓存。

## 延伸阅读

- 📎 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：核内 dTLB/iTLB 微架构与 DRAM ECC 硬件容错机制。
- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：Page Cache 脏页水线（`dirty_ratio`）阻塞内存回收与写放大链路。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：跨插槽 NUMA 内存分配策略与单侧节点耗尽引发的局部 OOM。
- 📎 [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：客户机 4 级页表叠 4 级 EPT 的 `24` 次访存惩罚与宿主机大页底座。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：容器级 `memory.high / memory.max` 回收节流与 PSI 压力遥测。
- 📎 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：Kubernetes `WorkingSet` 驱逐口径与三档 QoS `oom_score_adj` 映射。
- 📎 [SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)：GPU 训练节点 `pin_memory` 与 RDMA 锁页内存风暴治理。

## 参考文献

[1] Mel Gorman. Understanding the Linux Virtual Memory Manager (Prentice Hall / Kernel.org, 2004) [https://www.kernel.org/doc/gorman/html/understand/](https://www.kernel.org/doc/gorman/html/understand/)

[2] Intel Corporation. Intel 64 and IA-32 Architectures Software Developer's Manual, Volume 3A: System Programming Guide, Part 1 (2024) [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[3] Linux Kernel Organization. 5-Level Paging (LA57) in x86_64 (Documentation/arch/x86/x86_64/5level-paging.rst) (2024) [https://docs.kernel.org/arch/x86/x86_64/5level-paging.html](https://docs.kernel.org/arch/x86/x86_64/5level-paging.html)

[4] Marta Rybczyńska. Introducing the Maple Tree (LWN.net, 2021) [https://lwn.net/Articles/845507/](https://lwn.net/Articles/845507/)

[5] Jonathan Corbet. Concurrent page-fault handling with per-VMA locks (LWN.net, 2022) [https://lwn.net/Articles/906852/](https://lwn.net/Articles/906852/)

[6] Linux Kernel Organization. Overcommit Accounting (Documentation/mm/overcommit-accounting.rst) (2024) [https://docs.kernel.org/mm/overcommit-accounting.html](https://docs.kernel.org/mm/overcommit-accounting.html)

[7] Redis Ltd. Redis Latency Problems Troubleshooting — Fork, Copy-on-Write and Transparent Huge Pages (2024) [https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)

[8] Linux Kernel Organization. Transparent Hugepage Support (Documentation/admin-guide/mm/transhuge.rst) (2024) [https://docs.kernel.org/admin-guide/mm/transhuge.html](https://docs.kernel.org/admin-guide/mm/transhuge.html)

[9] Linux Kernel Organization. HugeTLB Pages (Documentation/admin-guide/mm/hugetlbpage.rst) (2024) [https://docs.kernel.org/admin-guide/mm/hugetlbpage.html](https://docs.kernel.org/admin-guide/mm/hugetlbpage.html)

[10] Jonathan Corbet. Memory Compaction (LWN.net, 2010) [https://lwn.net/Articles/368869/](https://lwn.net/Articles/368869/)

[11] Linux Kernel Organization. Physical Memory & Page Allocation (Documentation/mm/physical_memory.rst) (2024) [https://docs.kernel.org/mm/physical_memory.html](https://docs.kernel.org/mm/physical_memory.html)

[12] Linux Kernel Organization. Documentation for /proc/sys/vm/ (min_free_kbytes, watermark_scale_factor, swappiness) (2024) [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[13] Linux Kernel Organization. Multi-Gen LRU (Documentation/admin-guide/mm/multigen_lru.rst) (2024) [https://docs.kernel.org/admin-guide/mm/multigen_lru.html](https://docs.kernel.org/admin-guide/mm/multigen_lru.html)

[14] Jonathan Corbet. Multi-generational LRU: the next generation (LWN.net, 2021) [https://lwn.net/Articles/856931/](https://lwn.net/Articles/856931/)

[15] Yu Zhao. mm: x86, arm64: add arch_has_hw_pte_young() (Linux kernel commit e1fd09e3d1dd, MGLRU series, Linux 6.1, 2022) [https://github.com/torvalds/linux/commit/e1fd09e3d1dd4a1a8b3b33bc1fd647eee9f4e475](https://github.com/torvalds/linux/commit/e1fd09e3d1dd4a1a8b3b33bc1fd647eee9f4e475)

[16] Johannes Weiner, Niket Agarwal, Dan Schatzberg et al. TMO: Transparent Memory Offloading in Datacenters (ASPLOS '22, 2022) [https://dl.acm.org/doi/10.1145/3503222.3507731](https://dl.acm.org/doi/10.1145/3503222.3507731)

[17] Chris Down. In Defence of Swap: Common Misconceptions (2018) [https://chrisdown.name/2018/01/02/in-defence-of-swap.html](https://chrisdown.name/2018/01/02/in-defence-of-swap.html)

[18] Jonathan Corbet. Another OOM killer rewrite (LWN.net, 2010) [https://lwn.net/Articles/391222/](https://lwn.net/Articles/391222/)

[19] Jonathan Corbet. Toward more predictable and reliable out-of-memory handling (LWN.net, 2015) [https://lwn.net/Articles/668126/](https://lwn.net/Articles/668126/)

[20] Red Hat Bugzilla. Bug 1779325 – when NSS_SDB_USE_CACHE not set, after curl access https, dentry increase but never released (2019) [https://bugzilla.redhat.com/show_bug.cgi?id=1779325](https://bugzilla.redhat.com/show_bug.cgi?id=1779325)

[21] Linux Kernel Organization. /proc/PID/smaps and smaps_rollup Documentation (Documentation/filesystems/proc.rst) (2024) [https://docs.kernel.org/filesystems/proc.html](https://docs.kernel.org/filesystems/proc.html)

[22] Brendan Gregg. Systems Performance: Enterprise and the Cloud, 2nd Edition — Chapter 7: Memory (Addison-Wesley, 2020) [https://www.brendangregg.com/systems-performance-2nd-edition-book.html](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)

[23] Redis Ltd. Redis administration (Redis docs) [https://redis.io/docs/latest/operate/oss_and_stack/management/admin/](https://redis.io/docs/latest/operate/oss_and_stack/management/admin/)

---

上一篇：[SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md) · [目录](./README.md) · 下一篇：[SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)
