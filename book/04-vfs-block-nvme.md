# SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟

> **一句话**：标称随机读延迟 `80 μs`、带宽 `7 GB/s` 的企业级 NVMe SSD，在线上仍会把线程拖进数十毫秒乃至数十秒的不可中断睡眠（`D` 状态；第 2 章按默认水线推算，`256 GiB` 节点排空脏页墙需 `34.95 s`）——根因分布在五道关卡：ext4 静态 `inode` 耗尽或幽灵已删句柄锁死块空间、大内存节点沿用默认 `dirty_ratio=20%` 攒出数十 GiB 脏页回写墙、缓冲文件异步 I/O 退化为同步阻塞、块层选错重锁调度器或被 `iostat %util=100%` 假象误导，以及闪存转换层（FTL）后台垃圾回收（GC）与写放大（WAF）引发的通道阻塞和提前磨穿。
>
> 🎯 **这篇文档解决什么问题**：线上存储排障最典型的三类盲区是——见 `No space left on device` 只敲 `df -h` 剩 `60%` 空间便无从下手；见数据库周期性卡顿几十秒只查慢 SQL，漏掉 `256 GiB` 节点上 `51.20 GiB` 的 Page Cache 同步回写墙；见 NVMe `%util` 达 `99%` 就盲目扩容，或均值 `128.0 μs` 而读 `p999` 冲上 `20–80 ms` 却找不到内核锁争用。本篇基于 Linux `6.6` 存储栈，逐层拆解 VFS 四大对象、ext4/XFS 日志与 `fsync` 屏障、脏页节流与 `O_DIRECT`、`io_uring` 共享双环、`blk-mq` 多队列调度及 NVMe FTL/GC/WAF 的内核机制、复算公式与生产护栏。
>
> 使用方式：第 1 章剖析 VFS 四对象、两类 `ENOSPC` 死穴、XFS 并行分配组（AG）优势及 `fsync`/`fdatasync` 写缓存屏障；第 2 章复算大内存脏页回写风暴并划定 `O_DIRECT` 边界；第 3 章拆解 `libaio` 局限、`io_uring` 双环机制与多租户 seccomp 治理；第 4 章推导 `blk-mq` 队列、`iostat %util` 失真陷阱与 NVMe GC/WAF 寿命算术；第 5 章复盘三起典型故障。线上应急排障可直接翻至第 6 章执行 12 条量化检查单。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **空间剩 `60%` 仍报 `ENOSPC`，九成源于静态 `inode` 耗尽或「已 `unlink` 未 `close`」的幽灵句柄**。ext4 格式化默认每 `16 KiB` 静态分配 `1` 个 `inode` [[23]](https://man7.org/linux/man-pages/man5/mke2fs.conf.5.html)，大量小文件会将 `df -i` 的 `IUse%` 达到 `100%`；而直接 `rm` 活跃大日志会使 `i_nlink == 0` 但 `i_count > 0`，数据块直至句柄关闭前无法释放（`lsof +L1` 秒级定位）[[1]](https://docs.kernel.org/filesystems/vfs.html)。高并发 NVMe 场景下，XFS 靠多个独立分配组（AG，个数由 `mkfs.xfs` 按容量自动确定 [[25]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)）与动态 `inode` B+ 树，扩展性显著优于单 JBD2 日志线程的 ext4 [[3]](https://docs.kernel.org/filesystems/xfs/xfs-delayed-logging-design.html)。
- **`256 GiB` 节点保留默认百分比脏页水线，会制造数十秒级同步 I/O 冻结**。默认 `vm.dirty_background_ratio=10`、`vm.dirty_ratio=20` [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html) [[22]](https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c) 在 `256 GiB` 可回收内存上要攒够 `25.60 GiB` 才唤醒后台刷盘，攒到 `51.20 GiB` 时所有 `write()` 被 `balance_dirty_pages()` 同步阻塞 [[6]](https://lwn.net/Articles/456904/)，按 `1500 MiB/s` 排空需 `34.95 s`。大内存机器须改设字节硬上限（`256 MiB` / `1.00 GiB`），自管缓冲池的数据库应开 `O_DIRECT`。
- **`libaio` 对缓冲文件静默退化为同步阻塞，`io_uring` 靠共享双环实现真异步，但多租户须严管 seccomp**。经典 `io_submit()` 仅支持 `O_DIRECT` 异步且存在元数据阻塞点 [[8]](https://www.scylladb.com/2016/02/09/qualifying-filesystems/)；`io_uring` 借 `mmap` 共享 SQ/CQ 双环消除系统调用拷贝 [[9]](https://kernel.dk/io_uring.pdf)，但曾因内核漏洞密集被 Google 在生产服务器上禁用 [[10]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)，Docker 默认 `seccomp` 配置也已不再放行 [[26]](https://github.com/moby/moby/blob/v25.0.0/profiles/seccomp/default.json)。
- **NVMe 首选 `none` 或 `kyber` 调度器，切忌用 `iostat %util` 判断闪存饱和度**。`blk-mq` 将每核 `ctx` 无锁映射至硬件 `hctx`，对接 NVMe 最高 `64K` 队列 × `64K` 深度 [[11]](https://dl.acm.org/doi/10.1145/2485732.2485740) [[16]](https://nvmexpress.org/specifications/)。单路串行读即可令 `%util` 达 `100%` 而硬件实际吞吐不足 `2%` [[15]](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)，必须联看 `aqu-sz`、`await` 与 `biolatency` 直方图。
- **NAND 异地更新与后台 GC 会把读 `p999` 拖至 `20–80 ms`，`WAF=2.5` 会让 `3.84 TB` 盘在 `0.64 年` 磨穿**。闪存按页写却按数 MiB 块花 `2–5 ms` 擦除，后台 GC 可把延迟放大约 `100` 倍 [[17]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/hao)；日写 `12 TB/day` 叠加 `WAF=2.5` 时 NAND 实写 `30.00 TB/day`（`7.81 DWPD`），`1.0 DWPD` 盘不到 `8` 个月即耗尽寿命 [[18]](https://dl.acm.org/doi/10.1145/1534530.1534544)。

本文把全书四个核心维度落到单机持久化链路：执行与调度追踪线程在 `fsync`、`balance_dirty_pages` 与块层等待中切入 `D` 状态的时机（见 [SYS-02](./02-process-scheduler.md)）；地址与容量核算 `dentry`/`inode` Slab、Page Cache 脏页水位与 SSD 预留空间（见 [SYS-03](./03-virtual-memory-oom.md)）；持久化与吞吐打通日志屏障、利特尔法则与 WAF 寿命公式；隔离与护栏落地 `io_uring` seccomp、`cgroups v2` `iocost` 限流与 12 步排障清单。

![一次落盘写穿五层关卡，任一层阻塞都会放大尾延迟](assets/04-vfs-block-nvme/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与硬件原语 | 首选观测工具 |
|---|---|---|---|
| 第 1 章 · VFS、ext4/XFS 与 `fsync` | 空间剩 `60%` 为何报 `ENOSPC`？`fsync` 为何慢？ | 四大对象、XFS AG、JBD2/CIL、`REQ_FUA` | `df -i`、`lsof +L1`、`xfs_info` |
| 第 2 章 · 脏页回写风暴与 `O_DIRECT` | 大内存节点为何周期性全机卡死几十秒？ | `dirty_ratio`、`dirty_bytes`、`O_DIRECT` | `/proc/vmstat`、`sar -B` |
| 第 3 章 · 异步 I/O 与 `io_uring` | `libaio` 何时假异步？`io_uring` 如何安全启用？ | SQ/CQ 双环、`SQPOLL`、seccomp 策略 | `strace -c`、`bpftool` |
| 第 4 章 · `blk-mq` 与 NVMe FTL/WAF | `%util=100%` 算满吗？读 `p999` 为何升到 `80 ms`？ | `ctx`/`hctx`、`kyber`、FTL GC、WAF/DWPD | `iostat -xz`、`biolatency`、`nvme` |
| 第 5–6 章 · 事故复盘与 Runbook | 如何 5 分钟切分内核排队与盘内物理毛刺？ | 三起典型故障复盘、12 条排障检查表 | `biosnoop`、`fstrim`、SMART |

## 第 1 章 · VFS 四大对象、文件系统并发架构与 `fsync` 持久化屏障

不论底层挂载本地 `ext4`、`XFS` 还是容器 `OverlayFS`（见 [SYS-12](./12-overlayfs-oci-cri.md)），系统调用进入内核后的第一站均为虚拟文件系统（VFS）层 [[1]](https://docs.kernel.org/filesystems/vfs.html)。理清 VFS 四大内存对象的引用生命周期，是拆解假满盘、句柄泄漏与元数据锁争用的前提。

### 1.1 VFS 四大核心对象：`super_block`、`inode`、`dentry` 与 `file`

VFS 通过函数指针表实现多态，依靠四个核心结构体协同工作 [[1]](https://docs.kernel.org/filesystems/vfs.html)：

1. **`struct super_block`（超级块）**：描述整个挂载实例，维护块大小（常为 `4 KiB`）、空闲块统计、日志句柄及挂载选项。一旦底层返回致命元数据 I/O 错误，超级块按 `errors=remount-ro` 策略将挂载点置为只读以防扩大损坏。
2. **`struct inode`（索引节点）**：标识唯一文件或目录实体（不含文件名），记录权限 `i_mode`、大小 `i_size`、数据块 Extent 树根、磁盘硬链接数 `i_nlink` 与内存活跃引用计数 `i_count`。其 `i_mapping` 指向 `struct address_space`，用 XArray 索引该文件驻留内存的全部 Page Cache 页帧 [[1]](https://docs.kernel.org/filesystems/vfs.html)。
3. **`struct dentry`（目录项缓存，dcache）**：将路径各层名字解析映射到 `inode`。VFS 借助 RCU 无锁哈希表缓存热路径 `dentry`（含记录目标不存在的 Negative dentry），将路径查找压至纳秒级 [[1]](https://docs.kernel.org/filesystems/vfs.html)；但若异常任务高频 `stat` 海量随机不存在路径，Negative dentry 会迅速撑爆 Slab 内存（`slabtop -o` 可查，见 [SYS-03](./03-virtual-memory-oom.md)）。
4. **`struct file`（打开文件实例）**：代表进程打开会话，由 `files_struct->fd_array[fd]` 索引，保存打开标志（`O_APPEND`、`O_DIRECT`）与读写偏移 `f_pos`。不同进程独立 `open` 同一文件会产生独立 `struct file` 但共享同一 `dentry`/`inode`；`fork` 或 `dup2` 则共享同一 `struct file` 并递增 `f_count`。

### 1.2 磁盘还剩 `60%` 却报 `No space left on device`：两类典型死穴

线上报 `ENOSPC` 但 `df -h` 显示 `Use%` 仅 `40%`（或 `df` 满盘而 `du` 极小），根源集中在两类 `inode` 机制：

- **死穴一：ext4 静态 `inode` 表耗尽（`df -i` 达 `100%`）**。`mkfs.ext4` 默认按 `inode_ratio = 16384`（每 `16 KiB` 容量分配 `1` 个 `inode`）静态划定块组 `inode` 表，格式化后无法再改这个比例，扩容分区也只会按同一比例增加 `inode` [[23]](https://man7.org/linux/man-pages/man5/mke2fs.conf.5.html) [[24]](https://man7.org/linux/man-pages/man8/mke2fs.8.html)。`500 GiB` 分区约有 `32,768,000` 个 `inode`；若堆积三千多万个 `2 KiB` 小文件，每个文件仍独占一个 `4 KiB` 块，数据块约占 `25%`，`inode` 位图却已耗尽，`ext4_new_inode()` 直接返回 `-ENOSPC`。
- **死穴二：幽灵未释放大文件（`i_nlink == 0` 但 `i_count > 0`）**。当 `df -h` 报 `Use% = 100%` 而根目录 `du -sh /*` 仅占 `30%` 时，往往是运维直接 `rm` 了正在被进程写入的 `80 GiB` 日志。`unlink()` 仅移除目录项并将 `i_nlink` 减为 `0`；VFS 释放数据块要求 `i_nlink == 0` 且 `i_count == 0` 同时成立 [[1]](https://docs.kernel.org/filesystems/vfs.html)。只要进程未 `close(fd)`，`du` 遍历目录树已不可见，但 `super_block` 块空间丝毫未释放且仍在随 `write(fd)` 增长。

现场定位与免重启回收空间只需三条命令：

```bash
# 1. 块容量与 inode 容量成对核查
$ df -hT /data && df -i /data
Filesystem     Type  Size  Used Avail Use% Mounted on
/dev/nvme0n1p1 ext4  500G  195G  280G  41% /data
Filesystem       Inodes    IUsed   IFree IUse% Mounted on
/dev/nvme0n1p1 32768000 32768000       0  100% /data

# 2. 秒级抓出硬链接数为 0 的已删除打开句柄
$ lsof +L1 /var/log
COMMAND    PID USER   FD   TYPE DEVICE    SIZE/OFF NLINK    NODE NAME
java     28419  app    4w   REG  259,2 85899345920     0 1049281 /var/log/app/server.log (deleted)

# 3. 不杀有状态进程，经 procfs 触发 ftruncate 原地释放 80 GiB 空间（适用于 O_APPEND 句柄）
$ : > /proc/28419/fd/4
```

此外，大容量非系统 `ext4` 数据盘可通过 `tune2fs -m 1` 将默认给 `root` 预留的 `5%` 块空间调至 `1%`。

### 1.3 ext4 vs XFS：为什么高并发 NVMe 数据盘普遍倒向 XFS？

`ext4` 依靠块组与 Extent 连续区映射（单条记录覆盖 `128 MiB`）足以胜任中小规模负载 [[2]](https://docs.kernel.org/filesystems/ext4/index.html)；但在数十万 IOPS 的多核 NVMe 数据盘上，数据库与消息队列普遍选型 XFS，分水岭在于元数据并发域与内存延迟日志 [[3]](https://docs.kernel.org/filesystems/xfs/xfs-delayed-logging-design.html)：

![高并发 NVMe 场景下，XFS 并行分配组扩展性优于 ext4](assets/04-vfs-block-nvme/fig-02.svg)

1. **并行分配组（AG）vs 单 JBD2 日志线程**：XFS 将块设备切分为多个自治的 Allocation Group（`mkfs.xfs` 按容量自动确定：单盘 `4 TiB` 以下默认 `4` 个，更大的盘按单个 AG 不超过 `1 TiB` 切分，较新的 xfsprogs 在 SSD 上还会按 CPU 数增加；`xfs_info` 可查 `agcount`）[[25]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)，每个 AG 拥有独立的空闲空间双 B+ 树与 `inode` B+ 树，多核并发建文件与块分配可跨 AG 并行推进；而 `ext4` 默认由单个全局 `jbd2` 线程串行提交整盘日志事务，高并发元数据修改易在全局日志锁上排队。
2. **延迟日志（Delayed Logging / CIL）**：XFS 将高频修改的元数据逻辑差异缓存在内存提交项列表（CIL）中合并去重，仅在检查点或 `fsync` 时批量顺序写盘，日志写带宽开销远低于传统物理块日志 [[3]](https://docs.kernel.org/filesystems/xfs/xfs-delayed-logging-design.html)。
3. **动态 `inode` 与碎片化边界**：XFS 按 `64` 个 `inode` 一簇（连续 `32 KiB`）动态分配 B+ 树并默认开启 `inode64` 全盘寻址，免除了静态预留烦恼。但若磁盘长期逼近 `99%` 满载导致重度碎片化、凑不出连续 `32 KiB` 空闲区分配新簇，XFS 仍会报 `ENOSPC`；且牢记 XFS 主要靠 `xfs_growfs` 在线扩容，缩容只实现了收缩最后一个 AG 的有限能力，不能当作常规手段。

### 1.4 `fsync`、`fdatasync` 与设备写缓存屏障（`REQ_PREFLUSH | REQ_FUA`）

默认缓冲 `write()` 把 `4 KiB` 拷入内核 Page Cache 标脏即在亚微秒内返回，断电即丢 [[7]](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai)。数据库 WAL 与共识日志调用 `fsync()` 时，除刷出内核脏页外，还必须穿透 SSD 板载 DRAM 易失写缓存（Volatile Write Cache） [[4]](https://docs.kernel.org/block/writeback_cache_control.html)：

![一次带元数据变更的 fsync 往往触发两次落盘与缓存冲刷](assets/04-vfs-block-nvme/fig-03.svg)

对于改变文件长度 `i_size` 的追加写，一次 `fsync(fd)` 在 Ordered 模式下须走完两步硬落盘 [[4]](https://docs.kernel.org/block/writeback_cache_control.html) [[7]](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai)：
1. **第 1 步（下刷数据块）**：将文件脏数据页组装为 `bio` 写入闪存数据区（保证数据先于元数据落盘，防止崩溃后暴露旧块残留数据）。
2. **第 2 步（刷日志并下发硬件屏障）**：日志线程将更新后的 `i_size` 与 Extent 事务打包，携带 `REQ_PREFLUSH | REQ_FUA` 标志下发 [[4]](https://docs.kernel.org/block/writeback_cache_control.html)——`REQ_PREFLUSH` 触发 NVMe `Flush` 排空此前易失 DRAM 缓存中的全部数据页，`REQ_FUA` 强制本次日志块直写非易失介质后才发 MSI-X 中断唤醒 `D` 状态业务线程（返回 `0`）。

由此导出三条生产铁律：
- **预分配定长文件 + `fdatasync()` 砍半落盘往返**：先预分配固定大小的 WAL 循环文件并整段写零一遍（只调 `fallocate()` 得到的是未写入 extent，首次覆写时仍要改块映射并提交日志），之后覆写再调 `fdatasync(fd)`，因 `i_size` 与块映射未变，可省去文件系统元数据日志刷盘，单次提交只剩数据写入加一次缓存冲刷。
- **甄别掉电保护电容（PLP）**：无 PLP 电容的消费级 SSD 在 `Flush` 下必须等待真实 NAND 编程，延迟劣化 `10–50` 倍；具备钽电容/超级电容的企业级 NVMe 盘将板载 DRAM 纳入掉电安全域，微秒级即可确认屏障。
- **严禁裸挂 `nobarrier`**：ext4 在无后备电容介质上设 `-o nobarrier`（即 `barrier=0`）会关掉日志提交的写屏障，易失写缓存下日志顺序失去保证，宿主机掉电可能导致日志事务丢失与文件系统损坏 [[29]](https://docs.kernel.org/admin-guide/ext4.html)；XFS 自 Linux `4.19` 起已移除该挂载选项 [[30]](https://docs.kernel.org/admin-guide/xfs.html)。

## 第 2 章 · Page Cache 脏页回写风暴与 Direct I/O（`O_DIRECT`）边界

通用业务默认走缓冲 I/O（Buffered I/O）：内核将空闲物理内存征用为 Page Cache 吸收随机读写并合并异步落盘 [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。但这套按内存百分比设定的水线诞生于小内存年代，搬到 `256 GiB`–`1 TiB` 服务器上极易触发周期性全机冻结。

### 2.1 两道脏页水线与无 I/O 脏页节流（`balance_dirty_pages`）

用户态涂脏内存的速度（单核 `10–20 GB/s`）远快于磁盘回写带宽（`1–3 GB/s`）。为防止脏页塞满物理内存拖垮页面回收（见 [SYS-03](./03-virtual-memory-oom.md)），内核通过每设备 `flush` 回写线程与两道水线控制水位 [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html) [[6]](https://lwn.net/Articles/456904/)：

1. **后台唤醒线（`dirty_background_ratio` / `dirty_background_bytes`）**：默认 `vm.dirty_background_ratio = 10`（可用可回收内存的 `10%`）。低于此线且脏页驻留未超 `vm.dirty_expire_centisecs`（默认 `3000` 即 `30 s`）时，`flush` 线程休眠，业务享受纯内存写速；越线后 `flush` 线程后台异步刷盘，前台不阻塞。
2. **同步阻塞墙（`dirty_ratio` / `dirty_bytes`）**：默认 `vm.dirty_ratio = 20`（可用可回收内存的 `20%`）。当写入过猛使脏页逼近并触碰 `20%` 红线时，所有调用缓冲 `write()` 的线程在 `balance_dirty_pages()` 内被强制休眠节流 [[6]](https://lwn.net/Articles/456904/)。Linux 3.2+ 采用 No-I/O Dirty Throttling，统一由后台 `flush` 线程顺序刷盘，而在 `balance_dirty_pages()` 中按磁盘实测回写速率计算 `io_schedule_timeout` 挂起写线程——一旦积压出数十 GiB 脏页洪峰，前台感知到的就是数十秒停顿。

### 2.2 `256 GiB` 节点的回写风暴复算：`51.20 GiB` 脏页墙为何冻结 `34.95 s`？

对一台 `256 GiB` 可用内存、持续刷盘净带宽 `1500 MiB/s` 的节点，代入默认 `10% / 20%` 水线复算 [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：

```bash
$ python3 tools/arith.py dirty 256 10 20 1500
bg wakeup 25.60 GiB, sync wall 51.20 GiB, drain 34.95 s
```

设可用可回收内存为 $`M_{\text{avail}}`$，后台与同步比例为 $`r_{\text{bg}}`$、$`r_{\text{sync}}`$，净刷盘带宽为 $`B_{\text{flush}}`$：

$$W_{\text{bg}} = M_{\text{avail}} \times r_{\text{bg}} = 256\text{ GiB} \times 10\% = 25.60\text{ GiB}, \qquad W_{\text{wall}} = M_{\text{avail}} \times r_{\text{sync}} = 256\text{ GiB} \times 20\% = 51.20\text{ GiB}$$

$$T_{\text{drain}} = \frac{W_{\text{wall}} \times 1024\text{ MiB/GiB}}{B_{\text{flush}}} = \frac{51.20 \times 1024\text{ MiB}}{1500\text{ MiB/s}} \approx 34.95\text{ s}$$

还原突发大流量写入的时间轴（对应下图红线）：
- **`0 s`–`10 s`（蓄水期）**：第 `5 s` 积压 `15.0 GiB` 脏页，直至第 `10 s` 达 `25.60 GiB` 才刚唤醒后台刷盘，前 10 秒磁盘完全闲置。
- **`10 s`–`20 s`（冲顶期）**：写入快于刷盘，第 `15 s` 升至 `38.40 GiB`，第 `20 s` 撞上 `51.20 GiB` 同步阻塞墙。
- **`20 s`–`55 s`（冻结排空期）**：同盘所有在线写日志与 Checkpoint 均被堵在回写长队后；按 `1500 MiB/s` 全速排空，第 `30 s` 剩 `36.55 GiB`、第 `45 s` 剩 `14.58 GiB`，按恒定 `1500 MiB/s` 推算需 `34.95 s`（至 `55 s`）才归零；这是写入完全停住时的排空上限，实际内核按回写带宽给写线程限速，单次暂停不超过 `200 ms` [[6]](https://lwn.net/Articles/456904/) [[22]](https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c)。

![256 GiB 节点沿用默认脏页比例会触发 34.95 s 冻结](assets/04-vfs-block-nvme/fig-04.svg)

大内存节点（`>= 64 GiB`）必须废除与内存容量挂钩的百分比参数，改设与磁盘亚秒级吞吐匹配的字节硬上限（写入 `*_bytes` 会自动清零 `*_ratio`）[[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：

```bash
$ grep -E 'nr_dirty|nr_writeback$' /proc/vmstat
nr_dirty 13421772
nr_writeback 82940

# 256 MiB 立即唤醒后台平缓刷盘，1.00 GiB 封顶（排空上限仅 0.68 s）
$ sysctl -w vm.dirty_background_bytes=268435456
$ sysctl -w vm.dirty_bytes=1073741824
```

如图绿线所示，改设 `256 MiB / 1.00 GiB` 后，脏页在 `5 s`–`20 s` 始终受控于 `0.50`、`0.85`、`1.00`、`1.00 GiB`，写停后经 `0.80`、`0.25 GiB` 秒级排空。

### 2.3 Page Cache 与 Direct I/O（`O_DIRECT`）的选型边界

| 评估维度 | 缓冲 I/O（Page Cache 默认路径） | 直接 I/O（`O_DIRECT` 旁路路径） |
|---|---|---|
| 内存与拷贝 | 用户缓冲 ↔ Page Cache ↔ DMA，存在双重缓存与 `memcpy` | 用户对齐内存由 NVMe DMA 直传，零页缓存占用 |
| 预读与写合并 | 内核自动 `readahead` 并合并零碎写 | 应用自管块大小、写合并与缓存淘汰策略 |
| 脏页与回收干扰 | 受全局 `dirty_ratio` 与文件页回收牵连 | 不产生内核脏页，免疫 `balance_dirty_pages()` |
| 对齐硬约束 | 任意字节偏移与长度 | 内存首地址、文件偏移、读写长度均须按逻辑扇区（`512 B`/`4 KiB`）对齐（`statx` 可查 `STATX_DIOALIGN`），否则报 `-EINVAL` |
| 适用场景 | Kafka（`sendfile` 零拷贝）、常规日志、构建编译 | 自带 Buffer Pool 的存储引擎（InnoDB、ScyllaDB） |

选型准则：自带百 GiB 缓冲池的数据库必开 `O_DIRECT` 消除双层缓存与刷脏抖动；无自建缓冲池的服务切忌盲开 `O_DIRECT` 发送细碎 I/O。注意：`O_DIRECT` 仅旁路内核缓存，未配 `O_DSYNC`/`REQ_FUA` 或 `fdatasync()` 时仍不保证断电持久化 [[4]](https://docs.kernel.org/block/writeback_cache_control.html)。

## 第 3 章 · 异步 I/O 演进：从 POSIX AIO、`libaio` 到 `io_uring` 共享双环

面对单盘百万 IOPS 的 NVMe，同步 `pread()` 每发一单睡眠百微秒仅能跑约 `10,000 IOPS`；堆数百线程又会被上下文切换吃空 CPU（见 [SYS-02](./02-process-scheduler.md) 与 [SYS-05](./05-syscall-lock-ebpf.md)）。然而在 `2019` 年前，Linux 异步文件 I/O 长期存在严重短板 [[8]](https://www.scylladb.com/2016/02/09/qualifying-filesystems/) [[9]](https://kernel.dk/io_uring.pdf)。

### 3.1 POSIX AIO 与经典 `libaio` 的三大结构性缺陷

1. **glibc POSIX AIO（`aio_read`）**：纯用户态隐藏线程池调用阻塞 `pread()` 模拟，高并发下锁与切换开销反而劣化。
2. **Linux 原生 `libaio`（`io_submit` / `io_getevents`）** [[8]](https://www.scylladb.com/2016/02/09/qualifying-filesystems/) [[9]](https://kernel.dk/io_uring.pdf)：
   - **缓冲文件 100% 退化为同步阻塞**：仅支持 `O_DIRECT`；对 Page Cache 文件调 `io_submit` 会直接在系统调用内同步等读盘完成。
   - **元数据与队列满仍阻塞调用线程**：即便开了 `O_DIRECT`，遇到 XFS/ext4 新块分配、Extent 读取或块层 `nr_requests` 耗尽，`io_submit` 仍会原地休眠卡死 Reactor 事件循环。
   - **系统调用与拷贝税重**：每次提交需拷贝 `64 + 8 B`、每次完成拷贝 `32 B`，每个 I/O 至少走提交与等待两次系统调用 [[9]](https://kernel.dk/io_uring.pdf)。

### 3.2 `io_uring` 共享双环：零拷贝、`io-wq` 与 `SQPOLL`

Jens Axboe 于 `2019` 年（Linux `5.1`）引入 `io_uring` [[9]](https://kernel.dk/io_uring.pdf)，通过 `mmap` 在用户态与内核态之间共享提交环（SQ）和完成环（CQ）：

![io_uring 靠用户与内核共享双环消除系统调用拷贝](assets/04-vfs-block-nvme/fig-05.svg)

- **双环零拷贝收发**：用户线程填好 `64 B` SQE 数组（如攒满 `32` 单）推进 `SQ tail`，仅调 `1` 次 `io_uring_enter` 即可批量提交并收割；硬件中断完成后内核将 `16 B` CQE 写入共享 `CQ` 环，用户态直接读内存判 `CQ head != CQ tail` 收割结果，全程 `0` 次系统调用。
- **缓冲与裸 I/O 全异步**：对缓冲文件先试非阻塞热读取，未命中或需等锁时自动转交内核轻量 `io-wq` 线程池异步完成，绝不卡死提交线程 [[9]](https://kernel.dk/io_uring.pdf)。
- **预注册与 `SQPOLL`**：`IORING_REGISTER_BUFFERS` 一次性锁定 DMA 物理页省去重复 Pin 开销；`IORING_SETUP_SQPOLL` 启动内核轮询线程自动取单，实现收发全程 `0` 系统调用（活跃期独占 `1` 核 CPU，仅用于极低延迟专有存储引擎）。

### 3.3 多租户安全现实：`io_uring` 漏洞面与 seccomp 护栏

`io_uring` 跨子系统的复杂异步引用管理曾带来密集的 Use-After-Free 提权风险。Google 安全团队 `2023` 年披露 [[10]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)：kCTF VRP 收到的 `42` 份 Linux 内核漏洞利用提交里，过去一年有 `60%` 利用了 `io_uring`，Google 随即在 ChromeOS 和生产服务器上禁用它，Android 用 seccomp-bpf 让应用无法调用；内核 `6.6` 另行合入 `kernel.io_uring_disabled` 开关（`0` 开放、`1` 仅特权进程或 `io_uring_group` 组成员可新建、`2` 全局禁用）[[21]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)；Docker `25.0`、containerd `2.0` 起的默认 `seccomp` 配置也不再放行 `io_uring` 系列系统调用 [[26]](https://github.com/moby/moby/blob/v25.0.0/profiles/seccomp/default.json) [[27]](https://github.com/containerd/containerd/blob/v2.0.0/contrib/seccomp/seccomp_default.go)（见 [SYS-13](./13-sandbox-microvm.md)）。生产准则：不可信多租户集群设 `kernel.io_uring_disabled=2`；专有存储池须升级至最新 `6.6 LTS+` 补丁并按白名单下发 `seccompProfile`。

## 第 4 章 · 块层多队列（`blk-mq`）、`iostat` 陷阱与 NVMe 物理尾延迟

请求跨过文件系统 LBA 映射后，封装为 `struct bio` 进入通用块层（`10–100 μs`），最终经 PCIe 抵达 NVMe 与闪存介质（`100 μs–80 ms`，两段时延均为本文示意量级）[[12]](https://docs.kernel.org/block/blk-mq.html)。

### 4.1 `blk-mq` 双层多队列与 NVMe `64K` 硬件环

早期单队列块层共享全局 `queue_lock` 自旋锁，Bjørling 与 Axboe 在 `2013` 年 SYSTOR 论文中测得 [[11]](https://dl.acm.org/doi/10.1145/2485732.2485740)：在 4 路、8 路服务器上，请求队列锁争用与缓存行弹跳把单队列块层吞吐压到约 `12.5` 万 IOPS，无论用多少核提交都过不了 `100` 万 IOPS（见 [SYS-01](./01-cpu-cache-hw.md)）。现代内核 `blk-mq` 双层队列与 NVM Express Base Specification `2.0` 硬件环直接对齐 [[12]](https://docs.kernel.org/block/blk-mq.html) [[16]](https://nvmexpress.org/specifications/)：

1. **每核软件队列（`ctx`）**：每颗 CPU 独占本地 `ctx` 完成 `bio` 合并攒单，零跨核锁争用。
2. **硬件派发队列（`hctx`）**：NVMe 支持最高 `64K`（`65,535`）对提交/完成队列，每队列深度最高 `64K` [[16]](https://nvmexpress.org/specifications/)。驱动通常按 CPU 核数 `1:1` 映射 `hctx` 与 MSI-X 中断：`CPU k` 更新 SQ 尾指针敲 PCIe Doorbell，NVMe 控制器 DMA 取走命令并落盘后回写 `CQ[k]` 触发本核中断，全链路同核闭环。

### 4.2 I/O 调度器选型与混部 `iocost`

通过 `/sys/block/nvme0n1/queue/scheduler` 可切换 `blk-mq` 调度器（Linux `6.6` 四类对照见下表）[[12]](https://docs.kernel.org/block/blk-mq.html) [[13]](https://docs.kernel.org/block/kyber-iosched.html)：

![NVMe 首选 none 或 kyber，切忌沿用重锁调度器](assets/04-vfs-block-nvme/fig-06.svg)

- **`none`**：`ctx` 直通 `hctx` 零重排锁，独占本地 NVMe 数据库首选。
- **`kyber`**：按读、同步写、其他（含异步写）分域维护令牌，任一域 `p90` 延迟超目标（默认读 `2 ms`、同步写 `10 ms`）即判定拥塞，按各域 `p99` 收紧延迟仍达标的域，适合读写混合 NVMe [[13]](https://docs.kernel.org/block/kyber-iosched.html)。
- **`mq-deadline` / `bfq`**：`mq-deadline` 防写饿死（默认 `5000 ms`）含全局锁；`bfq` 每请求在单锁下的处理时间约 `1.9 μs`（`mq-deadline` 约 `0.7 μs`），官方文档给出的单 CPU 吞吐上限在 `80`–`400 KIOPS` 之间 [[28]](https://docs.kernel.org/block/bfq-iosched.html)，高 IOPS NVMe 上开销明显，更适合 HDD 或低速盘。
- **混部 `none + cgroups v2 iocost`**：基于线性硬件代价模型，当在线组读延迟越界时自动压低全盘发放率 `vrate` 节流离线任务，盘闲时跑满带宽 [[14]](https://docs.kernel.org/admin-guide/cgroup-v2.html)（见 [SYS-11](./11-cgroups-v2-psi.md)）。

### 4.3 利特尔法则与 `iostat %util` 的双向失真陷阱

块层吞吐 $`\text{IOPS}`$、平均在途队列深度 $`\text{QD}`$（`aqu-sz`）与平均时延 $`L`$（`await`）服从利特尔法则：

$$\text{QD} = \text{IOPS} \times L \Longleftrightarrow L = \frac{\text{QD}}{\text{IOPS}}, \qquad \text{BW}_{\text{MiB/s}} = \frac{\text{IOPS} \times S_{\text{KiB}}}{1024}$$

核算 `QD = 32`、`4 KiB` 随机读、`250,000 IOPS` 的 NVMe 盘：

```bash
$ python3 tools/arith.py iops 250000 4 32
throughput 976.6 MiB/s (1024.0 MB/s), mean latency 128.0 us
```

十进制吞吐为 `1024.0 MB/s`，操作系统二进制吞吐为 `976.6 MiB/s`，均值时延 `128.0 μs`。而 `iostat` 的 `%util` 仅统计采样期内「在途请求 `in_flight > 0` 的时间占比」[[15]](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)，在多通道 NVMe 上严重失真：
- **假饱和（`%util = 100%` 实则极闲）**：单线程 `QD = 1` 串行发 `100 μs` 读请求（`10,000 IOPS`），每刻均有 `1` 单在途故 `%util = 100%`，但 `800k IOPS` 的 16 通道 NVMe 实际仅用了 `1.25%` 能力。
- **假清闲（`%util = 50%` 实则微突发拥塞）**：前 `500 ms` 空闲、后 `500 ms` 涌入 `QD = 256` 塞爆队列使 `await` 升至 `15 ms`，秒级 `%util` 却仅显示 `50%`。

线上必须联合 `iostat` 的 `aqu-sz`、`r_await`/`w_await` 与 eBPF `biolatency` 分位数直方图判读：

```bash
$ iostat -xz 1 nvme0n1
Device  r/s     rkB/s  rrqm/s %rrqm r_await rareq-sz   w/s     wkB/s  w_await wareq-sz aqu-sz %util
nvme0n1 185000 740000    0.0   0.0    0.14     4.00  65000   260000     0.09     4.00  32.00  99.8

$ biolatency -d nvme0n1 5 1
     usecs               : count     distribution
        64 -> 127        : 842190   |****************************************|
       128 -> 255        : 391042   |******************                      |
     16384 -> 32767      : 148      |                                        |
     32768 -> 65535      : 39       |                                        |
```

### 4.4 NAND 异地更新、FTL 垃圾回收（GC）与写放大（WAF）寿命算术

NAND 闪存按页（`4 KiB`/`16 KiB`）写入，却必须按擦除块（数 MiB）花 `2–5 ms` 整块擦除，且不可原地覆写 [[18]](https://dl.acm.org/doi/10.1145/1534530.1534544)。SSD 主控 FTL 维护逻辑到物理地址的 `L2P` 映射：

![NAND 异地更新触发后台 GC，把微秒级读请求拖成毫秒毛刺](assets/04-vfs-block-nvme/fig-07.svg)

每次 `4 KiB` 覆写（稳态 `QD=32` 均值 `128.0 μs`）写入新页并将旧页标 `Invalid`；当空闲块跌破阈值触发 FTL GC，主控须先读出旧块残留有效页搬移至新块（造成 `WAF > 1`），再耗费 `2–5 ms` 整块擦除。前台读若撞上正在搬移或擦除的同一 NAND Die 通道就得排队；Hao 等人在 4,000 余块 SSD 的现场数据中看到个别慢化达 `2–4` 个数量级，并引述 GC 可把延迟放大约 `100` 倍 [[17]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/hao)，本文据此把读 `p999` 示意为 `20–80 ms`。

由此定义写放大系数 `WAF` 与等效每日整盘写次数 `DWPD` [[18]](https://dl.acm.org/doi/10.1145/1534530.1534544)：

$$\text{WAF} = \frac{W_{\text{NAND}}}{W_{\text{host}}} \ge 1.0, \qquad \text{DWPD}_{\text{eff}} = \frac{W_{\text{host}} \times \text{WAF}}{C_{\text{drive}}}, \qquad T_{\text{life}} = \frac{\text{DWPD}_{\text{rated}}}{\text{DWPD}_{\text{eff}}} \times 5.0\text{ 年}$$

对主机日写 `12 TB/day`、标称 `3.84 TB`（`1.0 DWPD`，`5.0` 年质保）的企业盘，若未开 `fstrim` 致 `WAF = 2.5`：

```bash
$ python3 tools/arith.py waf 12 2.5 3.84 1.0
NAND 30.00 TB/day, effective 7.81 DWPD, lifetime 0.64 years
```

- `WAF = 2.5` 时 NAND 实写 `30.00 TB/day`（等效 `7.81 DWPD`），寿命仅 `0.64 年`（不足 `8` 个月）即磨穿锁死只读。若小块双写恶化至 `WAF = 4.0`，NAND 日写 `48.00 TB/day`（`12.50 DWPD`），仅撑 `0.40 年`。
- 即使优化到纯顺序写 `WAF = 1.0`（NAND 日写 `12.00 TB/day`，`3.13 DWPD`）或开启 `fstrim` 达 `WAF = 1.25`（NAND 日写 `15.00 TB/day`，`3.91 DWPD`），在 `1.0 DWPD` 盘上寿命也仅有 `1.60 年` 与 `1.28 年`；单靠换 `3.84 TB`（`3.0 DWPD`）盘但放任 `WAF = 2.5`，寿命仍只有 `1.92 年`。
- 唯有换用 `7.68 TB`（`3.0 DWPD`）盘并借定期 `fstrim` 将 `WAF` 压至 `1.25`（等效 `1.95 DWPD`），寿命才达 `7.68 年` 跑赢 `5` 年折旧线：

![WAF 升至 2.5 会把 3.84 TB 盘磨穿寿命压到 0.64 年](assets/04-vfs-block-nvme/fig-08.svg)

治理三板斧：启用每周 `systemctl enable --now fstrim.timer`（避免早期同步 `-o discard` 阻塞前台 `unlink`）；保持分区使用率 `<= 80%`（留足 `20%` OP 周转池）[[18]](https://dl.acm.org/doi/10.1145/1534530.1534544)；常态巡检 `nvme smart-log` 的 `percentage_used`。

## 第 5 章 · 三起典型存储与文件系统故障

### 5.1 【示意】事故一：`512 GiB` 数据库主机沿用默认 `dirty_ratio` 每 `15` 分钟冻结 `40 s`

现象：核心库从 `64 GiB` 迁至 `512 GiB` 主机（RAID10 SSD 刷盘上限 `2.0 GB/s`，未开 `O_DIRECT`）[[19]](https://lwn.net/Articles/682582/)，次日每 `15` 分钟 TPS 从 `35,000` 跌零持续 `35–45 s`，`load average` 破百。
定位：冻结期上百个线程处于 `D` 状态卡在 `balance_dirty_pages`；核查发现沿用默认 `10% / 20%` 水线，攒满近 `50 GiB` 才异步刷盘，撞上 Checkpoint 瞬间顶满 `100 GiB` 同步阻塞墙。
根治：在线设 `vm.dirty_background_bytes=268435456`、`vm.dirty_bytes=1073741824`（`256 MiB / 1.00 GiB`），维护窗口切换 `innodb_flush_method = O_DIRECT`，毛刺彻底清零。

### 5.2 【示意】事故二：漏开 `fstrim` 叠加 FTL GC 致 KV 集群读 `p999` 上升近 `40` 倍

现象：基于 `3.84 TB` NVMe 的 LSM-Tree 集群运行四个月后，晚高峰读 `p999` 从 `2 ms` 升至 `75 ms`，而 `iostat` 均值 `r_await` 仅 `0.45 ms` [[17]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/hao)。
定位：`biolatency` 显示盘内响应出现 `25–80 ms` 次峰；该盘曾压测写满 `96%` 后删表至 `52%`，但未开 `fstrim.timer`，FTL 仍视全盘 `100%` LBA 为有效页，持续触发重度 Foreground GC（四个月 `percentage_used` 耗掉 `48%`，`WAF = 3.4`）。
根治：低峰期分段执行 `fstrim -v /data` 并启用 `fstrim.timer`，调度器切为 `kyber`，读 `p999` 回落至 `1.8 ms`，日磨损降 `62%`。

### 5.3 【示意】事故三：`logrotate` 漏配重开信号，幽灵日志打满根分区瘫痪管控面

现象：某管控节点 `50 GiB` 根分区报 `Use% = 100%` 导致本地套接字瘫痪，但 `du -xhd1 /` 合计仅 `12 GiB`。
定位：`lsof +L1 /` 抓获异常守护进程持续向已被 `logrotate` 删除的旧日志 `fd 2` 刷错（漏配 `SIGHUP` 或 `copytruncate` [[20]](https://man7.org/linux/man-pages/man8/logrotate.8.html)），`(deleted)` 幽灵文件占死 `38 GiB`。
根治：执行 `: > /proc/<PID>/fd/2` 秒级回收 `38 GiB`；日志目录强制独立挂载 XFS 分区，遗留服务统一接入 `journald` 或配齐 `copytruncate` + `maxsize`。

## 第 6 章 · Runbook：文件系统异常与块存储尾延迟排障清单

遇到 `ENOSPC`、只读降级、`D` 状态上升或存储尾延迟毛刺时，按以下四路分支自顶向下逐条核查：

![存储异常与尾延迟按空间、脏页、块层、闪存四路收敛](assets/04-vfs-block-nvme/fig-09.svg)

- [ ] **1. 核查只读降级与内核介质报错**：运行 `findmnt -no TARGET,OPTIONS /data` 与 `dmesg -T | grep -E 'I/O error|EXT4-fs error|XFS.*shut down|nvme.*timeout'`。阈值：无异常 `ro` 且硬件超时/介质错为 `0`。动作：出现元数据损坏或 `nvme timeout` 立即摘流换盘，禁在线强跑 `fsck -y`。
- [ ] **2. 双查块容量与静态 `inode` 水位**：运行 `df -hT /data && df -i /data`。阈值：`Use%` 与 `IUse%` 均 `< 85%`（达 `100%` 必报 `ENOSPC`）。动作：`ext4` 若 `IUse% = 100%` 则清理零碎小文件目录，长期迁至 XFS（`inode64`）。
- [ ] **3. 释放已删未关幽灵句柄**：当 `df` 与 `du -xhd1` 差值 `> 5 GiB` 时运行 `lsof +L1 /data`。阈值：`(deleted)` 残留总和 `< 1 GiB`。动作：发 `SIGHUP` 重开日志，或执行 `: > /proc/<PID>/fd/<FD>` 免重启截断释放空间。
- [ ] **4. 锁定大内存节点脏页字节硬上限**：运行 `grep -E 'nr_dirty|nr_writeback' /proc/vmstat` 与 `sysctl vm.dirty_background_bytes vm.dirty_bytes`。阈值：`>= 64 GiB` 节点禁留 `10% / 20%` 默认比例，`balance_dirty_pages` 阻塞进程数为 `0`。动作：设 `vm.dirty_background_bytes=268435456`（`256 MiB`）、`dirty_bytes=1073741824`（`1 GiB`）。
- [ ] **5. 校验数据库 `O_DIRECT` 与 WAL 屏障**：运行 `lsof -p <PID> +fg` 与 `mount | grep nobarrier`。阈值：自管缓冲池引擎须带 `O_DIRECT`，严禁挂载 `nobarrier`。动作：开启 `O_DIRECT` 并用预分配且写零过的定长 WAL + `fdatasync()` 减半落盘往返。
- [ ] **6. 审计异步 I/O 阻塞点与 `io_uring` 护栏**：短采样 `strace -c -p <PID>` 并查 `sysctl kernel.io_uring_disabled`。阈值：Reactor 线程无 `io_submit` 同步阻塞；多租户宿主机 `io_uring_disabled == 2`，专有池内核 `>= 6.6 LTS` 最新补丁。动作：修正缓冲文件误调 `libaio` 路径，按租户分级下发 `seccompProfile`。
- [ ] **7. 用 `iostat -xz 1` 查队列深度与均值时延**：采样 5 秒观察 `aqu-sz`、`r_await`、`w_await`。阈值：本地 NVMe `4 KiB` 随机读稳态 `r_await < 0.5 ms`；`%util = 100%` 但 `aqu-sz <= 2` 属应用串行瓶颈，`aqu-sz > 64` 且 `await > 5 ms` 属队列拥塞。动作：串行改异步批处理，拥塞转第 8–11 步。
- [ ] **8. 用 `biolatency` / `biosnoop` 切分排队与盘内毛刺**：运行 `biolatency -d nvme0n1 -m 5 3` 与 `biosnoop -Q`。阈值：NVMe 读 `p99 < 2 ms`、`p999 < 10 ms`（冲至 `20–80 ms` 判为长尾异常）。动作：内核排队久查调度器与限流，盘内久查并发写与 FTL GC。
- [ ] **9. 校准 `blk-mq` I/O 调度器**：检查 `cat /sys/block/nvme*/queue/scheduler`。阈值：高速 NVMe 严禁停留在 `[bfq]` 或 `[mq-deadline]`。动作：独占高 IOPS 盘切 `none`，读写混合保读 `p99` 盘切 `kyber`。
- [ ] **10. 核查 `cgroups v2` I/O 限流与 PSI**：检查 `io.max`、`io.cost.qos` 与 `io.pressure`。阈值：在线容器 `io.pressure` 的 `full avg10 < 2.0%`。动作：解除过低的静态 `wbps` 限额，混部节点启用 `iocost` 动态调控 `vrate`。
- [ ] **11. 落实 `fstrim.timer` 与 `20%` 预留空间**：运行 `systemctl status fstrim.timer` 与 `df -h`。阈值：`fstrim.timer` 激活且分区使用率 `<= 80%`（留足 `20%` OP）。动作：开启定时 TRIM，低谷分段执行 `fstrim -v /data` 并扩容高水位盘。
- [ ] **12. 巡检 NVMe SMART 寿命与 WAF**：运行 `nvme smart-log /dev/nvme0`。阈值：`critical_warning == 0`、`media_errors == 0`、`percentage_used < 80%`。动作：用 `python3 tools/arith.py waf` 复算剩余年限，`percentage_used >= 80%` 或电容告警立即预防性换盘。

## 延伸阅读

- 📎 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：线程在 `fsync` 与 `balance_dirty_pages` 中进入 `D` 状态推高 `load average` 的调度器机理。
- 📎 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：Page Cache 与匿名页在 MGLRU 下的回收博弈及 `dentry`/`inode` Slab 膨胀排查。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：NVMe 跨 NUMA Socket 访问远端内存与 IOMMU 映射的带宽折损。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：cgroups v2 跨内存与块层的联合异步脏页回写归属及 `iocost` 模型。
- 📎 [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：`OverlayFS` 在 `copy-up`、负向 `dentry` 查找与 `inode` 消耗上的容器特性。
- 📎 [SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md) 与 [SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md)：多盘 NVMe RAID0 与绕过 CPU 页缓存直通显存的 GPUDirect Storage（GDS）。

## 参考文献

[1] Linux Kernel Organization. Overview of the Linux Virtual File System (Documentation/filesystems/vfs.rst) (2024) [https://docs.kernel.org/filesystems/vfs.html](https://docs.kernel.org/filesystems/vfs.html)

[2] Linux Kernel Organization. ext4 Data Structures and Algorithms (Documentation/filesystems/ext4/index.rst) (2024) [https://docs.kernel.org/filesystems/ext4/index.html](https://docs.kernel.org/filesystems/ext4/index.html)

[3] Dave Chinner & Linux Kernel Organization. XFS Logging Design (Documentation/filesystems/xfs/xfs-delayed-logging-design.rst) (2024) [https://docs.kernel.org/filesystems/xfs/xfs-delayed-logging-design.html](https://docs.kernel.org/filesystems/xfs/xfs-delayed-logging-design.html)

[4] Linux Kernel Organization. Explicit volatile write back cache control (Documentation/block/writeback_cache_control.rst) (2024) [https://docs.kernel.org/block/writeback_cache_control.html](https://docs.kernel.org/block/writeback_cache_control.html)

[5] Linux Kernel Organization. Documentation for /proc/sys/vm/ (dirty_background_ratio, dirty_ratio, dirty_bytes) (2024) [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[6] Jonathan Corbet. No-I/O dirty throttling (LWN.net, 2011) [https://lwn.net/Articles/456904/](https://lwn.net/Articles/456904/)

[7] Thanumalayan Sankaranarayana Pillai et al. All File Systems Are Not Created Equal: On the Complexity of Crafting Crash-Consistent Applications (USENIX OSDI, 2014) [https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai)

[8] Avi Kivity. Qualifying Filesystems for Seastar and ScyllaDB (ScyllaDB Blog, 2016) [https://www.scylladb.com/2016/02/09/qualifying-filesystems/](https://www.scylladb.com/2016/02/09/qualifying-filesystems/)

[9] Jens Axboe. Efficient IO with io_uring (Linux Kernel Whitepaper, 2019) [https://kernel.dk/io_uring.pdf](https://kernel.dk/io_uring.pdf)

[10] Tamás Koczka. Learnings from kCTF VRP's 42 Linux kernel exploits submissions (Google Security Blog, 2023) [https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)

[11] Matias Bjørling, Jens Axboe, David Nellans & Philippe Bonnet. Linux Block IO: Introducing Multi-queue SSD Access on Multi-core Systems (ACM SYSTOR, 2013) [https://dl.acm.org/doi/10.1145/2485732.2485740](https://dl.acm.org/doi/10.1145/2485732.2485740)

[12] Linux Kernel Organization. Multi-Queue Block IO Queueing Mechanism (blk-mq) (2024) [https://docs.kernel.org/block/blk-mq.html](https://docs.kernel.org/block/blk-mq.html)

[13] Linux Kernel Organization. Kyber I/O scheduler tunables (Documentation/block/kyber-iosched.rst) (2024) [https://docs.kernel.org/block/kyber-iosched.html](https://docs.kernel.org/block/kyber-iosched.html)

[14] Linux Kernel Organization. Control Group v2 — IO Interface and iocost Controller (2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[15] Brendan Gregg. Systems Performance: Enterprise and the Cloud, 2nd Edition (Addison-Wesley, 2020) [https://www.brendangregg.com/systems-performance-2nd-edition-book.html](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)

[16] NVM Express Consortium. NVM Express Base Specification, Revision 2.0 (2021) [https://nvmexpress.org/specifications/](https://nvmexpress.org/specifications/)

[17] Mingzhe Hao, Gokul Soundararajan, Deepak Kenchammana-Hosekote, Andrew A. Chien & Haryadi S. Gunawi. The Tail at Store: A Revelation from Millions of Hours of Disk and SSD Deployments (USENIX FAST, 2016) [https://www.usenix.org/conference/fast16/technical-sessions/presentation/hao](https://www.usenix.org/conference/fast16/technical-sessions/presentation/hao)

[18] Xiao-Yu Hu, Evangelos Eleftheriou, Robert Haas, Ilias Iliadis & Roman Pletka. Write Amplification Analysis in Flash-Based Solid State Drives (ACM SYSTOR, 2009) [https://dl.acm.org/doi/10.1145/1534530.1534544](https://dl.acm.org/doi/10.1145/1534530.1534544)

[19] Jonathan Corbet. Toward less-annoying background writeback (LWN.net, 2016) [https://lwn.net/Articles/682582/](https://lwn.net/Articles/682582/)

[20] logrotate(8) — Linux manual page (copytruncate, postrotate) [https://man7.org/linux/man-pages/man8/logrotate.8.html](https://man7.org/linux/man-pages/man8/logrotate.8.html)

[21] Linux Kernel Organization. Documentation for /proc/sys/kernel/ (io_uring_disabled) [https://docs.kernel.org/admin-guide/sysctl/kernel.html](https://docs.kernel.org/admin-guide/sysctl/kernel.html)

[22] Linux kernel source v6.6. mm/page-writeback.c (dirty_background_ratio, vm_dirty_ratio, MAX_PAUSE) [https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c](https://github.com/torvalds/linux/blob/v6.6/mm/page-writeback.c)

[23] mke2fs.conf(5) — Linux manual page (inode_ratio) [https://man7.org/linux/man-pages/man5/mke2fs.conf.5.html](https://man7.org/linux/man-pages/man5/mke2fs.conf.5.html)

[24] mke2fs(8) — Linux manual page (-i bytes-per-inode) [https://man7.org/linux/man-pages/man8/mke2fs.8.html](https://man7.org/linux/man-pages/man8/mke2fs.8.html)

[25] mkfs.xfs(8) — Linux manual page (agcount) [https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)

[26] Moby Project. Default seccomp profile, v25.0.0 (profiles/seccomp/default.json) [https://github.com/moby/moby/blob/v25.0.0/profiles/seccomp/default.json](https://github.com/moby/moby/blob/v25.0.0/profiles/seccomp/default.json)

[27] containerd. Default seccomp profile, v2.0.0 (contrib/seccomp/seccomp_default.go) [https://github.com/containerd/containerd/blob/v2.0.0/contrib/seccomp/seccomp_default.go](https://github.com/containerd/containerd/blob/v2.0.0/contrib/seccomp/seccomp_default.go)

[28] Linux Kernel Organization. BFQ (Budget Fair Queueing) (Documentation/block/bfq-iosched.rst) [https://docs.kernel.org/block/bfq-iosched.html](https://docs.kernel.org/block/bfq-iosched.html)

[29] Linux Kernel Organization. ext4 General Information (Documentation/admin-guide/ext4.rst) [https://docs.kernel.org/admin-guide/ext4.html](https://docs.kernel.org/admin-guide/ext4.html)

[30] Linux Kernel Organization. The SGI XFS Filesystem (Documentation/admin-guide/xfs.rst) [https://docs.kernel.org/admin-guide/xfs.html](https://docs.kernel.org/admin-guide/xfs.html)

---

上一篇：[SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md) · [目录](./README.md) · 下一篇：[SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)
