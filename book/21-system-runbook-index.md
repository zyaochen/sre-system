# SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库

> 凌晨收到「P99 上涨 10x 但 CPU < 35%」「Load 破 100 但 CPU < 10%」「Pod `Exit 137`」或「万卡训练 600 s 超时」告警时，盲敲 `strace`、清页缓存或强重启往往会抹除内核现场并诱发二次雪崩。
> 本卷将全书 22 篇正文（`SYS-01`–`SYS-20`、`SYS-23`、`SYS-24`，共 265 项检查）收拢为值班案头索引：前 60 s 只读初筛法与八大高危红线、五层技术栈与六大症状双向检索地图、横跨 2010–2024 年的 18 起系统级故障案例库及正文 28 起一手公开案例总索引，以及 12 项全局巡检与变更总校验机制。公开数据核对于 2026 年 12 月。

## 核心结论

- **前 60 s 只敲 6 条零副作用只读命令，靠 `PSI` 与硬件日志砍掉四分之三错误假说**。结合 Brendan Gregg 60 s 方法 [[1]](https://netflixtechblog.com/linux-performance-analysis-in-60-000-milliseconds-accc10403c55)、USE 框架 [[2]](https://www.brendangregg.com/usemethod.html) 与 Linux `/proc/pressure/{cpu,memory,io}` [[3]](https://docs.kernel.org/accounting/psi.html)（工程巡检常以 `avg10 > 10%` 粗筛主要停顿源），在 < 1% 开销下分流至执行与调度、地址与容量、持久化与吞吐或隔离与防护。
- **大量线上二次雪崩源于带写副作用的排障动作**。裸敲 `strace -fp` 令高并发服务吞吐下降超 90%（延迟放大 10x+）；`echo 3 > /proc/sys/vm/drop_caches` 会立即清空热页缓存使读流量穿透至后端盘；对 `D` 态进程狂敲 `kill -9` 毫无作用，信号须等底层 I/O 返回用户态前夕才会被响应。
- **六大疑难症状均源于「均值掩盖分位数毛刺或统计口径错位」**。CPU 均值 < 35% 时，多线程容器可在 20 ms 内耗尽 100 ms 配额并被硬暂停 80000 us（80 ms）。Linux Load 计入不耗 CPU 的 `D` 态线程，存储断连或脏页破 20% 水线即令 Load > 100 而 CPU < 10%。`Exit 137` 仅代表死于信号 9（$`128 + 9 = 137`$），须辨析 cgroup OOM、整机 OOM 与探针超时强杀。
- **18 起故障案例揭示：单机边界失守叠集群同步机制会将微小瑕疵放大为全局瘫痪**。案例横跨 2012 闰秒 `hrtimer` 机群 100% CPU 活锁、2021 Roblox Consul / BoltDB 停服 73 h 与 2022 Dirty Pipe 覆写只读文件页缓存；也覆盖 2024-07 CrowdStrike 导致约 850 万 台 Windows 设备崩溃（微软估算）及 Llama 3 16,384 卡 54 天 419 次中断。治本之策是将救火经验固化为自动化校验与混沌演练。

| 章 | 解决的值班与工程问题 | 核心产出资产 |
|---|---|---|
| 第 1 章 | 前 60 s 敲哪 6 条只读探针？哪些高危命令严禁触碰？ | 0-60 s 六步分流法、四维深挖表、八大高危排障红线表 |
| 第 2 章 | `SYS-01`–`SYS-20` 及 `SYS-23`/`SYS-24` 共 22 篇、265 项检查怎样秒级定位？ | 五层排障速查总索引（入口探针 + 量化阈值 + 直达链接） |
| 第 3 章 | 六大反直觉线上症状怎样两步锁定底层子系统？ | 六大场景反向检索树、终端命令链与内核机制拆解 |
| 第 4 章 | 18 起系统级故障与正文 28 起一手公开案例如何速查？ | 18 起故障归档卡（2010-2024）、四象限防御对照表、正文 28 起一手公开案例总索引 |
| 第 5 章 | 怎样把故障教训固化为交接、巡检与变更准入校验？ | 五步防御流程、12 项全局系统 SRE 核查清单 |

---

## 第 1 章 · 值班现场黄金五分钟系统定界法（USE × PSI × 四维分流）

未分清瓶颈在调度队列、直接回收、块层队列还是加速器掉卡前，任何重启、清缓存或重型插桩都会破坏现场证据甚至诱发级联超时。

### 1.1 前 60 s 无损只读六件套

登机前 60 s 按固定顺序敲完 6 条纯内核计数读取命令 [[1]](https://netflixtechblog.com/linux-performance-analysis-in-60-000-milliseconds-accc10403c55) [[3]](https://docs.kernel.org/accounting/psi.html)，单条开销均 < 1%：

![前 60 秒敲完 6 条只读探针，按 PSI 与硬件日志四路分流](assets/21-system-runbook-index/fig-01.svg)

```bash
# [0-10 s] 负载趋势 + PSI 资源停顿积分（avg10 > 10% 即锁定主矛盾）
$ uptime && head -n 2 /proc/pressure/{cpu,memory,io}
# [10-20 s] 运行队列 r、阻塞队列 b、换页 si/so、切换 cs（丢弃第 1 行均值，只看第 2-3 行！）
$ vmstat 1 3
# [20-30 s] 展开全部逻辑核，抓单核 100% 软中断 (%soft) 或宿主机偷取 (%st)
$ mpstat -P ALL 1 2
# [30-40 s] 块设备读写延迟 r_await/w_await、队列深度 aqu-sz 与饱和度 %util
$ iostat -xz 1 2
# [40-50 s] 带时间戳读最近 50 行内核日志，抓 OOM / remount-ro / MCE / NVMe 超时 / Xid
$ dmesg -T | tail -n 50
# [50-60 s] AI 节点必查：核对 P-State、温度降频、ECC 与 GPU-Util 100% 空转假活
$ nvidia-smi
```

六步交叉判读要点：
1. **0-10 s（`uptime + PSI`）**：对比 `1/5/15 min` 斜率判涨落。PSI 计量任务等待资源的时间占比，任一维 `some avg10 > 10%` 或 `full avg10 > 5%` 即锁定主矛盾；例如 `memory full` 与 `io full` 双高直指同步 Direct Reclaim 刷盘抖动。
2. **10-20 s（`vmstat 1 3`）**：务必丢弃第 1 行开机均值，只看第 2-3 行。`r > 核数` 为算力排队；`b > 0` 为 `D` 态堆积；`si/so > 0` 为实发换页；`cs` 破百万伴高 `sy` 指向锁争用或小调用风暴。
3. **20-30 s（`mpstat -P ALL 1 2`）**：防单核 100% 被多核均值稀释。单核 `%soft` 冲顶查网卡中断亲和；云主机 `%st > 5%` 实锤宿主超卖争抢。
4. **30-40 s（`iostat -xz 1 2`）**：并行 NVMe 盘 `%util` 达 100% 不代表带宽满，硬判据是 `r_await` / `w_await`（常态 < 1 ms，> 10 ms 异常）与队列深度 `aqu-sz`。
5. **40-50 s（`dmesg -T | tail -n 50`）**：优先抓硬错误，含 `Out of memory`、`Remounting filesystem read-only`、`nvme ... timeout`、`mce: [Hardware Error]` 与 `NVRM: Xid` [[4]](https://docs.nvidia.com/deploy/xid-errors/index.html)。
6. **50-60 s（`nvidia-smi`）**：卡超 5 s 疑为 `Xid 79` 掉卡锁死驱动；正常返回则核对温度（`> 83 °C` 降频）、ECC 及「`GPU-Util 100%` 但功耗跌至 110 W」的集合通信自旋假活。

### 1.2 第 2–5 min：收敛至全书四个核心维度

| 四个核心维度 | 初筛命中信号 | 第 2–5 min 只读深挖探针 | 跳转篇目 |
|---|---|---|---|
| 执行与调度 | `cpu avg10 > 10%`；`r > 核数`；`%soft`/`%st` 高；`nr_throttled` 涨 | `pidstat -u -w 1 3`；读 `cpu.stat`；`perf top`；`offcputime-bpfcc 5` | `SYS-01/02/05/11` |
| 地址与容量 | `memory full > 5%`；`si/so > 0`；`pgscand/s > 0`；`oom-kill` | `free -m`；读 `/proc/meminfo`；`numastat -p <pid>` | `SYS-03/06/15/18` |
| 持久化与吞吐 | `io full > 10%`；`await > 10 ms`；`b` 列高；报 `ENOSPC`/`EROFS` | `cat /proc/<pid>/stack`；`df -h && df -i`；`biolatency-bpfcc 5`；`lsof +L1` | `SYS-04/12/17/19` |
| 隔离与防护 | 混部干扰；卡 `Terminating`；`PLEG` `NotReady`；`Xid` / `MCE` | `pqos -s`；`journalctl -u kubelet -n 100`；`dcgmi diag -r 1`；`ras-mc-ctl` | `SYS-09/10/13/16/20` |

### 1.3 生产排障绝对禁止误敲的八大高危反模式红线

![高危命令会二次引爆雪崩，须换用只读或 eBPF 探针](assets/21-system-runbook-index/fig-02.svg)

| 红线 | 严禁误敲的高危动作 | 内核破坏机理与真实后果 | 零副作用值班替代方案 |
|---|---|---|---|
| 1 | 对高并发进程裸敲 `strace -fp <pid>` | `ptrace` 每次进出系统调用双停目标线程，令网关/数据库吞吐跌超 90%，异常断开还会残留 `T` 假死态（[SYS-05](./05-syscall-lock-ebpf.md)） | `perf trace -s -p <pid> -- sleep 5` 或 eBPF `syscount-bpfcc -p <pid> 5`（开销 < 1%） |
| 2 | 随手敲 `echo 3 > /proc/sys/vm/drop_caches` | 同步持锁清空整机干净页缓存与 `dentry`/`inode` [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)，全量读流量立即穿透后端盘 | 按单文件调 `posix_fadvise(POSIX_FADV_DONTNEED)`，或用 cgroup `memory.high` 温和限额回收 |
| 3 | 在线盲设 `vm.overcommit_memory=2` | 切入严格虚拟地址定额（无 Swap 默认仅 50% RAM）[[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)，Redis `BGSAVE` / JVM `fork()` 因 CoW 虚拟地址超限即刻报 `ENOMEM` 错误 | 保持 0（或 Redis 设 1），靠 cgroups v2 `memory.high` / `memory.max` 与 QoS 管物理页 |
| 4 | 对 `D` 态进程狂敲 `kill -9` 或盲重启 `containerd` | `TASK_UNINTERRUPTIBLE` 在底层 I/O 返回前绝不响应 `SIGKILL`；底层存储卡死时盲重启 `containerd` 无法解除 `D` 态，反而令 CRI 恢复与重连受阻、无法根治 Kubelet PLEG 超时 | 读 `/proc/<pid>/stack` 定位阻塞点；软挂断连用 `umount -l`，硬件掉盘先 `cordon` 再带外硬重启 |
| 5 | 脏页高水位强拔盘，或对挂载盘裸跑 `dd` | `nr_dirty` 高企时拔盘必损事务与日志；误敲 `dd of=/dev/nvme0n1` 直接覆写超级块 | 盯 `/proc/meminfo` 等 `nr_dirty`（`Dirty + Writeback`）回落近零再卸载；延迟剖析走只读 `biolatency` |
| 6 | 百万小文件目录裸敲 `ls` 或 `rm -rf *` | `*` 展开撑爆用户态内存，默认 `ls` 全量 `stat` + 排序长持目录 `inode` 锁卡死业务打开文件 | 用 `ls -f \| head -n 20` 采样，分批限速执行 `find /dir -maxdepth 1 -type f -delete` |
| 7 | 未断电确认即敲 `kubectl delete pod --force --grace-period=0` | 仅删 `etcd` 记录，旧节点残留进程未停，有状态 Pod 异地重建将引发双写脑裂或 `Multi-Attach`（[SYS-17](./17-cloud-native-storage.md)） | 先留存现场，确认旧宿主机已完成带外断电（STONITH）或进程真退后再清理对象 |
| 8 | 对在线大堆服务敲 `jmap -histo:live` 或 `gcore` | `-live` 强触全局 Full GC，`gcore` 借 `ptrace` 冻结进程数十秒写盘，直接触发存活探针超时 | 先从负载均衡摘流；在线剖析统一换用 < 2% 开销的 `async-profiler` |

---

## 第 2 章 · 全书 22 篇正文排障速查总索引（按五层展开：`SYS-01`–`SYS-20`、`SYS-23`、`SYS-24`）

全书 22 篇正文覆盖 265 项检查（`SYS-01`–`SYS-19`、`SYS-23`、`SYS-24` 各 12 项、`SYS-20` 含 13 项），自底向上贯通五层系统栈，统一映射至四个核心维度：

![全书 20 篇正文按五层基础设施收敛到四个系统核心维度](assets/21-system-runbook-index/fig-03.svg)

### 2.1 Linux 内核层（`SYS-01`–`SYS-05`）

| 篇目与直达链接 | 主维度 | 典型线上症状 | 首选只读入口命令 | 核心量化判据与阈值 |
|---|---|---|---|---|
| [SYS-01 · CPU 微架构与硬件异常](./01-cpu-cache-hw.md) | 执行 / 隔离 | 同 CPU 利用率 QPS 腰斩；偶发重启或计算静默出错 | `perf stat -a -d -- sleep 5`；`ras-mc-ctl --errors` | `IPC < 0.6` 且 LLC Miss > 30% 查访存停顿；单条内存 `CE` 上涨预警 `UE`；水银核心静默损坏（SDC）靠端到端校验与巡检拦截 |
| [SYS-02 · 进程线程与调度器](./02-process-scheduler.md) | 执行与调度 | 数十毫秒调度毛刺；Load > 100 低 CPU；`D`/`Z` 堆积 | `runqlat-bpfcc 5 1`；`ps -eo state,pid,comm \| awk '$1~/[DZ]/'` | `runqlat` P99 > 5 ms 查关抢占或唤醒延迟；`D` 态查 `/proc/<pid>/stack`；`Z` 态查漏 `waitpid` 父进程 |
| [SYS-03 · 虚拟内存与回收](./03-virtual-memory-oom.md) | 地址与容量 | 跌穿 `low` 水线全局卡顿；THP 整理停顿；内核 OOM | `sar -B 1 5`；`grep -E 'MemAvailable\|PageTables' /proc/meminfo` | `pgscand/s > 0` 实锤同步 Direct Reclaim（毫秒级停顿，示意量级可达 15000 us）；未开大页时 `PageTables` 膨胀压垮 TLB |
| [SYS-04 · 文件系统与存储 I/O](./04-vfs-block-nvme.md) | 持久化与吞吐 | 写流量周期性归零；NVMe 尾延破百毫秒；只读挂载 | `iostat -xz 1 3`；`grep -E 'Dirty\|Writeback' /proc/meminfo` | 脏页破 `dirty_ratio`（20%）阻塞全部缓冲 `write()`，大内存机改设 `dirty_bytes`；NVMe `w_await > 10 ms` 查 GC |
| [SYS-05 · 系统调用、锁与剖析](./05-syscall-lock-ebpf.md) | 执行与调度 | `%sys > 40%`；加核吞吐倒退；Futex 排队或 RCU Stall | `perf record -F 99 -a -g -- sleep 15`；查 `current_clocksource` | 时钟源从 `tsc`（`< 20 ns`）退化至 `hpet`（1400 ns）立切回；KPTI 增 100-300 ns 税；RCU > 21000 ms 告警 |

### 2.2 硬件拓扑、虚拟化与机群基础层（`SYS-06`–`SYS-09`、`SYS-23`–`SYS-24`）

| 篇目与直达链接 | 主维度 | 典型线上症状 | 首选只读入口命令 | 核心量化判据与阈值 |
|---|---|---|---|---|
| [SYS-06 · 多路 NUMA、PCIe 与 IOMMU](./06-numa-pcie-iommu.md) | 地址与容量 | 剩半数内存却狂 Swap；网卡/GPU 吞吐掉半；IOMMU 锁争用 | `numactl --hardware && numastat -m`；`lspci -vvv \| grep LnkSta` | 跨 NUMA 延迟高 1.5x–2.1x；`LnkSta` 低于 `LnkCap` 实锤 PCIe 降速；直通大带宽开 `iommu.passthrough=1` |
| [SYS-07 · KVM/QEMU 与内存虚拟化](./07-kvm-qemu-memory.md) | 执行 / 地址 | 虚机低负载高尾延；缺页慢；热迁移不收敛 | 虚机 `mpstat 1 3` 看 `%st`；宿主机 `perf kvm stat live` | `%st > 5%` 为宿主超卖争抢；4 级客户页表叠 4 级 EPT 最坏走 24 次 访存；高写脏率开 Auto-Converge |
| [SYS-08 · Virtio、VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md) | 持久化 / 隔离 | 高 PPS/IOPS 下 `vhost` 吃满单核；VFIO DMA 报错 | `ps -eLo pid,pcpu,comm \| grep vhost`；`ethtool -S eth0` | `vhost` 达单核瓶颈切 `vhost-user` 轮询或 SR-IOV/DPU 卸载；VFIO 全量锁页禁内存超卖 |
| [SYS-09 · 启动链路、kpatch 与 kdump](./09-boot-kpatch-kdump.md) | 隔离与防护 | 重启卡挂载；高危 CVE 需热修；崩溃无 `vmcore` | `systemd-analyze blame`；`kpatch list`；`kdumpctl status` | `/etc/fstab` 数据盘必加 `nofail`；`hardlockup` 靠 10 s PMU NMI；预留 `crashkernel=512M` 配合 `-d 31` |
| [SYS-23 · 万台宿主机内核原地升级](./23-fleet-kernel-os-upgrades.md) | 执行 / 隔离 | 升核波次卡 PDB 死锁；`kexec` 外设失联；百台浸泡暴露静默回归 | `kubectl get pdb -A`；`bootctl status`；`ipmitool mc watchdog get` | 单 AZ 并发取余量与 PDB 小值；A/B 槽位 + 180 s BMC 看门狗 9.0 min 回退；百台 24 h（2,400 台·h）浸泡达 99.18% 捕获率 |
| [SYS-24 · 机群时间同步与跳变治理](./24-fleet-time-sync-ptp-chrony-dst.md) | 执行 / 隔离 | 时钟源退化 `hpet`；PTP 精度不达标；闰秒混跑脑裂或 DST 漏跑 | `cat /sys/devices/system/clocksource/clocksource0/current_clocksource`；`chronyc tracking`；`pmc -u -b 0 'GET CURRENT_DATA_SET'` | 裸金属锁 `tsc`；生产 `chrony` 配 4–5 源、`minsources 3` 与 `maxslewrate 1000`；全链路硬件 PTP 压进 0.57 us；全域统一 Smear 与 `TZ=UTC` |

### 2.3 容器运行时与安全沙箱（`SYS-10`–`SYS-13`）

| 篇目与直达链接 | 主维度 | 典型线上症状 | 首选只读入口命令 | 核心量化判据与阈值 |
|---|---|---|---|---|
| [SYS-10 · Namespace 视图隔离](./10-linux-namespaces.md) | 隔离与防护 | 容器误开宿主机核数线程；僵尸耗尽 PID；报 `Exit 135` | `lsns`；容器内 `ps aux` 查 `PID 1`；`wc -l /proc/1/mountinfo` | `PID 1` 漏收割致 `Z` 堆积；漏设 `rslave` 引发挂载传播风暴；默认 64 MiB `/dev/shm` 满触发 `SIGBUS`（135） |
| [SYS-11 · cgroups v2 与资源配额](./11-cgroups-v2-psi.md) | 执行 / 地址 | 容器 CPU 仅 20% 却卡顿；`memory.high` 回收拖慢 RT | 容器 cgroup 下 `cat cpu.stat memory.events memory.pressure` | `nr_throttled / nr_periods > 5%` 实锤 CFS 节流；`memory.events` `high` 激增说明卡同步回收减速带 |
| [SYS-12 · OverlayFS、containerd 与 PLEG](./12-overlayfs-oci-cri.md) | 持久化 / 隔离 | 首次改大文件卡数秒；节点报 `PLEG is not healthy` | `df -h /var/lib/containerd`；`journalctl -u kubelet \| grep -i pleg` | 大文件首次写触发整文件 `copy_up`；层数 > 40 放大 `stat` 开销；PLEG `relist > 3 min`（Kubelet `relistThreshold=3m0s`）置节点 `NotReady`（架构见 [[6]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)） |
| [SYS-13 · 强隔离与安全沙箱](./13-sandbox-microvm.md) | 隔离与防护 | 升级 `glibc 2.34+` 报 `EPERM`；多租户防共享内核逃逸 | `strace -e clone3`；`ausearch -m SECCOMP`；`kata-runtime check` | 旧 `seccomp` 对未知 `clone3` 错返 `EPERM`（应返 `ENOSYS`）；不受信负载切 `< 5 MiB` Firecracker [[7]](https://www.usenix.org/conference/nsdi20/presentation/agache) 或 Kata DAX |

### 2.4 Kubernetes 集群与混部治理（`SYS-14`–`SYS-17`）

| 篇目与直达链接 | 主维度 | 典型线上症状 | 首选只读入口命令 | 核心量化判据与阈值 |
|---|---|---|---|---|
| [SYS-14 · K8s 调度与 NUMA 拓扑对齐](./14-k8s-scheduler-numa.md) | 执行 / 地址 | Pod 卡 `Topology Affinity Error`；大集群调度积压 | `kubectl describe pod <p>`；查 `schedule_attempts_total` | `single-numa-node` 要求同 NUMA 节点同时满足 CPU 与外设；5,000 节点默认打分采样 10% [[8]](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/)（官方默认调度器参考基线约 `100–150 pods/s`，`SYS-14` 示意曲线约 `155 pods/s`） |
| [SYS-15 · Kubelet QoS、驱逐与 OOM](./15-kubelet-qos-eviction.md) | 地址 / 隔离 | Pod `Evicted` 或 `Exit 137`；多进程容器单杀黑洞 | `kubectl get pod <p> -o yaml` 查 `lastState`；读 `memory.stat` | 驱逐看 $`\text{WorkingSet} = \text{usage} - \text{inactive\_file}`$ [[9]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)；K8s 1.28+（cgroup v2）默认 `oom.group=1` 原子清理 [[10]](https://github.com/kubernetes/kubernetes/pull/117793) |
| [SYS-16 · 在离线混部与微架构隔离](./16-colocation-isolation.md) | 隔离 / 执行 | `cpuset` 绑核后离线一跑在线 P99 仍翻 2–4 倍 | `pqos -m "all:0-31"`（监测 L3 Cache 与内存带宽） | 离线越过 75% 内存带宽拐点会成倍推高在线 `CPI`（如 `SYS-16` 算例从 0.80 升至 2.50）；用 RDT MBA 压离线至 10%–20% |
| [SYS-17 · 云原生存储栈与 CSI](./17-cloud-native-storage.md) | 持久化与吞吐 | 卡 `Multi-Attach` 或 `fsGroup` 慢；FUSE 升级断流 | `kubectl get volumeattachment`；`kubectl describe pod <p>` | 配 `fsGroupChangePolicy: OnRootMismatch` 免全盘 `chown`；FUSE 守护进程走 `/dev/fuse` fd 移交热升级 |

### 2.5 万卡 AI 节点与异构集群 SRE（`SYS-18`–`SYS-20`）

| 篇目与直达链接 | 主维度 | 典型线上症状 | 首选只读入口命令 | 核心量化判据与阈值 |
|---|---|---|---|---|
| [SYS-18 · AI 节点系统解剖](./18-ai-node-architecture.md) | 地址 / 执行 | 跨卡通信掉速；多 Worker 锁页与 Fork CoW 叠加致宿主 OOM | `nvidia-smi topo -m`；`grep -E 'MemAvailable\|Shmem:\|Mlocked\|Unevictable' /proc/meminfo` | 网卡与 GPU 跨 Socket（`SYS`）拉低 GDR 性能；CUDA `pin_memory` 走 `pin_user_pages` 不计入 `Mlocked`，须严控多 Worker 锁页与 CoW 总量 |
| [SYS-19 · AI 存储与 Checkpoint 工程](./19-ai-storage-checkpoint.md) | 持久化与吞吐 | GPU 锯齿掉零等数据；保存 Checkpoint 卡死数分钟 | `/usr/local/cuda/gds/tools/gdscheck -p`；`pidstat -d 1 5` | 禁万级 Rank 并发 `listdir` 打爆 MDS；开 GDS 直通显存；用「内存秒级快照 + 异步落盘」消停顿 |
| [SYS-20 · 异构调度与万卡节点 SRE](./20-gpu-cluster-sre.md) | 隔离与防护 | `NCCL Watchdog Timeout`；单卡降频拖慢全局；权重 `NaN` | `dcgmi dmon -e 100,110,150,203,319`；`dmesg -T \| grep -i xid` | `Xid 79 / 48 / 95` 自动 Cordon 驱逐重训 [[4]](https://docs.nvidia.com/deploy/xid-errors/index.html)；监控温度降频与静默计算损坏（SDC） |

---

## 第 3 章 · 按线上高频症状反向检索指南（六大实战场景）

线上告警从不直报内核函数名，只呈现延迟、负载或退出码异常。以下按六大高频疑难表征建立两步反向检索树：

![六大高频线上症状按可观测信号二分，两步锁定根因篇目](assets/21-system-runbook-index/fig-04.svg)

### 3.1 症状 ①：CPU 利用率不高（< 35%）但接口 P99 飙高 10x

整机 60 s CPU 均值不足 35% 时，请求路径只要撞上一次微突发阻塞，P99 就会翻十倍。如下方 `log10` 对数刻度图所示，六类底层隐性停顿横跨三个数量级（120 us 至 80000 us）：

![CPU 均值不足 35% 时，单次底层停顿可跨越三个数量级](assets/21-system-runbook-index/fig-05.svg)

1. **CFS 周期配额节流（80000 us / 80 ms）**：容器设 4 核配额（每 100 ms 周期给 400 ms），内部 20 线程突发并发 20 ms 即烧光配额，余下 80000 us 全组线程被硬暂停（若遇旧内核本地切片过期缺陷，均值 15% 亦会节流）。读容器 `cpu.stat`：若 `nr_throttled / nr_periods > 5%`，立即对延迟敏感型服务移除 CPU `limits` 或启用 `cpu.max.burst`（见 `SYS-11`）。
2. **宿主机 vCPU 超卖 `%st`（25000 us / 25 ms）与单核软中断**：`mpstat -P ALL 1 3` 若见 `%st > 5%`，系物理核被邻租户抢占（见 `SYS-07`）；若单核 `%soft > 90%` 而整机均值 < 35%，立即开启网卡 RSS/RPS 打散软中断（见 `SYS-05`）。
3. **缺页同步 Direct Reclaim（15000 us / 15 ms）**：`sar -B 1 3` 中 `pgscand/s > 0` 或容器 `memory.events` `high` 激增，表明业务线程在缺页路径被迫同步扫描回收冷页（见 `SYS-03`）。
4. **跨 NUMA 锁排队（4500 us / 4.5 ms）**：跑 `offcputime-bpfcc -df -p <pid> 5`，若平顶落在 `futex_wait_queue`（Linux 5.16 前叫 `futex_wait_queue_me`），顺唤醒栈剥离全局锁或慢盘日志锁（见 `SYS-05`）。
5. **C-State 深睡唤醒（120 us）与 BIOS SMI 抢占（800 us）**：低负载令空闲核跌入 `C6` 省电态（唤醒需 120 us），固件 SMI 中断更会透明冻结物理核 800 us。用 `turbostat` 核实 `SMI > 0`，低延迟节点加 `processor.max_cstate=1 intel_idle.max_cstate=0`（见 `SYS-01`）。

### 3.2 症状 ②：Load Average 冲破 100 但 `%usr + %sys < 10%`

Linux 将不耗 CPU 的不可中断睡眠线程（`TASK_UNINTERRUPTIBLE`，`D` 态）一并计入 `nr_active` 活跃负载。一旦存储断连或内核读写锁拥堵，数百线程让出 CPU 沉入 `D` 态，即呈现 CPU < 10% 而 Load > 100 的倒挂奇观：

![脏页冲破 20% 同步墙或远端盘断连，线程成批坠入 D 态](assets/21-system-runbook-index/fig-06.svg)

```bash
# 聚合全部 D 态线程的内核栈顶前 4 帧，10 秒揪出阻塞函数
$ for p in $(ps -eLo state,tid | awk '$1=="D"{print $2}'); do
    head -n 4 /proc/$p/stack 2>/dev/null | tr '\n' ' '; echo "";
  done | sort | uniq -c | sort -rn | head -n 5
```

- **栈卡 `nfs_wait_on_request` / `fuse_simple_request`**：NFS 硬挂载断连或 FUSE 守护进程崩溃，连敲 `df` 都会被拖入 `D` 态。禁敲裸 `df`（改读 `/proc/mounts`），恢复后端或执行 `umount -l` 懒卸载（[SYS-02](./02-process-scheduler.md)、[SYS-17](./17-cloud-native-storage.md)）。
- **栈卡 `balance_dirty_pages` / `jbd2_log_wait_commit`**：大内存机默认 `dirty_background_ratio = 10%`、同步墙 `dirty_ratio = 20%` [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。当后端写盘慢致脏页冲破 20%，全体 `write()` 线程被强塞入 `D` 态同步等刷盘，且发 `kill -9` 完全无效。改为字节硬水线 `vm.dirty_background_bytes=268435456`、`vm.dirty_bytes=1073741824`（[SYS-04](./04-vfs-block-nvme.md)）。
- **栈卡 `rwsem_down_write_slowpath`（`mmap_lock`）**：高频采集大进程 `/proc/<pid>/smaps` 与线程 `munmap` 撞锁，阻塞全进程缺页；采集器一律改读 `smaps_rollup`（[SYS-03](./03-virtual-memory-oom.md)）。

### 3.3 症状 ③：Pod `Exit Code 137` / `OOMKilled` / `Evicted` 真凶定界

退出码 137 仅代表进程死于信号 9（$`128 + 9 = 137`$），必须联查 Pod `lastState`、cgroup `memory.events` 与宿主机 `dmesg` 拆清五类截然不同的死因：

1. **容器自身 `memory.max` OOM**：`reason: OOMKilled`，容器 `memory.events` 中 `oom_kill > 0`，`dmesg` 报 `Memory cgroup out of memory`。系堆内/堆外/热页缓存越界（见 `SYS-15`）。
2. **宿主机全局或父 Slice OOM 连带受波及**：`dmesg` 报全局 `Out of memory`（无子容器 cgroup 前缀），容器自身用量未达 `limits` 却因 `oom_score_adj` 高被挑中处决。须补齐 `--system-reserved` 与 `--kube-reserved`（见 `SYS-03/15`）。
3. **Kubelet `WorkingSet` 压力驱逐**：Pod 状态为 `Failed / Evicted`，无内核 OOM 日志。Kubelet 按 $`\text{WorkingSet} = \text{current} - \text{inactive\_file}`$ 判水线 [[9]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)，狂写日志推高 `active_file` 照样触发驱逐。
4. **存活探针超时强杀**：`exitCode: 137` 但 `reason: Error`。GC 或节流卡死 `livenessProbe` → Kubelet 发 `SIGTERM` → `PID 1` 吞信号或卡死满 30 s → Kubelet 补发 `SIGKILL` 造出 137。盲加内存无效，需配 `startupProbe` 并修 `PID 1`（见 `SYS-10`）。
5. **多进程子 Worker 被单杀假活**：在 K8s < 1.28（cgroup v2 默认 `memory.oom.group=0`）或 cgroup v1 节点（内核无 `memory.oom.group` 接口）下，子进程 OOM 退出而 `PID 1` 存活（`RESTARTS=0`）会形成流量黑洞。升至 1.28+ 并用 cgroup v2 后，kubelet 默认设 `memory.oom.group=1` 整组同杀重建。

### 3.4 症状 ④：磁盘 `No space left on device` 或 `Read-only file system`

依次执行 `df -hT && df -i`、`lsof +L1` 与 `dmesg -T | tail -n 30` 四路分流：
- **Inode 耗尽（`IUse% = 100%`）**：块剩一半仍报 `ENOSPC`，系碎小文件吃光 ext4 静态 inode 池（见 `SYS-04`）。
- **已删未关孤儿句柄（`lsof +L1`）**：`rm` 大日志后进程未关 `fd`，块不释放；若以 `O_APPEND` 打开，敲 `> /proc/<pid>/fd/<fd>` 在线截断秒回空间。
- **OverlayFS Copy-up 撑爆根盘**：改写底层镜像大文件哪怕 1 字节（未开 `metacopy=on` 时连 `chmod`/`chown` 等改权限操作亦然）都会触发整文件拷入 `upperdir`；配 `ephemeral-storage` 限额并外挂读写目录（见 `SYS-12`）。
- **`inotify` 监听上限伪装 `ENOSPC`**：核查 `sysctl fs.inotify.max_user_watches` 是否触顶。
- **底层 I/O 错误触发 `remount-ro` 只读自保**：`dmesg` 见 NVMe/云盘 `I/O error` 后 ext4/XFS 切只读防元数据写坏。严禁原机强挂 `rw`，立即 `cordon + drain` 下线修盘（见 `SYS-04`）。

### 3.5 症状 ⑤：节点批量 `NotReady` 或 Pod 卡 `ContainerCreating` / `Terminating`

- **`PLEG is not healthy` 致节点 `NotReady`**：PLEG 轮询 CRI 超 3 min 触发。根因多为坏死 NFS/FUSE 容器拖死 `runc` 探测，或 Kubelet 与 `containerd` 的 cgroup driver（`systemd` vs `cgroupfs`）脑裂（见 `SYS-12`）。
- **卡 `ContainerCreating`**：见 `Multi-Attach` 需确认旧死机已断电再解绑 RWO 卷；挂载后久不启动需设 `fsGroupChangePolicy: OnRootMismatch` 免百万文件 `chown`（见 `SYS-17`）。
- **卡 `Terminating`**：停满 30 s 才退系 Shell 作 `PID 1` 吞掉 `SIGTERM`；超数十分钟不退系容器内有 `D` 态死线程或宿主机进程未设 `rslave` 霸占挂载点（见 `SYS-10`）。

### 3.6 症状 ⑥：AI 训练 `NCCL Watchdog Timeout`（600 s）系统侧定界

万卡同步屏障下，单机异常即令全体健康卡空转 600 s 超时崩溃。排除跨机交换网后，在首个失联或慢 Rank 节点查五项：
1. **硬件掉卡与双比特 ECC**：`dmesg` 报 `Xid 79 / 48 / 95`，由自动化自愈流程立即 Cordon 隔离并拉起热备节点续训（见 `SYS-20`）。
2. **高温/功耗墙降频慢卡**：`nvidia-smi -q -d PERFORMANCE` 见 `HW Thermal Slowdown: Active`，单卡半速拖垮全集群 Step 耗时。
3. **PCIe 链路降速或 `SYS` 跨跳**：`lspci` `LnkSta` 掉速（如 Gen5 `x16` 掉 `x8`），或 GPU 与网卡跨 Socket（`SYS`）废掉 GPUDirect RDMA（见 `SYS-06/18`）。
4. **`pin_memory` 锁页与 Fork CoW 宿主机 OOM**：过多 `DataLoader` Worker 堆积不可回收的 CUDA 锁页缓冲（经 `pin_user_pages` 钉页，不计入 `Mlocked`）并叠加 Python `fork` 写时复制，触发宿主 OOM 点杀子进程致主循环死等取数（见 `SYS-18`）。
5. **同步 Checkpoint 卡慢盘**：部分 Rank 卡在远端存储 `fsync` `D` 态；改两阶段内存快照异步落盘（见 `SYS-19`）。

---

## 第 4 章 · 18 起系统级与基础设施故障案例库（2010–2024）

将十余年 18 起系统级故障案例按时期归档（横跨 2010-2016、2018-2022 至 `2023-2024-07`），清晰呈现故障重心从单机时钟/内存向共享内核边界、控制面级联与万卡硬件群的演进：

![十四年 18 起系统级大故障从单机内核演进至万卡硬件雪崩](assets/21-system-runbook-index/fig-07.svg)

### 4.1 组一：内核时钟、调度器与硬件侧信道缺陷（案例 ①–④）

1. **① 【公开事件·审计报告】`2012-06-30` Linux 闰秒 `hrtimer` 缺陷致多台服务器负载骤升** [[11]](https://lwn.net/Articles/504744/)：UTC 午夜插入 1 s 闰秒回拨墙钟后，内核漏调 `clock_was_set()` 使 `hrtimer` 偏移超前 1 s，短定时器反复立即到期触发空转、机器负载骤升（LWN 正文未提 `futex` 或具体应用名）。防线：Chrony 启用 `leapsecmode slew` 平滑修正，Linux 默认 `maxslewrate` 下约 12 s 完成，若需 24 h 级闰秒摊销可配合服务侧 smear 或调小 `maxslewrate`/`smoothtime`；超时统一绑 `CLOCK_MONOTONIC`（[SYS-02](./02-process-scheduler.md)、[SYS-05](./05-syscall-lock-ebpf.md)）。
2. **② 【公开事件·审计报告】2010-09 Jeremy Cole 剖析 MySQL 双路 NUMA Swap Insanity（换页疯病）** [[12]](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)：原文以双路四核 64 GB 内存主机运行 48 GB InnoDB 缓冲池为例，单节点装不下却默认优先分配在 `Node 0`。实测 `Node 0` 占 30.45 GB、`Node 1` 占 20.75 GB、`swapcache` 达 13.81 GB，在 `Node 1` 仍有空闲内存时仍触发严重换页。防线：在 `mysqld_safe` 前置 `numactl --interleave=all` 交错分配；原文注明 `zone_reclaim_mode` 对该场景似无明显效果，常规 NUMA 基线仍宜保持 `vm.zone_reclaim_mode=0`（见 [SYS-03](./03-virtual-memory-oom.md)、[SYS-06](./06-numa-pcie-iommu.md)）。
3. **③ 【公开事件·审计报告】2016 Lozi 等（EuroSys）披露 Linux CFS 多核负载均衡「核空转」缺陷** [[13]](https://doi.org/10.1145/2901318.2901326)：64 核 8 NUMA 机上因四个负载均衡缺陷，部分物理核可空闲长达数秒而邻核积压线程，论文实测 `make` 编译延迟升高 13%、TPC-H 吞吐下降 14%–23%。防线：升级现代内核（或 6.6+ EEVDF），核心服务用 `cpuset` 拓扑绑核（[SYS-02](./02-process-scheduler.md)、[SYS-14](./14-k8s-scheduler-numa.md)）。
4. **④ 【公开事件·审计报告】2018-01 Meltdown 补丁 KPTI 上线引入高系统调用页表切换开销** [[14]](https://lwn.net/Articles/741878/)：KPTI 分离用户与内核页表，每次系统调用进出双切 `CR3`，早期评估即带来约 5% 运行时税负。带 PCID 时每次写 `CR3` 约百个周期（典型示意增 100–300 ns），无 PCID 时早期环回网络最坏测试回退约 30%，高频小 I/O 服务受冲击较重（见 [SYS-05](./05-syscall-lock-ebpf.md)）。防线：强校验 `pcid` 标志，选用硬件免疫机型（`RDCL_NO`），I/O 迁 `io_uring` 批处理（[SYS-04](./04-vfs-block-nvme.md)、[SYS-05](./05-syscall-lock-ebpf.md)）。

### 4.2 组二：容器逃逸、CFS 节流与页缓存/内核表抖动（案例 ⑤–⑧）

5. **⑤ 【厂商公告】2019-02 `CVE-2019-5736` `runc` `/proc/self/exe` 容器逃逸漏洞** [[15]](https://www.openwall.com/lists/oss-security/2019/02/11/2)：恶意镜像或 `exec` 借 `#!/proc/self/exe` 持有宿主机 `runc` 二进制的 `/proc/self/fd/<n>` 句柄。待 `runc` 退出解除 `ETXTBSY` 后，攻击者即可覆写该二进制夺取宿主机真 `root`。防线：`runc` 改用 `memfd_create` 内存自克隆，宿主机 `/usr` 只读挂载并启用 User Namespace（[SYS-10](./10-linux-namespaces.md)、[SYS-13](./13-sandbox-microvm.md)）。
6. **⑥ 【公开事件·审计报告】2018–2019 Dave Chiluk 修复的 CFS Quota 跨核低利用率高节流缺陷** [[16]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425)：高线程数容器开启 `limits.cpu` 后远未用满名义配额即频繁触发周期节流（如 `SYS-11` 示意均值低至约 15% 仍推高 P99）。根因是此前修复时钟偏移（`512ac999d275`）后恢复了各核本地未用完切片在周期边界过期作废机制，导致全局配额池被提前掏空。防线：升至 Linux 5.4+（及 5.14+ `cpu.max.burst`），在线服务慎用硬 CPU `limits`、保 `requests`（[SYS-11](./11-cgroups-v2-psi.md)）。
7. **⑦ 【公开事件·审计报告】2020 Linux 负向 `dentry` 膨胀与 Cloudflare `conntrack` 连接跟踪表满丢包** [[17]](https://lwn.net/Articles/814535/) [[18]](https://blog.cloudflare.com/conntrack-tales-one-thousand-and-one-flows/)：高频探测不存在路径会持续堆积 Negative `dentry`，蚕食 Slab 内存并推高回收与锁竞争代价。高并发短连接撑满 `nf_conntrack_max` 则会导致连接跟踪表溢出丢包。防线：监控 `slabtop` / `slabinfo` 收敛无效路径探测，无状态网关对入站连接配置 `-j NOTRACK` 或采用 eBPF 旁路（[SYS-03](./03-virtual-memory-oom.md)、[SYS-04](./04-vfs-block-nvme.md)、[SYS-05](./05-syscall-lock-ebpf.md)）。
8. **⑧ 【示意】大内存节点默认 `dirty_ratio` 攒数十 GiB 脏页致全局写冻结** [[5]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：512 GiB 主机沿用 `10% / 20%` 比例水线，批导入堆出超 80 GiB 脏页超出同步墙并遇云盘限速，同机事务线程在 `balance_dirty_pages()` 集体卡 `D` 态 20–40 s 触发误切主。防线：`>= 64 GiB` 节点固化 `dirty_background_bytes=268435456`、`dirty_bytes=1073741824`（[SYS-04](./04-vfs-block-nvme.md)）。

### 4.3 组三：共享页缓存覆写、共识存储雪崩与剖析盲区（案例 ⑨–⑬）

9. **⑨ 【公开事故】2022-03 Dirty Pipe（`CVE-2022-0847`）越权覆写只读文件页缓存** [[19]](https://dirtypipe.cm4all.com/)：源于 CM4all 生产日志服务器 3 个月内 37 份压缩日志尾部被无写权限服务覆写。Linux 5.8–5.16.10 漏清管道 `PIPE_BUF_FLAG_CAN_MERGE` 标志，非特权进程可借 `splice()+write()` 覆写任意可读的只读文件页缓存；原 PoC 示例为 `/root/.ssh/authorized_keys`，容器共享页缓存架构下同样构成越界风险。防线：升级修复内核（5.16.11 / 5.15.25 / 5.10.102+）或 `kpatch` 热修（[SYS-09](./09-boot-kpatch-kdump.md)），不可信多租户切 Kata / Firecracker 独立内核沙箱（[SYS-13](./13-sandbox-microvm.md)）。
10. **⑩ 【公开事故】`2021-10-28` Roblox Consul 流式同步争用与 BoltDB freelist 退化致全站瘫痪 73 h** [[20]](https://about.roblox.com/newsroom/2022/01/roblox-return-to-service-10-28-10-31-2021)：Consul 在异常高的读写负载下启用新的流式（streaming）同步特性，引发严重争用。同时底层 BoltDB 的 freelist 长期膨胀，每次写入都要处理巨大的空闲页列表，Raft 写延迟升高导致 Consul 集群失稳，依赖它的服务全部停摆，耗时 73 h 分级冷启恢复。防线：共识存储的写延迟单列告警，新特性在关键依赖上灰度启用并保留回退开关，配重连退避熔断（[SYS-03](./03-virtual-memory-oom.md)、[SYS-04](./04-vfs-block-nvme.md)）。
11. **⑪ 【示意】K8s 节点远端盘死锁诱发 `PLEG is not healthy` 级联驱逐**（PLEG 架构见 [[6]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)）：远端存储故障令每节点 1 个挂载 Pod 进 `D` 态卡死 `containerd` 超 3 min，Kubelet PLEG 批量翻 `NotReady` 引发雪崩重建。防线：统一 `systemd` 驱动、隔离慢挂载并锁紧 `--unhealthy-zone-threshold=0.55` 熔断（[SYS-12](./12-overlayfs-oci-cri.md)、[SYS-17](./17-cloud-native-storage.md)）。
12. **⑫ 【公开事件·审计报告】2020–2024 Firecracker 微虚机快照克隆的按需缺页与熵隔离演进** [[7]](https://www.usenix.org/conference/nsdi20/presentation/agache)：机制见 [Firecracker 官方快照文档](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/snapshot-support.md) 与 [Entropy for Clones](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)。`< 5 MB` 内存底噪的微虚机从磁盘快照快速恢复时，按需懒加载会引发首请求密集缺页 I/O，且多克隆体共享同一快照若不重播内核随机数池易产生相同随机数流。防线：预热/按需预取热工作集页，在 Linux 5.18+（ACPI）/6.10+（DeviceTree）下借 `vmgenid` 在恢复时通知内核重播 CSPRNG 熵池（[SYS-07](./07-kvm-qemu-memory.md)、[SYS-13](./13-sandbox-microvm.md)）。
13. **⑬ 【公开事件·审计报告】2023–2024 Fedora 38 与 Ubuntu 24.04 默认重开帧指针终结剖析盲区** [[21]](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer) [[22]](https://www.brendangregg.com/blog/2024-03-17/the-return-of-the-frame-pointers.html)：长期默认省略 `RBP` 帧指针导致生产 NMI/eBPF 采样抓出满屏 `[unknown]` 断栈。防线：`Fedora 38` 与 `Ubuntu 24.04` 全量默认启用 `-fno-omit-frame-pointer`（JVM 加 `-XX:+PreserveFramePointer`），以生产服务典型约 1%–2% 成本（微基准或超深调用栈可达 10%）换回全栈火焰图透明定界（[SYS-05](./05-syscall-lock-ebpf.md)）。

### 4.4 组四：内核驱动死锁、静默硬件损坏与万卡编排瓶颈（案例 ⑭–⑱）

14. **⑭ 【公开事故】`2024-07-19` CrowdStrike 291 号通道文件越界读致全球约 850 万 台 Windows 设备崩溃** [[23]](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)：未分批灰度的 291 号动态内容更新在第 21 个字段引入非通配条件；传感器驱动（`csagent.sys`）仅传入 20 个输入值，触发非空无效指针越界读蓝屏。按官方根因报告，该内核驱动在系统启动早期、用户态进程之前即加载运行，已拉取坏配置的主机重启后仍会反复崩溃；受影响约 850 万 台为微软 `2024-07-20` 估算，未见于 CrowdStrike RCA。防线：用经 Verifier 静态校验的 eBPF 替代内核模块，严守金丝雀灰度与启动自动回退（[SYS-05](./05-syscall-lock-ebpf.md)、[SYS-09](./09-boot-kpatch-kdump.md)）。
15. **⑮ 【公开事故】2021 Google 与 Meta 披露超大规模机群「水银核心」静默数据损坏（SDC）** [[24]](https://doi.org/10.1145/3458336.3465297) [[25]](https://arxiv.org/abs/2102.11245)：Google 报告每数千台机器约有几颗问题核、Meta 在数十万台机器中检出数百颗在特定频率/温度/电压组合下算错指令却零 MCE 告警的缺陷 CPU，静默破坏数据正确性。防线：存储/RPC 强化端到端校验和，常态化跑离线/在役硬件诊断巡检摘除缺陷核心（[SYS-01](./01-cpu-cache-hw.md)、[SYS-20](./20-gpu-cluster-sre.md)）。
16. **⑯ 【公开事故】2024 Meta Llama 3 在 16,384 卡 H100 集群上 54 天遭遇 419 次意外中断** [[26]](https://arxiv.org/abs/2407.21783)：16,384 卡同步规模将集群实测 MTBF 压至 3.09 h（54 天 419 次意外中断）。表 5 中 6 项 GPU 类故障共 268 次、实占 64.0%，其中通用 GPU 148 次与 HBM3 72 次合计占 52.5%；原文因将 148/419 误印为 30.1% 而汇总写出 58.7%。防线：DCGM/Xid 秒级自愈隔离、NCCL 飞行记录仪定界与分钟级异步内存快照将有效训练时长稳在 `90%+`（[SYS-18](./18-ai-node-architecture.md)–[SYS-20](./20-gpu-cluster-sre.md)）。
17. **⑰ 【示意】大规模 K8s 无界 `PodAntiAffinity` 拖垮调度器吞吐**（机制与替代方案见 [KEP-895](https://github.com/kubernetes/enhancements/tree/master/keps/sig-scheduling/895-pod-topology-spread)）：大规模集群若广泛配置跨命名空间无界硬反亲和（如 `namespaceSelector: {}`），双向对称匹配会成倍放大调度扫描开销，示意场景中扩容吞吐可从百级跌至个位数（如 `5 pods/s`）。防线：禁止跨命名空间无界硬反亲和，跨拓扑域打散改用线性开销的 `TopologySpreadConstraints`（[SYS-14](./14-k8s-scheduler-numa.md)）。
18. **⑱ 【示意】多进程容器 `memory.oom.group=0` 单杀子进程残留黑洞 Pod** [[10]](https://github.com/kubernetes/kubernetes/pull/117793)：`oom.group=0` 下子 Worker 越界被单杀，存活 `PID 1` 照过健康检查（`RESTARTS=0`）却因共享锁死锁黑洞 100% 落入流量。防线：升 K8s 1.28+（cgroup v2）默认开启 `oom.group=1` 整组原子同杀重建（[SYS-11](./11-cgroups-v2-psi.md)、[SYS-15](./15-kubelet-qos-eviction.md)）。

### 4.5 四象限防御归纳：按爆炸半径与自愈难度部署硬防护

将 18 起故障案例投射至「爆炸半径 × 自愈难度」四象限（左上 `4 起`、右上 `5 起`、左下 `5 起`、右下 `4 起`）：

![按爆炸半径与自愈难度四象限归档 18 起系统级故障案例](assets/21-system-runbook-index/fig-08.svg)

- **右上（全局死锁与静默污染，`5 起`：⑩ ⑭ ⑮ ⑯ ⑰）**：早于网络加载的启动件必配本地回退计数（⑭）；千卡与百万核平台必配端到端校验和与异步快照防单点拖死全局（⑮ ⑯）。
- **右下（机群同构脉冲冲击，`4 起`：① ④ ⑦ ⑫）**：用闰秒平滑消除全局同秒跳变（①），用金丝雀分批灰度拦截内核补丁性能退化（④）。
- **左上（单机隐蔽黑洞，`4 起`：② ③ ⑬ ⑱）**：落盘默认帧指针（⑬）、`oom.group=1`（⑱）与 NUMA 交错映射（②），消除「探针绿灯但内部失效」。
- **左下（单机配额与逃逸边界，`5 起`：⑤ ⑥ ⑧ ⑨ ⑪）**：用微虚机阻断页缓存逃逸（⑤ ⑨），用字节脏页水线（⑧）与 PLEG 驱逐熔断（⑪）锁死单机爆炸半径。

### 4.6 正文各篇（SYS-01–SYS-20、SYS-23、SYS-24）28 起一手公开案例总索引

正文 22 篇第 5 章共收录 28 起经一手原文核实的公开案例（11 起 `【公开事故】`、12 起 `【公开事件·审计报告】`、5 起 `【厂商公告】`，其余为保留配图与算例对账的 `【示意】` 演练），覆盖全书每一篇正文。其中多起亦在上方 ①–⑱ 时间线中做跨层归纳，其余补充了存储、时钟、机群升级、虚拟化、容器运行时、混部与 AI 存储等一线实录（完整一手链接见各篇第 5 章参考文献）：

| 篇目 | 小节 | 标签 | 年份 | 组织与事件摘要（一手关键指标） |
|---|---|---|---|---|
| [SYS-01](./01-cpu-cache-hw.md) | 5.1 | 【公开事件·审计报告】 | 2009 | Google 2.5 年 DRAM 现场研究：25,000–70,000 FIT/Mbit，年均 >8% DIMM 出错，硬错误占主导 |
| [SYS-01](./01-cpu-cache-hw.md) | 5.3 | 【公开事故】 | 2021 | Google / Meta「水银核心」静默数据损坏（SDC），无 MCE 告警下静默算错指令（见 ⑮） |
| [SYS-02](./02-process-scheduler.md) | 5.1 | 【公开事件·审计报告】 | 2016 | EuroSys 2016 Linux CFS 四大负载均衡缺陷：64 核空转长达数秒，编译慢 13%（见 ③） |
| [SYS-02](./02-process-scheduler.md) | 5.2 | 【公开事件·审计报告】 | 2012 | Linux 2012-06-30 闰秒 `hrtimer` 漏调 `clock_was_set()` 致高负载活锁（见 ①） |
| [SYS-03](./03-virtual-memory-oom.md) | 5.2 | 【公开事件·审计报告】 | 2014 | Redis `BGSAVE` + Linux THP + `jemalloc` CoW 毛刺：339 ms vs `libc malloc` 21 ms |
| [SYS-04](./04-vfs-block-nvme.md) | 5.2 | 【公开事故】 | 2023 | Discord 2023-11-06 认证停服 50 min：故障 NVMe Local SSD 触发 40 min RAID-1 重建 |
| [SYS-05](./05-syscall-lock-ebpf.md) | 5.2 | 【公开事件·审计报告】 | 2014 | Netflix Ubuntu EC2 `xen` 时钟源占 32.1% CPU，切 `tsc` vDSO 降至 1.6%、写延迟降 43% |
| [SYS-06](./06-numa-pcie-iommu.md) | 5.1 | 【公开事件·审计报告】 | 2010 | Jeremy Cole MySQL 双路 NUMA Swap Insanity：Node 0 30.45 GB、swapcache 13.81 GB（见 ②） |
| [SYS-07](./07-kvm-qemu-memory.md) | 5.1 | 【公开事件·审计报告】 | 2021 | Project Zero `CVE-2021-29657` KVM AMD SVM 嵌套虚拟化 `vmcb12` TOCTOU 逃逸 |
| [SYS-08](./08-virtio-vfio-offload.md) | 5.3 | 【公开事件·审计报告】 | 2023 | Cloudflare Linux TAP / `virtio_net_hdr`：无卸载 320k–500k pps vs 卸载 2.7 Mpps |
| [SYS-09](./09-boot-kpatch-kdump.md) | 5.1 | 【公开事故】 | 2024 | CrowdStrike 2024-07-19 291 号通道文件致约 850 万台 Windows 启动循环崩溃（见 ⑭） |
| [SYS-09](./09-boot-kpatch-kdump.md) | 5.2 | 【公开事故】 | 2023 | Datadog 2023-03-08 跨云多区中断：Ubuntu `systemd` 自动升级冲掉 Cilium 路由规则 |
| [SYS-10](./10-linux-namespaces.md) | 5.1 | 【厂商公告】 | 2019 | `CVE-2019-5736` `runc` 经 `/proc/self/exe` 覆写宿主机二进制容器逃逸（见 ⑤） |
| [SYS-11](./11-cgroups-v2-psi.md) | 5.1 | 【公开事件·审计报告】 | 2019 | Indeed 定位 Linux 4.18+ CFS Quota 跨核过早节流（`de53fd7aedb1`）：最差延迟 >2 s 降至 30 ms（见 ⑥） |
| [SYS-11](./11-cgroups-v2-psi.md) | 5.3 | 【公开事故】 | 2021 | Shopify KateSQL 约 5 万僵尸 `mem_cgroup` 拖垮 GKE 节点：启动延至 10–30 min |
| [SYS-12](./12-overlayfs-oci-cri.md) | 5.2 | 【公开事件·审计报告】 | 2021 | `containerd#6077` 复用活跃 OverlayFS `upperdir`/`workdir` 致容器只读/文件缺失 |
| [SYS-13](./13-sandbox-microvm.md) | 5.1 | 【公开事故】 | 2022 | Dirty Pipe（`CVE-2022-0847`）越权覆写只读页缓存，共享内核容器面临越界风险（见 ⑨） |
| [SYS-13](./13-sandbox-microvm.md) | 5.2 | 【厂商公告】 | 2021 | Docker 20.10.10 默认 seccomp 对 `clone3` 返回 `EPERM` 阻断 `glibc 2.34+` 回退 |
| [SYS-14](./14-k8s-scheduler-numa.md) | 5.1 | 【公开事故】 | 2019 | Grafana Labs 2019-07-19 Cortex 停服 26 min：默认 `PriorityClass` 抢占生产 Ingester |
| [SYS-15](./15-kubelet-qos-eviction.md) | 5.1 | 【公开事件·审计报告】 | 2017 | Kubernetes `#43916`：`active_file` 计入 `workingSet` 扣减可用内存触发提前驱逐 |
| [SYS-16](./16-colocation-isolation.md) | 5.2 | 【厂商公告】 | 2022 | Meta TMO（ASPLOS '22）：PSI + `Senpai` 卸载冷内存，每台服务器省 20%–32% 总内存 |
| [SYS-17](./17-cloud-native-storage.md) | 5.1 | 【厂商公告】 | 2026 | Cloudflare（2026）Atlantis StatefulSet `fsGroupChangePolicy` 改 `OnRootMismatch`：重启 30 min 降至约 30 s |
| [SYS-18](./18-ai-node-architecture.md) | 5.2 | 【公开事故】 | 2022 | Meta OPT-175B（992 卡 A100）两月轮换逾 100 台宿主机、≥35 次人工重启与 70+ 次自动重启 |
| [SYS-19](./19-ai-storage-checkpoint.md) | 5.1 | 【厂商公告】 | 2026 | Meta AI 存储重构：多层元数据数百 ms 尾延改 ZippyDB O(1) 查找 + Owl 80% 命中缓存 |
| [SYS-20](./20-gpu-cluster-sre.md) | 5.1 | 【公开事故】 | 2024 | Meta Llama 3 405B 16,384 卡 H100 54 天 419 次意外中断：硬件约 78%、6 起 SDC（见 ⑯） |
| [SYS-23](./23-fleet-kernel-os-upgrades.md) | 5.1 | 【公开事故】 | 2023 | Datadog 2023-03-08 多云多区无编排自动安全更新重启 `systemd-networkd` 致全网路由表清空 |
| [SYS-24](./24-fleet-time-sync-ptp-chrony-dst.md) | 5.1 | 【公开事件·审计报告】 | 2012 | Linux 2012-06-30 正闰秒 `hrtimer` 漏调 `clock_was_set()` 致高负载活锁（见 ①） |
| [SYS-24](./24-fleet-time-sync-ptp-chrony-dst.md) | 5.2 | 【公开事故】 | 2017 | Cloudflare 2017-01-01 `RRDNS` 闰秒回拨墙钟产生负差值触发 Go `rand.Int63n` Panic，持续约 6 h |

---

## 第 5 章 · Runbook：系统级值班交接、容量巡检与变更上线总校验机制清单

线上 `P0/P1` 故障复盘必须按五步流程转化为自动化校验与混沌回归题，将前 60 秒保现场规范与 18 起事故防线固化进机器脚本：

![把线上故障转化为准入校验与季度演练的五步防御完整链路](assets/21-system-runbook-index/fig-09.svg)

以下 12 条全局系统 SRE 总校验机制清单用于新节点交付准入、内核/运行时变更核验及季度巡检：

- [ ] **1. 只读探针包与全栈帧指针就绪核验**：抽检 `which perf bpftrace iostat mpstat pidstat lsof` 及 `perf record -F 99 -a -g -- sleep 1`。判据：工具 100% 预装，非 `[unknown]` 有效栈帧 > 95%；Fedora 38 / Ubuntu 24.04 开 FP，JVM 加 `-XX:+PreserveFramePointer`。处置：缺失项补入 OS Golden Image 构建校验机制（见 `SYS-05`）。
- [ ] **2. 时钟源 `tsc` 与闰秒平滑核验**：查 `current_clocksource` 与 `chronyc tracking`。判据：100% 为 `tsc`（严禁退化至 `hpet`），Chrony 启用 `leapsecmode slew`。处置：退化节点立即排空修 BIOS TSC 同步或启动参数（见 `SYS-05`）。
- [ ] **3. 大内存脏页字节水线与 NUMA 基线审计**：对 `>= 64 GiB` 主机查 `sysctl vm.dirty_background_bytes vm.dirty_bytes vm.zone_reclaim_mode vm.overcommit_memory`。判据：后台 256–512 MiB、同步 `<= 2 GiB`、`zone_reclaim_mode == 0` 且未误设 `overcommit_memory == 2`。处置：百分比水线节点统一收敛为字节硬水线（见 `SYS-03/04/06`）。
- [ ] **4. 启动 `nofail`、自动回退与 `kdump` 实测**：核查 `/etc/fstab`、`kdumpctl status` 与 `crashkernel`。判据：非根盘 100% 带 `nofail`；`kdump` `operational` 且转储盘余量 > 3x；配齐 `softlockup_panic=1`、`hardlockup_panic=1`、`kernel.panic=10`。处置：未达标补 `crashkernel=512M` 并演练（见 `SYS-09`）。
- [ ] **5. Kubelet 与 `containerd` cgroup v2 驱动及预留对齐**：比对两端 `systemd` 驱动配置与 `Node Allocatable`。判据：100% 统一 `systemd` + cgroups v2，`systemReserved`/`kubeReserved` 与 `memory.available<500Mi` 驱逐水线完整。处置：驱动混用节点排空重装（见 `SYS-11/12/15`）。
- [ ] **6. 在线服务 CFS 节流率与 `oom.group=1` 巡检**：扫在线容器 `cpu.stat` 与 `memory.oom.group`。判据：高峰 `nr_throttled / nr_periods < 1%`；多进程容器 `memory.oom.group == 1`（K8s 1.28+，cgroup v2）。处置：节流服务去 CPU `limits`；多 Worker 容器开原子 OOM 并修 `PID 1`（见 `SYS-10/11/15`）。
- [ ] **7. 容器根盘 OverlayFS、Inode 与孤儿句柄巡检**：查块容量、`df -i`、`lsof +L1` 与 `/proc/1/mountinfo`。判据：块与 Inode < 80%，孤儿句柄 `< 2 GiB`，`mountinfo < 2,000` 行。处置：触发镜像 GC、修日志轮转并配 `ephemeral-storage` 限额（见 `SYS-04/10/12`）。
- [ ] **8. 多租户不可信负载微虚机沙箱审计**：扫外部代码与 AI Agent Namespace 的 `RuntimeClass`。判据：100% 绑定 `kata` 或 `firecracker`，零特权共享内核 `runc` 容器。处置：违规负载阻断准入迁入微虚机池（见 `SYS-13`）。
- [ ] **9. 混部节点 PSI 熔断与 RDT 隔离核验**：查混部主机 `pqos -s` 与压制守护进程。判据：离线组受 LLC/MBA 硬件限额约束，PSI `full avg10 > 5%` 时 2 s 内自动压制离线任务。处置：隔离失效节点切回纯在线模式（见 `SYS-16`）。
- [ ] **10. 集群调度吞吐、反亲和与雪崩驱逐熔断校验机制**：审 `PodAntiAffinity` 与 `--unhealthy-zone-threshold`。判据：调度排队 P99 < 100 ms，禁跨大域对称强反亲和，0.55 失联停驱逐阈值生效。处置：强反亲和改 `PodTopologySpread`（见 `SYS-12/14`）。
- [ ] **11. AI 节点拓扑亲和、PCIe 带宽与 Xid 自愈验收**：跑 `nvidia-smi topo -m`、`dcgmi health -c` 与 `lspci` `LnkSta`。判据：卡网同 Socket `PIX/PXB` 且满速 `Gen5 x16`；捕获 `Xid 79 / 48 / 95` 或持续 `> 83 °C` 降频时 60 s 内自动 Cordon 摘除。处置：降速或故障卡自动打污点送修（见 `SYS-18/20`）。
- [ ] **12. 内核、驱动与系统配置四级灰度校验**：审内核、`kpatch`、安全 Agent、CSI/CNI 与 `sysctl` 变更单。判据：严禁全网秒级直推 `Ring 0` 动态规则；须走「混沌台 → 1% 金丝雀 24 h → 单 AZ 20% → 分批滚动」且带断网本地自动回退。处置：无灰度与本地回退预案一律驳回（见 `SYS-09`）。

## 延伸阅读

- [SYS-00｜索引｜SRE-System：地图、篇目与阅读路径](./README.md)：回到全书五层架构总图与按岗位定制的学习路线。
- [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：对排障定界后的容量瓶颈用 `tools/arith.py` 做精确复算，覆盖锁扩展上限、脏页排空、EPT 开销与 Checkpoint 最优间隔。

## 参考文献

[1] Brendan Gregg. Linux Performance Analysis in 60,000 Milliseconds. Netflix TechBlog (2015) [https://netflixtechblog.com/linux-performance-analysis-in-60-000-milliseconds-accc10403c55](https://netflixtechblog.com/linux-performance-analysis-in-60-000-milliseconds-accc10403c55)

[2] Brendan Gregg. The USE Method: Utilization, Saturation, and Errors (2013) [https://www.brendangregg.com/usemethod.html](https://www.brendangregg.com/usemethod.html)

[3] Johannes Weiner. PSI - Pressure Stall Information. Linux Kernel Documentation (2018) [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

[4] NVIDIA Corporation. Xid Errors (2024) [https://docs.nvidia.com/deploy/xid-errors/index.html](https://docs.nvidia.com/deploy/xid-errors/index.html)

[5] Linux Kernel Documentation. Documentation for /proc/sys/vm/ (dirty_ratio, overcommit_memory, drop_caches) (2024) [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[6] Dawn Chen & Yu-Ju Hong. Kubelet: Pod Lifecycle Event Generator (PLEG) Design Proposal (Kubernetes SIG-Node, 2016) [https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)

[7] Alexandru Agache et al. Firecracker: Lightweight Virtualization for Serverless Applications (USENIX NSDI, 2020) [https://www.usenix.org/conference/nsdi20/presentation/agache](https://www.usenix.org/conference/nsdi20/presentation/agache)

[8] Kubernetes SIG-Scheduling. Scheduler Performance Tuning (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduler-perf-tuning/)

[9] Kubernetes SIG-Node. Node-pressure Eviction (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

[10] Kubernetes Authors. kubelet: use the cgroup aware OOM killer if available (kubernetes/kubernetes#117793, v1.28, 2023; the singleProcessOOMKill opt-out followed in #126096, v1.32) [https://github.com/kubernetes/kubernetes/pull/117793](https://github.com/kubernetes/kubernetes/pull/117793)

[11] Jonathan Corbet. Leaping seconds and looping servers (LWN.net, 2012) [https://lwn.net/Articles/504744/](https://lwn.net/Articles/504744/)

[12] Jeremy Cole. The MySQL "Swap Insanity" Problem and the Effects of the NUMA Architecture (2010) [https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/](https://blog.jcole.us/2010/09/28/mysql-swap-insanity-and-the-numa-architecture/)

[13] Jean-Pierre Lozi, Baptiste Lepers, Justin Funston, Fabien Gaud, Vivien Quéma & Alexandra Fedorova. The Linux Scheduler: a Decade of Wasted Cores (ACM EuroSys, 2016) [https://doi.org/10.1145/2901318.2901326](https://doi.org/10.1145/2901318.2901326)

[14] Jonathan Corbet. The current state of kernel page-table isolation (LWN.net, 2017) [https://lwn.net/Articles/741878/](https://lwn.net/Articles/741878/)

[15] Aleksa Sarai (crediting Adam Iwaniuk & Borys Popławski). CVE-2019-5736: runc container breakout (all versions) (Openwall oss-security, 2019) [https://www.openwall.com/lists/oss-security/2019/02/11/2](https://www.openwall.com/lists/oss-security/2019/02/11/2)

[16] Dave Chiluk. sched/fair: Fix low cpu usage with high throttling by removing expiration of cpu-local slices (Linux Kernel Commit de53fd7aedb1, 2019) [https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=de53fd7aedb100f03e5d2231cfce0e4993282425)

[17] Jonathan Corbet. Dentry negativity (LWN.net, 2020) [https://lwn.net/Articles/814535/](https://lwn.net/Articles/814535/)

[18] Marek Majkowski. Conntrack tales — one thousand and one flows. Cloudflare Blog (2020) [https://blog.cloudflare.com/conntrack-tales-one-thousand-and-one-flows/](https://blog.cloudflare.com/conntrack-tales-one-thousand-and-one-flows/)

[19] Max Kellermann. The Dirty Pipe Vulnerability (CVE-2022-0847) (2022) [https://dirtypipe.cm4all.com/](https://dirtypipe.cm4all.com/)

[20] Daniel Sturman et al. Roblox Return to Service (Roblox Newsroom, 2022) [https://about.roblox.com/newsroom/2022/01/roblox-return-to-service-10-28-10-31-2021](https://about.roblox.com/newsroom/2022/01/roblox-return-to-service-10-28-10-31-2021)

[21] Fedora Project. Changes/fno-omit-frame-pointer: Enable Frame Pointers by Default in Fedora 38 (2023) [https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer](https://fedoraproject.org/wiki/Changes/fno-omit-frame-pointer)

[22] Brendan Gregg. The Return of the Frame Pointers (2024) [https://www.brendangregg.com/blog/2024-03-17/the-return-of-the-frame-pointers.html](https://www.brendangregg.com/blog/2024-03-17/the-return-of-the-frame-pointers.html)

[23] CrowdStrike Inc. External Technical Root Cause Analysis — Channel File 291 Incident (2024) [https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)

[24] Peter H. Hochschild et al. (Google). Cores That Don't Count (ACM HotOS, 2021) [https://doi.org/10.1145/3458336.3465297](https://doi.org/10.1145/3458336.3465297)

[25] Harish Dattatraya Dixit et al. (Meta). Silent Data Corruptions at Scale (arXiv:2102.11245, 2021) [https://arxiv.org/abs/2102.11245](https://arxiv.org/abs/2102.11245)

[26] Aaron Grattafiori, Abhimanyu Dubey et al. (AI @ Meta). The Llama 3 Herd of Models (arXiv:2407.21783, 2024) [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

---

上一篇：[SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md) · [目录](./README.md) · 下一篇：[SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)
