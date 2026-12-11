# SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露

> **一句话**：Linux 内核里从来不存在名为「容器」的一等实体，容器只是共享同一宿主机内核、挂着一组 `nsproxy` 局部命名表指针的普通进程——这解释了为何 `2` 核容器读 `/proc/cpuinfo` 会看到 `64` 核并开满线程自陷 `96.88 ms` 节流停顿、为何 `Dockerfile` 写一行 Shell 格式 `CMD` 会令滚动发布硬卡 `30 s` 且攒满 `32768` 个僵尸拖垮整机 `fork()`、为何错误的 `MS_SHARED` 挂载传播仅经 `16` 轮自绑定就能衍生 `65,536` 条挂载项锁死节点 `kubelet`，以及为何进程死光后残留句柄仍能让 `4000` 个 Dying Namespace 吃掉 `9.77 GiB` 内核内存。
>
> 🎯 **这篇文档解决什么问题**：从硬件虚拟化（`SYS-07`～`SYS-08`）切入云原生集群时，最危险的误区是把容器当成「轻量级虚拟机」。虚拟机拥有独立的 Guest Kernel、PID 分配器与 VFS 挂载树；容器进程则与宿主机 `sshd`、`kubelet` 挤在同一个内核空间里，共用同一套 `pid_max` 位图、同一把 VFS `namespace_sem` 全局读写锁和同一个 Slab/Percpu 分配池。脱离内核 `nsproxy` 指针、信号特权与引用计数视角，线上便会频发「零 OOM 记录却报退出码 `135`（`Bus error`）崩溃」、「每次发版爆大批 `502`」、「内存充足却报 `fork` 或 `mount` 失败」等事故。本篇深入 Linux 八大 Namespace 源码机制与生产边界，打通从视图欺骗、`PID 1` 生死坑、共享子树传播风暴到名字空间泄露与逃逸加固的全链路。
>
> 使用方式：第 1 章剖析八大 Namespace 全景、`nsproxy` 指针、`clone/unshare/setns` 及未虚拟化 `/proc` 视图引发的线程风暴；第 2 章拆解多层 `NSpid` 树与容器 `PID 1` 的信号屏蔽、僵尸收割机制；第 3 章对比 `chroot` 与 `pivot_root`，推导共享子树挂载传播指数风暴；第 4 章深入 User Namespace（含 `idmapped mounts`）、IPC `/dev/shm` `64 MiB` 坑点与 Dying Namespace 泄露；第 5 章复盘三起故障与 `CVE-2019-5736` 逃逸链路。线上排障可直接跳至第 6 章执行 12 项量化 Runbook。文中公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **容器是「裁剪后的内核名字查找视图」，`/proc/cpuinfo`、`/proc/meminfo`、`/proc/loadavg` 与 `dmesg` 默认直通宿主机全局状态**。内核通过 `task_struct->nsproxy` 聚合局部命名空间 [[1]](https://lwn.net/Articles/531114/) [[2]](https://man7.org/linux/man-pages/man7/namespaces.7.html)，但传统 `procfs` 全局文件并未绑定 cgroup 配额。在 `64` 核、`256 GiB` 宿主机上运行 `2` 核容器时，旧版 JVM 或 `Go 1.25` 之前未引 `automaxprocs` 的 Go 运行时会按 `64` 核拉起 `43` 个 GC 线程或 `64` 个调度器 `P`，在 `100 ms` 周期内烧 `3.12 ms` 即耗尽配额，剩余 `96.88 ms` 全员停顿 [[5]](https://bugs.openjdk.org/browse/JDK-8146115) [[6]](https://github.com/uber-go/automaxprocs)。
- **每个 PID Namespace 的 `PID 1` 默认带 `SIGNAL_UNKILLABLE` 护盾，既吞掉未捕获的 `SIGTERM`，又承担全空间孤儿僵尸收割义务**。内核 `sig_task_ignored()` 规定：凡 `PID 1` 未显式通过 `sigaction()` 注册处理函数的信号都会静默丢弃 [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)。Shell 格式 `CMD java ...` 会使 `/bin/sh` 占据 `PID 1`，令滚动发布硬等 `30 s` 后遭宿主机 `SIGKILL` 强杀；若业务派生子进程却不调用 `waitpid()`，残留 `Z` 态僵尸将跨容器耗尽宿主机全局 `pid_max`（传统默认 `32768`），须引入 `tini` / `dumb-init` 或开启 Pod 共享进程空间 [[10]](https://github.com/krallin/tini) [[11]](https://github.com/Yelp/dumb-init) [[12]](https://kubernetes.io/docs/tasks/configure-pod-container/share-process-namespace/)。
- **宿主机 `MS_SHARED` 挂载点遭遇异常自绑定或失控的 `Bidirectional` 传播时，挂载表呈 $`2^k`$ 指数爆炸并拖死节点 PLEG**。`systemd` 默认将挂载点重挂为 `MS_SHARED` [[22]](https://man7.org/linux/man-pages/man7/mount_namespaces.7.html)；若开启 `Bidirectional` 传播的存储插件 [[20]](https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation) 在共享目录上异常循环自绑定，仅 `16` 轮即从 `1` 条膨胀至 `65,536` 条（超 `6.5 万`项），第 `17` 轮撞上单空间 `fs.mount-max = 100000` 硬上限返回 `-ENOSPC`，数万行 `/proc/1/mountinfo` 扫描（估算可达数百毫秒至秒级）引发 `namespace_sem` 锁争用与 `NodeNotReady`。
- **未开 User Namespace 时容器 `uid 0` 即宿主机真 `root`，而 IPC `/dev/shm` 默认 `64 MiB` 是无 OOM 崩溃（退出码 `135`）的主因**。`CLONE_NEWUSER` 配合 Linux `5.12+` 的 `idmapped mounts` 可在免递归 `chown` 的前提下将容器 `uid 0` 映射至宿主机非特权 UID（如 `100000+`），阻断 `CVE-2019-5736` 类覆写宿主机二进制逃逸 [[17]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/127-user-namespaces) [[18]](https://docs.kernel.org/filesystems/idmappings.html) [[19]](https://www.openwall.com/lists/oss-security/2019/02/11/2)；PyTorch `DataLoader` 或 Chromium 写满默认 `64 MiB` 的 `/dev/shm` 时，会在缺页路径收到 `SIGBUS`（退出码 `135`）暴毙且零 OOM 日志。
- **容器进程清空不等于 Namespace 销毁，未关闭的 `/proc/<pid>/ns/*` 句柄与残留挂载会制造 Dying Namespace 内存泄露**。名字空间随 `ns_common.count` 归零才释放；探针漏关 `fd` 或 CNI 残留 `/var/run/netns/*` 挂载会让单空间平均 `2.5 MiB` 的 `net_namespace` Slab 与 Percpu 槽位常驻，`4000` 个残留实例即占用 `9.77 GiB` 内核内存并触发 `ENOMEM`。

围绕全书四个核心维度：隔离与护栏剖析八大 Namespace 可见性边界、`pivot_root` 与 User Namespace 权限降级；执行与调度揭示 `/proc/cpuinfo` 失真引发的线程风暴与 `PID 1` 信号阻塞；地址与容量量化 `/dev/shm` `64 MiB` 缺页 `SIGBUS`、僵尸 `task_struct` 槽位及 Dying Namespace 对 Slab/Percpu 池的蚕食；持久化与吞吐拆解共享子树传播风暴对容器启停吞吐的冲击。容器网络数据面（`veth`、网桥与 CNI）见兄弟书稿 [`SRE-Network` NET-14](https://zyaochen.github.io/sre-network/14-container-cni/)，本篇聚焦宿主机内核对象生命周期与泄露治理。

![容器共享同一宿主机内核，八大名字空间仅裁剪进程可见视图](assets/10-linux-namespaces/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内核机制与结构体 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 八大空间与 `/proc` 视图 | 为何 `2` 核容器会拉起 `64` 核线程池自陷节流？ | `nsproxy`、`nsfs`、`clone/unshare/setns`、LXCFS | `lsns`、`nsenter`、`readlink /proc/pid/ns/*` |
| 第 2 章 · PID 树与 `PID 1` 双坑 | 为何停机总卡 `30 s`？为何僵尸能瘫痪宿主机 `sshd`？ | 多层 `upid`、`SIGNAL_UNKILLABLE`、`child_reaper` | `grep NSpid /proc/pid/status`、`ps -eo stat` |
| 第 3 章 · 挂载空间与传播风暴 | 为何宿主机 `mountinfo` 升到数万行拖垮 `kubelet`？ | `pivot_root`、`MS_SHARED/SLAVE`、`namespace_sem` | `wc -l /proc/1/mountinfo`、`findmnt -o +PROPAGATION` |
| 第 4 章 · User、IPC 与空间泄露 | 为何零 OOM 却报退出码 `135`？空壳空间怎样吃光内存？ | `user_namespace`、`idmapped mounts`、`/dev/shm`、`ns_common` | `df -h /dev/shm`、`lsof`、`slabtop` |
| 第 5–6 章 · 故障复盘与 Runbook | 遭遇逃逸、僵尸满池或 `mountinfo` 卡死如何十分钟止血？ | `CVE-2019-5736` 防护 + 四路决策树 + 12 项清单 | `lsns` + `nsenter` + `umount -l` |

## 第 1 章 · Linux 八大 Namespace 全景、`nsproxy` 内核指针与 `/proc` 视图泄露

翻遍整棵 Linux 内核源码树，找不到任何一个名为 `struct container` 的结构体。OCI 运行时（`runc` 或 `crun`）创建容器时，在内核侧只组合了三项机制：用 Namespace 裁剪进程可见的名字表，用 cgroups（见 `SYS-11`）约束物理资源配额，再用 seccomp / Capabilities / LSM（见 `SYS-13`）收敛系统调用面 [[15]](https://github.com/opencontainers/runtime-spec)。

### 1.1 `task_struct -> nsproxy` 指针结构与八大 Namespace 演进全景

自 2002 年 Linux `2.4.19` 引入 Mount Namespace 起，至 2020 年 Linux `5.6` 合入 Time Namespace，内核逐步拼齐了现代容器依赖的 8 类（八大）Namespace [[1]](https://lwn.net/Articles/531114/) [[2]](https://man7.org/linux/man-pages/man7/namespaces.7.html) [[3]](https://man7.org/linux/man-pages/man7/time_namespaces.7.html)。在 `include/linux/nsproxy.h` 中，每个线程的 `struct task_struct` 通过二级指针 `nsproxy` 共享视图（仅 `user_namespace` 直接挂在安全凭证 `task_struct->cred->user_ns` 下）：

```c
/* Linux 6.x: include/linux/nsproxy.h (核心字段) */
struct nsproxy {
    refcount_t count;                          /* 共享同一组视图的任务引用计数 */
    struct uts_namespace *uts_ns;              /* nodename 与 domainname */
    struct ipc_namespace *ipc_ns;              /* POSIX mqueue / shm 与 SysV IPC */
    struct mnt_namespace *mnt_ns;              /* VFS 挂载点树视图 */
    struct pid_namespace *pid_ns_for_children; /* 子进程归属的 PID 空间 */
    struct net           *net_ns;              /* 网卡、路由、连接跟踪、socket */
    struct time_namespace *time_ns;            /* CLOCK_MONOTONIC / BOOTTIME 偏移 */
    struct time_namespace *time_ns_for_children;
    struct cgroup_namespace *cgroup_ns;        /* /proc/self/cgroup 相对根路径 */
};
```

注意结构体中的 `pid_ns_for_children` 与 `time_ns_for_children`：调用 `unshare(CLONE_NEWPID)` 或 `setns()` 切入新 PID 空间时，当前进程自身的 PID 保持不变（避免用户态 `getpid()` 缓存与线程库错乱），唯有后续 `fork()` 的子进程才会落入新空间并成为其中的 `PID 1` [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)。`time` Namespace（Linux `5.6+`）通过每空间偏移量隔离 `CLOCK_MONOTONIC` 与 `CLOCK_BOOTTIME`，解决了容器热迁移（CRIU）恢复后的单调时钟跳变及测试时钟偏移需求，但墙钟 `CLOCK_REALTIME` 仍与宿主机全局同步 [[3]](https://man7.org/linux/man-pages/man7/time_namespaces.7.html)。

![Linux 八大 Namespace 演进版本、隔离视图与宿主机漏出风险](assets/10-linux-namespaces/fig-02.svg)

如上图所示，八大空间仅隔离局部查找表，底层内核对象依然全局共享：`uts` 隔离主机名，但 `uname -r` 仍返回宿主机内核版本；`cgroup` Namespace（Linux `4.6`）仅将 `/proc/self/cgroup` 重写为相对根路径，并不承担配额限制；`net`（Linux `2.6.29`）虽隔离协议栈，但每个实例都在宿主机 Slab 与 Percpu 池中消耗物理内存。

### 1.2 三大系统调用（`clone` / `unshare` / `setns`）与 `nsfs` 伪文件句柄

内核围绕 `nsproxy` 提供三个系统调用，并配合 `nsfs`（Linux `3.19+` 名字空间伪文件系统）完成生命周期管理 [[1]](https://lwn.net/Articles/531114/) [[2]](https://man7.org/linux/man-pages/man7/namespaces.7.html)：

1. **`clone()` / `clone3()`**：容器冷启动主入口，`runc` 传入组合标志（`CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWNET ...`）一步创建子进程与新 `nsproxy`。
2. **`unshare(flags)`**：不创建新进程，直接将调用线程从原共享 `nsproxy` 中剥离并换上新名字空间。
3. **`setns(int fd, int nstype)`**：容器 `exec` 与线上排障的核心接口。每个进程在 `/proc/<pid>/ns/*` 下暴露指向 `nsfs` 的句柄（括号内十进制数为全局唯一 inode 号）；打开该文件获得 `fd` 后调用 `setns()`，即可将当前线程切入目标容器空间。

线上排障精简版 Distroless 容器时，应遵循「只切目标空间、复用宿主机可信二进制」原则 [[4]](https://man7.org/linux/man-pages/man1/nsenter.1.html)：

```bash
# 对比宿主机 PID 1 与容器进程 (宿主机 PID 28450) 的 nsfs inode
$ ls -l /proc/1/ns/{mnt,pid,net,user} /proc/28450/ns/{mnt,pid,net,user}
... /proc/1/ns/mnt      -> 'mnt:[4026531840]'
... /proc/1/ns/user     -> 'user:[4026531837]'
... /proc/28450/ns/mnt  -> 'mnt:[4026533210]'
... /proc/28450/ns/net  -> 'net:[4026533288]'
... /proc/28450/ns/pid  -> 'pid:[4026533214]'
... /proc/28450/ns/user -> 'user:[4026531837]'
# 解读：mnt/net/pid inode 已隔离，但 user inode 仍与宿主机相同 (未开 User Namespace)

# 仅切入容器网络空间 (-n) 调用宿主机 ss/tcpdump；切勿对不可信容器盲目加 -m 防恶意 libc.so 劫持！
$ nsenter -t 28450 -n ss -tanp
$ nsenter -t 28450 -n tcpdump -i eth0 -nn -c 20 port 8080
```

### 1.3 未虚拟化的 `/proc` 全局视图坑点与 `64` 核线程风暴算术

尽管容器挂载了独立的 `/proc`，但内核 `fs/proc/` 中仅 `/proc/<pid>/` 绑定了 `pid_namespace`；而 `/proc/cpuinfo`、`/proc/meminfo`、`/proc/loadavg`、`/proc/uptime` 直接读取内核全局 `cpu_online_mask`、`totalram_pages()` 与 `avenrun[]`，完全无视调用者所属的 cgroup 限额。同理，若宿主机 `sysctl kernel.dmesg_restrict = 0`，普通容器敲 `dmesg` 即可读取整机内核日志与地址。

在 `64` 核、`256 GiB` 宿主机上部署限额 `2` 核（CFS `quota = 200 ms, period = 100 ms`）、`4 GiB` 的容器时，视图与配额的错位会直接触发线程风暴 [[5]](https://bugs.openjdk.org/browse/JDK-8146115) [[6]](https://github.com/uber-go/automaxprocs)：

- **旧版 JVM 误判**：`JDK 8u191` / `JDK 10` 前（或显式关闭 `-XX:+UseContainerSupport`）读取宿主机 `64` 核与 `256 GiB`（`8u131` 仅引入实验性堆内存参数 `-XX:+UseCGroupMemoryLimitForHeap`，不含 CPU 配额感知），默认最大堆按 `1/4` 设为 `64 GiB` 导致快速内存溢出；ParallelGC 线程数按 $`8 + \lfloor (64 - 8) \times 5 / 8 \rfloor = 43`$ 拉起 `43` 个回收线程。
- **Go 运行时误判**：`Go 1.25` 之前未引入 `automaxprocs` 的 Go 服务通过 `sched_getaffinity()` 读到全部 `64` 个在线核，将 `GOMAXPROCS` 设为 `64`（`Go 1.25+` 起运行时默认按 cgroup CPU 带宽上限收敛 `GOMAXPROCS`）。

用 `tools/arith.py` 复算 `2` 核配额（`200 ms / 100 ms`）容器在不同并发活跃线程数下的 CFS 节流停顿（带宽控制器源码详见 `SYS-11`）：

```bash
$ python3 tools/arith.py cfs 200 100 64
effective 2.00 cores, burn 3.12 ms, throttle stall 96.88 ms

$ python3 tools/arith.py cfs 200 100 43
effective 2.00 cores, burn 4.65 ms, throttle stall 95.35 ms

$ python3 tools/arith.py cfs 200 100 2
effective 2.00 cores, burn 100.00 ms, throttle stall 0.00 ms
```

`64` 个线程齐跑仅需 $`200 / 64 = 3.125\text{ ms}`$（`3.12 ms`）便烧光整个 `100 ms` 周期的配额，容器随即被内核强行冻结 `96.88 ms`；`43` 个 GC 线程并发回收同样烧 `4.65 ms` 后停顿 `95.35 ms`，令 `p99` 尾延迟凭空多出近百毫秒毛刺。

生产治理分两条路线：一是语言运行时原生感知 cgroup（主流标准），`JDK 11` / `JDK17+` 默认启用 `-XX:+UseContainerSupport` [[5]](https://bugs.openjdk.org/browse/JDK-8146115)，Go 升级至 `Go 1.25+`（原生感知 cgroup CPU 带宽上限）或在旧版本接入 `go.uber.org/automaxprocs` 按 `quota / period` 自动修正 `GOMAXPROCS` [[6]](https://github.com/uber-go/automaxprocs)；二是对写死读 `/proc` 的传统 C++/脚本负载挂载 LXCFS [[7]](https://github.com/lxc/lxcfs)，通过 FUSE 将 `/var/lib/lxcfs/proc/*` 绑定遮蔽进容器，但须严防 `lxcfs` 守护进程崩溃导致存量容器读 `/proc/meminfo` 报 `Transport endpoint is not connected`（`ENOTCONN`）。

## 第 2 章 · PID Namespace 嵌套树与容器 PID 1 的两大生死坑

忽视 PID Namespace 与容器 `PID 1` 的内核特权语义，轻则令每次滚动发布触发整批请求断连，重则耗尽宿主机全局 PID 池导致整机瘫痪。

### 2.1 多层 `struct pid`、`NSpid` 双重身份与命名空间级连清场

PID Namespace 支持最多 `32` 层树状嵌套 [[8]](https://lwn.net/Articles/531419/) [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)。宿主机根空间 `init_pid_ns` 为第 `0` 层，容器空间为第 `1` 层。内核在 `include/linux/pid.h` 中用变长尾数组 `numbers[]` 记录同一线程在各祖先层的全部 PID：

```c
/* Linux 6.x: include/linux/pid.h */
struct upid {
    int nr;                     /* 在 ns->level 层的局部 PID */
    struct pid_namespace *ns;
};
struct pid {
    refcount_t count;
    unsigned int level;         /* 所属最深层 PID Namespace 深度 */
    struct upid numbers[];      /* 长度 level + 1：numbers[0] 为宿主机全局 PID */
};
```

在宿主机直接读取 `/proc/<host_pid>/status` 的 `NSpid` 字段，即可免进容器完成宿主机与容器内 PID 的双向映射：

```bash
$ grep -E '^Name:|^Pid:|^PPid:|^NSpid:' /proc/28450/status
Name:   tini
Pid:    28450
PPid:   28412
NSpid:  28450   1
# 第 1 列 28450 为宿主机全局 PID，第 2 列 1 说明该进程正是该容器内的 PID 1
```

内核 `zap_pid_ns_processes()` 规定：一旦某 PID Namespace 的 `PID 1` 终止，内核立即向该空间内所有尚存进程广播 `SIGKILL`，并封禁该空间后续一切 `fork()` 调用 [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)。

### 2.2 生死坑一：`SIGNAL_UNKILLABLE` 信号护盾与滚动发布 `30 s` 硬强杀

线上常遇怪象：服务代码已实现 `SIGTERM` 优雅停机钩子，但在 Kubernetes 滚动发布时，Pod 总会卡满 `terminationGracePeriodSeconds`（默认 `30 s`）才消失，伴随网关刷出一批 `502` 错误。根源在于内核 `PID 1` 信号免疫规则与 `Dockerfile` Shell 启动格式的叠加。

为防止误杀 `init`，内核在初始化任意 PID Namespace 首进程时都会置位 `SIGNAL_UNKILLABLE`，并在 `kernel/signal.c` 的 `sig_task_ignored()` 中执行两条硬规则 [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)：

1. **本空间内发出的信号**：只要 `PID 1` 保持默认 `SIG_DFL`（未调用 `sigaction()` 显式注册处理函数），即便在容器内敲 `kill -9 1` 也一律被内核直接丢弃。
2. **父空间（宿主机 `kubelet`）发出的信号**：未注册处理函数的 `SIGTERM` / `SIGINT` 照样被静默吞掉；唯有来自祖先空间的 `SIGKILL` 与 `SIGSTOP` 能穿透护盾强杀容器 `PID 1`。

```dockerfile
# 错误写法（Shell 格式）：实际运行 ["/bin/sh", "-c", "java -jar /app/order.jar"]，/bin/sh 霸占 PID 1
CMD java -jar /app/order.jar

# 正确写法（Exec 数组格式 + tini 守护）：tini 任 PID 1 转发信号并收割僵尸
ENTRYPOINT ["/opt/tini", "--"]
CMD ["java", "-jar", "/app/order.jar"]
```

![Shell 格式启动令 PID 1 吞掉 SIGTERM，滚动发布硬等 30 s 强杀](assets/10-linux-namespaces/fig-03.svg)

如上图所示，Shell 格式下 `/bin/sh` 占据 `PID 1`，真实业务 `java` 沦为 `PID 7`。`/bin/sh` 既不捕获也不转发 `SIGTERM`，导致 `Kubelet` 发出的停机信号被内核静默丢弃；空等 `30 s` 超时后，`Kubelet` 从宿主机补发 `SIGKILL` 击杀 `PID 1`，触发空间清场强断 `PID 7` 的在途连接而报 `502`。同理，若用 Exec 格式让 Python/C++ 裸程序直接任 `PID 1` 却未显式注册 `SIGTERM` 处理器，停机信号一样会被内核护盾屏蔽。

### 2.3 生死坑二：孤儿进程托孤与僵尸堆积耗尽全局 `pid_max`

当父进程先于子进程退出时，内核 `find_new_reaper()` 会将孤儿进程过继给当前 PID Namespace 的 `child_reaper`——即容器 `PID 1` [[9]](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)。子进程退出进入 `EXIT_ZOMBIE`（`Z` 态）后，虽已释放用户态内存，但仍保留内核 `task_struct` 并同时霸占容器局部 PID 与宿主机 Level `0` 全局 PID 各 `1` 个槽位，直到父进程调用 `waitpid()` 收割。

若容器 `PID 1`（如 `/bin/sh` 或未调 `waitpid` 的业务进程）对托孤而来的孙进程（健康检查脚本、`ffmpeg`、`chromium` 子进程）不闻不问，僵尸便会持续累积。在传统 `sysctl kernel.pid_max = 32768` 的宿主机上（扣除常规系统线程后假设余 `30,000` 个槽位），单容器每分钟仅泄漏 `18` 个僵尸：

$$
T_{\text{exhaust}} = \frac{30000}{18\text{ min}^{-1}} \approx 1666.7\text{ min} \approx 27.8\text{ h}
$$

不到 `28` 小时即可塞满宿主机 `32768` 上限，令整机 `sshd` 与 `kubelet` 报 `-bash: fork: retry: Resource temporarily unavailable`。由于僵尸已死，对其发 `kill -9` 无效；止血手段是在宿主机杀掉收养它的容器 `PID 1`，触发内核 `zap_pid_ns_processes()` 在其退出路径中忽略 `SIGCHLD` 并循环 `kernel_wait4()` 收割空间内全部僵尸，再释放对应 PID 槽位。

### 2.4 容器 `PID 1` 治理的三套生产标准范式

![容器 PID 1 信号转发与僵尸进程收割三套方案选型对比](assets/10-linux-namespaces/fig-04.svg)

1. **`tini` / `dumb-init` 包装（生产通用首选）**：仅数十 `KiB` 的静态二进制占据 `PID 1`，显式注册信号处理器向子进程（`dumb-init` 默认向整个子进程组）透传 `SIGTERM`，并循环执行 `waitpid(-1, &status, WNOHANG)` 自动收割一切孤儿僵尸 [[10]](https://github.com/krallin/tini) [[11]](https://github.com/Yelp/dumb-init)。
2. **Pod 共享进程空间（`shareProcessNamespace: true`）**：同 Pod 所有容器共享由沙箱根容器 `registry.k8s.io/pause:3.9` 创建的 PID Namespace [[12]](https://kubernetes.io/docs/tasks/configure-pod-container/share-process-namespace/)。`pause:3.9` 稳居 `PID 1` 负责收割僵尸，业务首进程变为普通非 `1` PID 直接响应信号；适用于 Sidecar 诊断，但同 Pod 容器间进程互相可见，需留意安全边界。
3. **单进程 Exec 直跑**：仅限绝不派生子进程且已显式捕获 `SIGTERM` 的静态服务，必须配合 `pids.max` 配额兜底。

## 第 3 章 · Mount Namespace、`pivot_root` 与共享子树挂载传播风暴

Mount Namespace（宏名 `CLONE_NEWNS`）牵动着 VFS 复杂的共享子树（Shared Subtrees）状态机与全局锁。线上「磁盘空闲却报 `ENOSPC`」、「节点无高负载却报 `PLEG is not healthy`」，大多源于挂载传播失控。

### 3.1 为什么 `chroot` 极易越狱，而 OCI 运行时必须用 `pivot_root`？

`chroot()` 从未作为安全边界设计 [[21]](https://man7.org/linux/man-pages/man2/chroot.2.html)：它仅修改进程 `fs->root` 指针，既不隔离挂载表也不卸载宿主机根。保有 `CAP_SYS_CHROOT` 的进程只需先 `open(".", O_RDONLY)` 保存当前目录句柄，再对子目录调二次 `chroot("sub")` 将 `fs->root` 移至下方，随后 `fchdir(fd)` 回到新根上方一路 `chdir("..")` 即可直抵宿主机真实 `/` 越狱。

OCI 运行时 `runc` 则在 `CLONE_NEWNS` 空间内采用 `pivot_root` + 懒卸载旧根彻底消除宿主机挂载引用 [[13]](https://man7.org/linux/man-pages/man2/pivot_root.2.html) [[15]](https://github.com/opencontainers/runtime-spec)：

```c
/* runc 容器根切换核心系统调用链 */
mount("", "/", "", MS_SLAVE | MS_REC, NULL);          /* 1. 切断向宿主机的反向挂载传播 */
mount(rootfs, rootfs, "bind", MS_BIND | MS_REC, NULL);/* 2. 自绑定使 new_root 成为独立挂载点 */
int oldroot = open("/", O_DIRECTORY | O_RDONLY);
int newroot = open(rootfs, O_DIRECTORY | O_RDONLY);
fchdir(newroot);
pivot_root(".", ".");                                 /* 3. 原子切换当前空间根挂载点 */
fchdir(oldroot);
mount("", ".", "", MS_SLAVE | MS_REC, NULL);
umount2(".", MNT_DETACH);                             /* 4. 懒卸载彻底摘除宿主机旧根挂载树 */
fchdir(newroot); close(oldroot); close(newroot);
```

经 `pivot_root` 与 `umount2(".", MNT_DETACH)` 后，当前 `mnt_namespace` 内已不存在宿主机根 `vfsmount` 节点，从数据结构层面封死了回退路径。

### 3.2 共享子树（Shared Subtrees）四态传播矩阵与 Peer Group

为兼顾「容器运行期动态感知宿主机 CSI 新挂卷」与「阻止容器内挂载反向污染宿主机」，Linux VFS 定义了四种挂载传播状态 [[14]](https://docs.kernel.org/filesystems/sharedsubtree.html)：

![共享子树四态传播决定挂载边界，双向共享极易反向污染宿主机](assets/10-linux-namespaces/fig-05.svg)

| 内核标志 | `mountinfo` 标记 | K8s `mountPropagation` | 事件传播语义 | 典型适用场景 |
|---|---|---|---|---|
| `MS_SHARED` | `shared:N` | `Bidirectional` | 同对等组（Peer Group `N`）双向全网广播 | 容器化 CSI Node / FUSE 守护进程（高危） |
| `MS_SLAVE` | `master:N` | `HostToContainer` | 单向下游接收主节点事件，内部变动不外传 | OCI 容器根默认态；动态承接宿主机新挂子卷 |
| `MS_PRIVATE` | 无标记 | `None`（默认） | 双向完全隔离，互不传播 | 常规业务 Pod 的安全默认值 [[20]](https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation) |
| `MS_UNBINDABLE` | `unbindable` | 无直接暴露 | 私有且禁止被 `mount --bind` | 阻断递归 `--rbind` 套娃死循环 |

现代 `systemd` 宿主机在初始化时默认执行 `mount(NULL, "/", NULL, MS_REC | MS_SHARED, NULL)` 将 `/` 设为 `shared` [[22]](https://man7.org/linux/man-pages/man7/mount_namespaces.7.html)。通过 `/proc/<pid>/mountinfo` 第 7 列即可核验主从对等组关系：

```bash
$ awk '$5=="/" || $5=="/var/lib/kubelet" {print $1, $5, $7}' /proc/1/mountinfo
29 / shared:1
84 /var/lib/kubelet shared:42
$ awk '$5=="/data" {print $1, $5, $7}' /proc/28450/mountinfo
428 /data master:42   # 单向从属宿主机 shared:42，容器内挂载不会反向污染宿主机
```

### 3.3 挂载传播指数风暴算术与全局 `namespace_sem` 锁卡死推导

一旦违背单向原则，共享子树会在节点上触发两类灾难性挂载膨胀：

1. **`MS_SHARED` 目录异常循环自绑定（$`2^k`$ 指数爆炸）**：若初始化脚本在继承了 `MS_SHARED` 的目录（如 `/mnt/disks`）上未做幂等判断，因探针失败反复执行 `mount --bind /mnt/disks /mnt/disks`，每次新绑定都会广播给对等组现有全部成员，令挂载条目按 $`M_k = M_0 \times 2^k`$ 翻倍，直至撞上单 Mount Namespace 硬上限 `sysctl fs.mount-max = 100000`。
2. **多容器 `Bidirectional` 交叉复制（二次方膨胀）**：若单机 $`N`$ 个开启 `Bidirectional` 传播 [[20]](https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation) 的容器共享同一 `MS_SHARED` 父目录，每容器动态挂载 $`m`$ 个子卷且退出未卸载，对等组跨 `N + 1` 个挂载空间的总挂载项将按 $`M_{\text{total}} = (N + 1)(N \cdot m + 1)`$ 膨胀——当 $`N = 80, m = 10`$ 时，总计达 $`81 \times 801 = 64,881`$ 条 `vfsmount`（较初始 `81` 条父挂载净增 `64,800` 条）。

![MS_SHARED 挂载点循环自绑定 16 次即突破 6.5 万项并逼近上限](assets/10-linux-namespaces/fig-06.svg)

| 自绑定轮次 `k` | `vfsmount` 条目数 | 折算千条 | 单次 `mountinfo` 解析耗时（示意估算） | 宿主机与 Kubelet 现场表现 |
|---|---|---|---|---|
| `0` | `1` | `0.001` | `0.5 ms` | 健康基线（常规节点总计 `300`–`800` 行） |
| `4` | `16` | `0.016` | `1.2 ms` | 对等组静默累积 |
| `8` | `256` | `0.256` | `4.5 ms` | `df` 开始出现大量重复行 |
| `12` | `4,096` | `4.096` | `48 ms` | `cAdvisor` 扫描开销抬升 |
| `14` | `16,384` | `16.384` | `190 ms` | `runc` 克隆挂载树明显变慢 |
| `16` | `65,536` | `65.536` | `780 ms` | 超 `6.5 万`项，PLEG 频繁逼近超时 |
| `17`（失败回滚） | 尝试增至 `131,072` 被拒，维持 `65,536` | `65.536` | 约 `780 ms`（若叠满 `100,000` 约 `1200 ms`） | 触发 `count_mounts()` 原子返回 `-ENOSPC` 并回滚本次挂载；继续累积逼近 `100,000` 将致该空间新挂载全报 `ENOSPC` |

仅 `16` 轮重试即衍生 `65,536` 条挂载，第 `17` 轮尝试增至 `131,072` 条时撞上单空间 `100000`（`100` 千条）硬上限，由内核原子回滚并返回 `-ENOSPC`（`No space left on device`）。同时，每次容器启停 `copy_mnt_ns()` 与 `kubelet` PLEG 并发读取数万行 `/proc/<pid>/mountinfo` 都会争抢内核读写信号量 `namespace_sem` 与 `mount_lock`，按上表量级估算单次扫描停顿可达数百毫秒至秒级（`780`–`1200 ms` 级），容易把 PLEG relist 拖过 `3 min` 死线，导致节点 `NodeNotReady`。

## 第 4 章 · User Namespace、IPC `/dev/shm` `64 MiB` 陷阱与名字空间泄露

除进程与挂载隔离外，生产环境还潜伏着三类高频隐患：容器 `uid 0` 与宿主机 `root` 身份重叠、IPC `/dev/shm` 默认 `64 MiB` 硬限制，以及进程退出后拒不销毁的 Dying Namespace 内存黑洞。

### 4.1 User Namespace（K8s 1.30+）与 `idmapped mounts` 免 `chown` 映射

未启用 User Namespace（`CLONE_NEWUSER`，Linux `3.8`）时，容器内的 `uid 0` 在宿主机内核 `cred->euid` 中就是货真价实的宿主机 `root`（`uid 0`） [[16]](https://lwn.net/Articles/532593/)。OCI 运行时虽默认仅保留 `14` 项基础 Capabilities，但一旦遭遇内核漏洞或运行时句柄泄露（如 `CVE-2019-5736`），攻击者即可凭宿主机 `uid 0` 身份直接覆写系统二进制文件。

User Namespace 从两层切断该风险 [[16]](https://lwn.net/Articles/532593/)：一是通过 `/proc/<pid>/uid_map` 将容器内 `0..65535` 线性映射至宿主机非特权高段 UID（如 Pod A 映射 `100000..165535`，Pod B 映射 `165536..231071`），容器内感知仍为 `root`，但在宿主机 VFS 权限检查前只是普通无权用户；二是内核对涉及全局硬件的操作校验 `capable(CAP_SYS_ADMIN)`（针对根空间 `init_user_ns`），将容器内的特权严格封锁在子空间内。

Kubernetes 之所以直到 `1.30`（默认关闭 Beta）、`1.33`（默认开启 Beta）与 `1.36`（GA，`KEP-127` `spec.hostUsers: false`）才原生普及该特性 [[17]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/127-user-namespaces)，过去卡在镜像层文件属主全为磁盘 `uid 0`——早期无根容器被迫执行递归 `chown -R`，面对数十万小文件会导致分钟级冷启动阻塞与 OverlayFS 整层 Copy-up 写放大。Linux `5.12` 引入的 Idmapped Mounts（`mount_setattr()` `MOUNT_ATTR_IDMAP`）彻底化解了这一瓶颈 [[18]](https://docs.kernel.org/filesystems/idmappings.html)：

```bash
# K8s 1.30+ 开启 spec.hostUsers: false 后核验容器 UID 映射
$ cat /proc/31920/uid_map
         0     165536      65536
# VFS 挂载层通过 MOUNT_ATTR_IDMAP 按需动态换算 inode UID，底层磁盘保持 uid 0 零改动、零递归 chown！
```

### 4.2 IPC Namespace 与 `/dev/shm` 默认 `64 MiB` 触发的 `SIGBUS`（退出码 `135`）惨案

AI 训练推理（`SYS-18`）与浏览器渲染集群常撞上一类无头悬案：容器突然以退出码 `135`（`128 + 7`，即信号 `SIGBUS`，日志打印 `Bus error (core dumped)`）崩溃，而宿主机 `dmesg` 与 cgroup 零 OOM 记录，容器总内存利用率甚至不足三成。

真凶在于 IPC Namespace 绑定的 `/dev/shm` 默认容量上限：Docker 与 `containerd` 默认将容器 `/dev/shm`（内存 `tmpfs`）限制在 `64 MiB`（`size=65536k`，与 OCI 规范示例一致 [[15]](https://github.com/opencontainers/runtime-spec)，需通过 `--shm-size` 或卷挂载显式调大），且 Kubernetes Pod 若未显式覆盖挂载该路径，哪怕申请了 `512 GiB` 内存，`/dev/shm` 依然只有 `64 MiB`。

![并行计算与浏览器负载对 /dev/shm 需求远超默认 64 MiB 红线](assets/10-linux-namespaces/fig-07.svg)

如上图对数坐标对比，除仅需约 `4 MiB` 的无状态微服务外，重型并发负载极易撞穿 `64 MiB` 红线：Headless Chromium 多标签渲染共享帧缓冲常需 `512 MiB`；PostgreSQL 并行查询动态共享内存（DSM）常需 `1024 MiB`；PyTorch `8-Worker` `DataLoader` 跨进程传递 Batch 张量常需 `2048 MiB`；单机 `8` 卡 NCCL 回退共享内存通道时更需 `8192 MiB` 以上。

为何 `/dev/shm` 写满报 `SIGBUS`（`135`）而非系统调用返回 `ENOSPC`？因为 POSIX `shm_open() + ftruncate()` 仅修改 `inode` 逻辑长度而不分配物理页，紧接着 `mmap()` 也顺利返回指针；直到工作线程执行 `memcpy` 写穿第 `64 MiB` 边界触发 CPU 缺页异常进入内核 `shmem_fault()` 时，`tmpfs` 配额耗尽，在无系统调用返回通道的异常上下文中只能返回 `VM_FAULT_SIGBUS`，由内核发送 `SIGBUS` 当场击毙进程。在 Kubernetes 中应通过内存型 `emptyDir` 显式扩容：

```yaml
spec:
  containers:
    - name: pytorch-trainer
      image: pytorch/pytorch:2.4.0-cuda12.4-cudnn9-runtime
      resources:
        limits: { memory: "32Gi" }
      volumeMounts:
        - { name: dshm, mountPath: /dev/shm }
  volumes:
    - name: dshm
      emptyDir:
        medium: Memory    # 挂载 tmpfs 解除 64 MiB 限制；实际占用计入容器 32Gi 内存 WorkingSet！
        sizeLimit: 4Gi
```

### 4.3 进程全退出了内存为何不还？——Dying Namespace 引用计数泄露

高密短生命周期节点（每日滚动调度数万个构建或批处理 Pod）常出现「慢性窒息」：节点空闲物理内存剩余上百 `GiB`，新建容器调 `clone(CLONE_NEWNET)` 却突然报错 `Cannot allocate memory`（`ENOMEM`）。

根源在于内核名字空间按引用计数 `ns_common.count` 销毁，而非按存活进程数销毁：

![进程退出后外部句柄与挂载残留锁死引用计数，造成名字空间泄露](assets/10-linux-namespaces/fig-08.svg)

容器进程退光后，只要存在两类外部引用使 `count > 0`，空间就会沦为常驻内核的 Dying Namespace：一是宿主机监控/安全 Agent 打开 `/proc/<pid>/ns/net` 或 `mnt` 后异常分支漏调 `close(fd)`；二是 CNI 插件在 Pod 销毁超时后遗留 `/var/run/netns/cni-<uuid>` 绑定挂载。

在 `64`–`128` 核服务器上，每个驻留的空壳 Network Namespace（含 `lo` 网卡、FIB 路由表、`nf_conntrack` 与每核无锁 MIB 统计槽）平均占用约 `2.5 MiB` 不可换出的 Slab 与 Percpu 动态内存。若日均销毁 `20,000` 个 Pod 的节点存在 `2%`（每日 `400` 个）泄露，`10` 天累积 `4000` 个残留 Netns 不仅吞掉 $`4000 \times 2.5\text{ MiB} = 10000\text{ MiB} \approx 9.77\text{ GiB}`$ 内核内存，更会率先塞满容量狭小的内核 Percpu 动态分配池，令新建容器与加载 BPF 程序全面报 `-ENOMEM`。三步即可精准定位真凶：

```bash
# 1. 核对内核活跃 net_namespace Slab 对象数 vs 当前有存活进程的 netns 数
$ grep '^net_namespace ' /proc/slabinfo | awk '{print "active_slab:", $2, "total:", $3}'
$ lsns -t net | wc -l

# 2. 清理 CNI 遗留无主绑定挂载 (/var/run/netns/cni-xxx)
$ ip netns list   # 核实对应 Pod 已销毁后执行: ip netns delete cni-xxxxxx

# 3. 扫描 /proc 揪出漏关 nsfs 句柄的宿主机守护进程 PID
$ find /proc/[0-9]*/fd \( -lname 'net:\[*\]' -o -lname 'mnt:\[*\]' -o -lname 'pid:\[*\]' -o -lname 'ipc:\[*\]' -o -lname 'uts:\[*\]' -o -lname 'user:\[*\]' -o -lname 'cgroup:\[*\]' -o -lname 'time:\[*\]' \) 2>/dev/null | cut -d/ -f3 | sort | uniq -c | sort -rn | head -n 3
   3842 4190      # 宿主机 PID 4190 捏着 3842 个已死容器空间 fd 未释放，修复重启立省近 10 GiB！
```

## 第 5 章 · 三起故障复盘

### 5.1 【厂商公告】案例一：`CVE-2019-5736` — `runc` `/proc/self/exe` 句柄穿透覆写宿主机二进制

- **冲击范围**：2019 年披露的 `CVE-2019-5736`（NVD CVSS v3.1 评分 `8.6`，披露邮件自评 `7.2`）影响使用 `runc <= 1.0-rc6` 且未启用 User Namespace 隔离宿主机 `root`、未以 SELinux `container_t` 强制约束的 Docker 与 Kubernetes 集群 [[19]](https://www.openwall.com/lists/oss-security/2019/02/11/2)，攻击者可借一次管理员 `kubectl exec` 或恶意镜像覆写宿主机 `runc` 二进制，在宿主机下次执行 `runc` 时获得 `root` 代码执行权限。
- **逃逸机理**：运维执行 `docker exec` 时，宿主机 `/usr/bin/runc` 派生 `runc init` 调用 `setns()` 切入容器空间。若容器内入口被替换为 `#!/proc/self/exe`（或劫持动态库），内核会在容器空间内重执行 `runc` 自身——此时 `/proc/<runc-pid>/exe` 在 VFS 层直接绑定着宿主机根盘 `/usr/bin/runc` 的真实 inode。容器内恶意进程先只读打开获取 `/proc/self/fd/3`（运行期受 `ETXTBSY` 写保护），随后循环轮询；待 `runc` 退出、内核撤销对可执行文件的 `ETXTBSY` 写保护后，已持有的 `/proc/self/fd/3` 仍指向宿主机 `runc` inode，攻击者即可凭未隔离的 `uid 0` 身份以 `O_WRONLY | O_TRUNC` 打开该句柄并覆写宿主机 `runc` 二进制完成逃逸。
- **根治防线**：`runc` 引入 `memfd_create()` 将自身复制进带 `F_SEAL_WRITE` 密封锁的匿名内存文件后再切入容器 [[19]](https://www.openwall.com/lists/oss-security/2019/02/11/2)；架构侧开启 User Namespace（`hostUsers: false`）将容器 `uid 0` 映射为宿主机非特权 `uid 165536`，配合宿主机 `/usr` 只读挂载，可从权限与文件系统层面阻断此类宿主机二进制覆写路径。

### 5.2 【示意】案例二：无头浏览器容器 Shell 启动漏收僵尸，耗尽 `32768` PID 瘫痪节点

- **故障现场**：某集群一台 `32` 核 `128 GiB` 节点凌晨翻转为 `NotReady`，CPU 仅 `18%`、空闲内存 `92 GiB`，但探针全挂，管理员 `ssh` 登录报 `-bash: fork: retry: Resource temporarily unavailable`。
- **极限止血**：因全局 PID 耗尽导致 `ps`/`ls` 等外部命令均无法 `fork()`，值班工程师在控制台用纯 Bash 内置语法完成勘查与清零：

```bash
$ read pid_max < /proc/sys/kernel/pid_max; echo "$pid_max"
32768
$ z=0; for f in /proc/[0-9]*/stat; do
    read -r pid comm st ppid rest < "$f" 2>/dev/null || continue
    [ "$st" = "Z" ] && { z=$((z + 1)); reaper=$ppid; }
  done; echo "Zombies: $z, Host Reaper PID: $reaper"
Zombies: 30412, Host Reaper PID: 19844
$ builtin kill -9 19844   # 强杀该容器的 sh (PID 1)，内核 zap_pid_ns_processes() 在其退出时收割清空全部 30412 个僵尸
```

- **长效整改**：该截图容器使用 `CMD sh -c "python3 render_worker.py"` 启动，超时强杀 `chromium` 后孙进程过继给容器 `PID 1`（`sh`），以 `18` 个/分钟泄漏僵尸在 `28` 小时内打满 `32768` 上限。团队随后全量接入 `tini`、将宿主机 `kernel.pid_max` 提至 `4194304`，并在 Kubelet 启用 `podPidsLimit: 4096` 硬上限。

### 5.3 【示意】案例三：CSI 插件异常重挂触发 `MS_SHARED` 风暴，`mountinfo` 升至 `82,000` 行拖垮 PLEG

- **故障现场**：存储 DaemonSet 升级后，多台节点连续报 `PLEG is not healthy: pleg was last seen active 3m18s ago` 反复失联，新调度 Pod 卡在创建阶段报 `no space left on device`。
- **根因与整改**：宿主机 `/proc/1/mountinfo` 从正常 `650` 行涨至 `82,000` 行（文本超 `18 MiB`）。该插件开启了 `Bidirectional` 传播 [[20]](https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation)，启动脚本未做 `findmnt` 幂等检查便在 `MS_SHARED` 目录重复自绑定，叠加容器重建未执行懒卸载，导致每次扫描挂载表争抢 `namespace_sem` 耗时超 `900`–`1200 ms` 拖死 PLEG。整改后将普通容器降级为 `HostToContainer`（`MS_SLAVE`），脚本补齐幂等校验与 `umount -l`（`MNT_DETACH`），并上线 `mountinfo > 1000` 行告警。

![容器视图失真、僵尸堆积与名字空间泄露四分支排障决策树](assets/10-linux-namespaces/fig-09.svg)

## 第 6 章 · Runbook：容器 Namespace 异常、僵尸堆积与逃逸加固清单

遇到容器异常节流、停机卡死、退出码 `135` 或节点 `fork`/`ENOSPC`/`ENOMEM` 报错时，按上图决策树与以下 12 项量化清单逐项处置：

- [ ] **1. 核对语言运行时 cgroup 配额感知（防 `64` 核线程风暴）**：检查 `/proc/<pid>/status` 中 `Threads` 与 cgroup `cpu.stat` 的 `nr_throttled`。判据：限额 `<= 4` 核容器若线程数按宿主机核数膨胀（致单周期停顿达 `96.88 ms`），Java 须升至 `JDK 8u191+` / `JDK17+`（确保启用 `-XX:+UseContainerSupport`），Go 须升至 `Go 1.25+` 或在旧版本引入 `go.uber.org/automaxprocs`。
- [ ] **2. 审计容器 `PID 1` 身份与 `SIGTERM` 捕获位图（防停机硬卡 `30 s`）**：执行 `grep -E '^Name:|^NSpid:|^SigCgt:' /proc/<host_pid>/status`。判据：若 `NSpid=1` 对应进程为 `sh`/`bash` 或未捕获 `SIGTERM`（掩码 `0x4000` 位为 `0`），立即将 `Dockerfile` 改为 JSON 数组 `ENTRYPOINT ["/sbin/tini", "--"]`。
- [ ] **3. 监控整机 `Z` 态僵尸数与 `kernel.pid_max` 水位**：执行 `ps -eo stat | grep -c '^Z'` 与 `sysctl kernel.pid_max`。判据：僵尸数 `> 50` 或总任务超 `pid_max` 的 `60%` 立即告警；将传统 `32768` 调高至 `4194304`；若已满池无法 `fork`，用第 5.2 节 Bash 内置循环定位容器 `PID 1` 执行 `builtin kill -9`。
- [ ] **4. 锁定 Kubelet 单 Pod 进程数硬上限（`podPidsLimit`）**：核查 `/var/lib/kubelet/config.yaml` 中 `podPidsLimit` 及容器 `pids.max`。判据：严禁 `pids.max = max` 无保护运行；常规节点设为 `4096`（重型节点设为 `16384`），隔离单容器僵尸或 Fork 炸弹。
- [ ] **5. 巡检宿主机 `/proc/1/mountinfo` 行数与 `fs.mount-max` 余量**：执行 `wc -l /proc/1/mountinfo` 与 `sysctl fs.mount-max`。判据：`> 1000` 行预警、`> 5000` 行严重告警（防逼近 `100000` 硬墙引发 `namespace_sem` 锁停顿与 `ENOSPC`），用 `awk '{print $5}' /proc/1/mountinfo | sort | uniq -c | sort -rn | head` 定位膨胀路径。
- [ ] **6. 严控 `Bidirectional` 挂载传播与脚本自绑定幂等**：集群侧审计 `mountPropagation: Bidirectional`，宿主机查 `findmnt -o TARGET,PROPAGATION`。判据：常规 Pod 保持 `None`，需承接宿主挂载仅用 `HostToContainer`；特许 CSI 插件挂载前必用 `findmnt` 判重，清理必带 `umount -l`。
- [ ] **7. 处置容器退出码 `135`（`SIGBUS`）与 `/dev/shm` `64 MiB` 瓶颈**：执行 `nsenter -t <pid> -m df -h /dev/shm`。判据：PyTorch `DataLoader`、NCCL、PostgreSQL、Chromium 等负载若仍为默认 `64 MiB` 或使用率 `> 70%`，立即挂载 `emptyDir: { medium: Memory, sizeLimit: 2Gi~8Gi }` 至 `/dev/shm`。
- [ ] **8. 巡检 Dying Namespace 引用计数与 Slab/Percpu 泄露**：对比 `grep '^net_namespace ' /proc/slabinfo` 活跃对象数与 `lsns -t net | wc -l`。判据：差值 `> 200` 时，执行 `ip netns list` 清理 CNI 残留挂载，并用 `find /proc/[0-9]*/fd -lname 'net:\[*\]'`（或按八类名字空间前缀组合匹配）定位漏关 `nsfs` `fd` 的采集进程。
- [ ] **9. 严守线上 `nsenter` 安全边界（防恶意动态库劫持）**：规范宿主机排障动作。判据：抓包查连接仅切网络空间 `nsenter -t <pid> -n ss -tanp`，复用宿主机可信工具；严禁对不可信容器执行 `nsenter -a` 切入 Mount 空间运行程序。
- [ ] **10. 封堵全局 `dmesg` 泄露并监控 LXCFS 守护存活**：检查 `sysctl kernel.dmesg_restrict` 与 `kernel.kptr_restrict`。判据：强制 `dmesg_restrict = 1`、`kptr_restrict = 2`；若挂载 LXCFS，升级时按官方方式替换 `liblxcfs.so` 并发送 `SIGUSR1` 触发热重载（`--enable-pidfd` 仅用于进程跟踪且已默认启用并弃用该开关），同时监控 FUSE 存活以防 `ENOTCONN`。
- [ ] **11. 推广 User Namespace（`hostUsers: false` + `idmapped mounts`）**：在 Linux `6.3+` 与 K8s `1.30+`（`1.33+` 默认启用 Beta、`1.36+` GA）节点池逐步启用 `spec.hostUsers: false`。判据：核验 `/proc/<pid>/uid_map` 已将容器 `uid 0` 映射至宿主机 `65536+` 非特权段（不映射宿主机 `uid 0`），阻断提权逃逸。
- [ ] **12. 加固 OCI 运行时版本与系统二进制只读挂载**：执行 `runc --version` 巡检。判据：强制 `runc >= 1.1.12`（免疫 `CVE-2019-5736` 与 `CVE-2024-21626` `fd` 泄露逃逸），条件具备的节点将宿主机 `/usr` 设为只读挂载。

## 延伸阅读

- 📎 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：回溯 `task_struct` 生命周期、`do_exit()` 状态转换与内核锁争用睡眠。
- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：深入 VFS `dentry`、`inode` 与 `vfsmount` 结构及 `tmpfs` 缺页路径。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：承接本篇视图隔离，拆解 CFS 带宽节流源码、`memory.current` 水线与 `pids.max` 控制器。
- 📎 [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：串联 `containerd -> shim -> runc` 启动链路、OverlayFS Copy-up 与 PLEG 探针机制。
- 📎 [SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)：当共享内核的 Namespace 不足以隔离高危不可信负载时，构建微虚机强安全边界。
- 📎 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：详解 `/dev/shm` 内存卷如何计入容器 WorkingSet 并参与驱逐与 OOM 判定。
- 📎 [SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md)：展开 CSI 两阶段挂载生命周期与挂载传播在分布式存储中的工程实践。
- 📎 [SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)：结合多卡训练容器中的 `DataLoader` 锁页内存与 NCCL `/dev/shm` 通道调优。
- 📎 [`SRE-Network` NET-14｜容器网络与 CNI 数据面](https://zyaochen.github.io/sre-network/14-container-cni/)：跨书补齐 Network Namespace 内的 `veth`、网桥与 Cilium eBPF 转发路径。

## 参考文献

[1] Michael Kerrisk. Namespaces in Operation, Part 1: Namespaces Overview (LWN.net, 2013) [https://lwn.net/Articles/531114/](https://lwn.net/Articles/531114/)

[2] Linux man-pages Project. namespaces(7) — Overview of Linux Namespaces (2024) [https://man7.org/linux/man-pages/man7/namespaces.7.html](https://man7.org/linux/man-pages/man7/namespaces.7.html)

[3] Linux man-pages Project. time_namespaces(7) — Overview of Linux Time Namespaces (2024) [https://man7.org/linux/man-pages/man7/time_namespaces.7.html](https://man7.org/linux/man-pages/man7/time_namespaces.7.html)

[4] Linux man-pages Project. nsenter(1) — Run Program in Different Namespaces (util-linux, 2024) [https://man7.org/linux/man-pages/man1/nsenter.1.html](https://man7.org/linux/man-pages/man1/nsenter.1.html)

[5] OpenJDK Project. JDK-8146115: Improve Docker Container Detection and Resource Configuration Usage (2018) [https://bugs.openjdk.org/browse/JDK-8146115](https://bugs.openjdk.org/browse/JDK-8146115)

[6] Uber Open Source. automaxprocs: Automatically Set GOMAXPROCS to Match Linux Container CPU Quota (GitHub, 2024) [https://github.com/uber-go/automaxprocs](https://github.com/uber-go/automaxprocs)

[7] Canonical & Linux Containers. LXCFS — FUSE Filesystem for Containerized /proc Virtualization (GitHub, 2024) [https://github.com/lxc/lxcfs](https://github.com/lxc/lxcfs)

[8] Michael Kerrisk. Namespaces in Operation, Part 3: PID Namespaces (LWN.net, 2013) [https://lwn.net/Articles/531419/](https://lwn.net/Articles/531419/)

[9] Linux man-pages Project. pid_namespaces(7) — overview of Linux PID namespaces (2024) [https://man7.org/linux/man-pages/man7/pid_namespaces.7.html](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)

[10] Thomas Orozco. tini — A Tiny but Valid init for Containers (GitHub, 2023) [https://github.com/krallin/tini](https://github.com/krallin/tini)

[11] Yelp Engineering. dumb-init: A Simple Process Supervisor and Init System Designed to Run as PID 1 in Containers (GitHub, 2023) [https://github.com/Yelp/dumb-init](https://github.com/Yelp/dumb-init)

[12] Kubernetes Documentation. Share Process Namespace between Containers in a Pod (2024) [https://kubernetes.io/docs/tasks/configure-pod-container/share-process-namespace/](https://kubernetes.io/docs/tasks/configure-pod-container/share-process-namespace/)

[13] Linux man-pages Project. pivot_root(2) — Change the Root Mount in a Mount Namespace (2024) [https://man7.org/linux/man-pages/man2/pivot_root.2.html](https://man7.org/linux/man-pages/man2/pivot_root.2.html)

[14] Linux Kernel Organization. Shared Subtrees Documentation (Documentation/filesystems/sharedsubtree.rst, 2024) [https://docs.kernel.org/filesystems/sharedsubtree.html](https://docs.kernel.org/filesystems/sharedsubtree.html)

[15] Open Container Initiative. OCI Runtime Specification (GitHub) [https://github.com/opencontainers/runtime-spec](https://github.com/opencontainers/runtime-spec)

[16] Michael Kerrisk. Namespaces in Operation, Part 5: User Namespaces (LWN.net, 2013) [https://lwn.net/Articles/532593/](https://lwn.net/Articles/532593/)

[17] Kubernetes SIG-Node. KEP-127: Support User Namespaces (2026) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/127-user-namespaces](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/127-user-namespaces)

[18] Christian Brauner & Linux Kernel Organization. Idmappings Documentation (Documentation/filesystems/idmappings.rst, 2024) [https://docs.kernel.org/filesystems/idmappings.html](https://docs.kernel.org/filesystems/idmappings.html)

[19] Aleksa Sarai. CVE-2019-5736: runc container breakout (all versions) (oss-security, 2019) [https://www.openwall.com/lists/oss-security/2019/02/11/2](https://www.openwall.com/lists/oss-security/2019/02/11/2)

[20] Kubernetes Documentation. Volumes — Mount propagation (2026) [https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation](https://kubernetes.io/docs/concepts/storage/volumes/#mount-propagation)

[21] Linux man-pages Project. chroot(2) — change root directory (2026) [https://man7.org/linux/man-pages/man2/chroot.2.html](https://man7.org/linux/man-pages/man2/chroot.2.html)

[22] Linux man-pages Project. mount_namespaces(7) — overview of Linux mount namespaces (2026) [https://man7.org/linux/man-pages/man7/mount_namespaces.7.html](https://man7.org/linux/man-pages/man7/mount_namespaces.7.html)

---

上一篇：[SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md) · [目录](./README.md) · 下一篇：[SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)
