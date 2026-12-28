# SYS-23｜硬件与虚拟化｜万台宿主机 OS 与内核大版本原地升级：驱逐预算、kexec 切换与无感灰度回滚

> 在 10,000 台规模的裸金属 Kubernetes、KVM 虚拟化、有状态存储与 GPU 集群中跨大版本原地升级操作系统与 Linux 内核，成败取决于四道可量化的工程边界：受 `PodDisruptionBudget` 与可用区容量余量双约束的波次并发上限、把单机重启黑洞从 330 s 压至 25 s 的 `kexec` 与 KVM 脏页收敛控制、叠加 A/B 不可变根分区与 IPMI 180 s 硬件看门狗的 9.0 min 自动回退，以及基于双样本统计功效与泊松暴露量的百台 24 h 浸泡校验。
> 本篇承接单机启动链路与热补丁（见 [SYS-09](./09-boot-kpatch-kdump.md)）、KVM 内存虚拟化（见 [SYS-07](./07-kvm-qemu-memory.md)）、cgroup v2（见 [SYS-11](./11-cgroups-v2-psi.md)）与节点驱逐（见 [SYS-15](./15-kubelet-qos-eviction.md)），从单机视角跃升至万台机群的编排、统计验证与回滚工程。文中算例均可由配套脚本 `calc/23.py` 复算，公开文档与数据核对于 2026 年 12 月。

## 核心结论

- **万台宿主机升级工期由「并发上限 × 排空追平耗时」主导，`kexec` 缩短的是单机黑洞窗口，无法消除有状态池的副本同步瓶颈**。在 4 个可用区（AZ）、每区 2,500 台的 10,000 台算例中，受每区 8% 容量余量（200 台）与业务 PDB 5% `maxUnavailable`（125 台）取小值约束，单 AZ 有效并发锁死在 125 台。叠加 1→10→100→500→1,000 台五级金丝雀（共 1,611 台、累计 5.0 天浸泡）后，无状态池单 AZ 串行按 5% 并发从冷重启（POST 中值 330 s，离线 600 s）切换为 `kexec`（中值 25 s，离线 295 s），单机重启黑洞缩短 92.4%（提速 13.2 倍），全网工期从 8.5 天压至 7.8 天 [[1]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/) [[2]](https://docs.kernel.org/admin-guide/kdump/kdump.html)。有状态存储池（排空加副本追平 1,800 s、单 AZ 并发 1% 即 25 台/批）即便启用 `kexec`，总工期仍达 37.8 天（冷重启 41.4 天）。
- **KVM 宿主机无感升核依赖 Pre-copy 热迁移，脏页速率逼近迁移带宽墙即非线性发散**。按 128 GiB 内存虚拟机与 2.0 GiB/s 有效迁移带宽算例，脏页速率 $`R_{\text{dirty}}`$ 从 0.2 GiB/s 升至 1.8 GiB/s 时，收敛耗时 $`T_{\text{mig}} = M / (B_{\text{net}} - R_{\text{dirty}})`$ 从 71.1 s 陡增至 640.0 s；达 2.2 GiB/s 则无法满足 300 ms 停机阈值（剩余脏页 $`\le 0.60\text{ GiB}`$ 即 614.4 MiB），须切换 `auto-converge` 降频 40%（脏页压至 1.32 GiB/s，188.2 s 收敛）或在一轮 64.0 s 预拷贝后转入 `post-copy` [[3]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines) [[4]](https://doi.org/10.1145/1618525.1618528) [[5]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)。
- **跨大版本升级须用「A/B 不可变根分区 + `systemd-boot` 启动计数 + IPMI 看门狗」替代原地 `yum/apt` 覆盖，并强制硬件 SKU 分层金丝雀**。原地包管理升级在内核或 `glibc`/`systemd` 变更期崩溃只能靠串口或 PXE 重装（单机 RTO 45.0 min）；采用 `libostree`、Bottlerocket 或 Talos Linux 的 A/B 双槽位配合 180 s 启动期 BMC 看门狗，未达 `boot-complete.target` 即硬复位退回旧槽位，总 RTO 锁定 540 s（9.0 min）且用户态漂移为 0% [[6]](https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/) [[7]](https://ostreedev.github.io/ostree/introduction/) [[8]](https://github.com/bottlerocket-os/bottlerocket) [[9]](https://www.talos.dev/latest/introduction/what-is-talos/)。Wave 1 覆盖全量 `(CPU, NIC 固件, NVMe 固件, GPU SKU)` 元组并设 2.0% / 2 台自动熔断，可将潜伏固件 ABI 崩溃爆炸半径从 200 台（单 AZ 8.0%）压至 1–2 台（缩小 100 倍）。
- **10 台金丝雀只能截停启动即崩的硬故障，唯有百台 24 h 浸泡配合对照统计检验才能捕获静默回归与罕见 Oops**。面对 cgroup v1→v2 语义偏移、eBPF CO-RE/BTF 失效、CFS→EEVDF 尾延迟漂移、TCP 软中断增长、NVMe/XFS 抖动与 NVIDIA/OFED DKMS 失步六类静默回归 [[10]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[11]](https://docs.kernel.org/bpf/btf.html) [[12]](https://docs.kernel.org/scheduler/sched-eevdf.html)，在基线 P99 为 20.0 ms、机间标准差 3.0 ms 的服务上，10 台金丝雀在 90% 功效下仅能检出 $`\ge +4.84\text{ ms}`$（+24.2%），100 台对照试验（理论需 105 台/组）可将最小可检出偏移压至 +1.53 ms（+7.7%）；对发生率 $`\lambda = 0.002\text{ 次/(台}\cdot\text{h)}`$ 的罕见崩溃（万台折合 20 次/h、480 次/天），10 台 24 h 捕获率仅 38.12%，100 台 24 h（2,400 台·h）方越过 1,498 台·h 的 95% 线达到 99.18%。

本篇从万台宿主机变更工程切入全书四维度：执行与调度侧审视 PDB 排空、`kexec` 切换与 EEVDF 尾延迟；地址与容量侧核算 AZ 并发上限、KVM 128 GiB 脏页带宽墙与 cgroup v2 计费；持久化与吞吐侧剖析存储 1,800 s 追平瓶颈与 A/B 只读根树；隔离与防护侧贯通 SKU 分层、IPMI 180 s 看门狗自动回退与 GPU/RDMA 驱动锁步。内存用二进制 `MiB / GiB`，吞吐标明 `GiB/s` 或十进制 `Gbps`。

![万台宿主机升核靠波次编排、SKU 抽样与看门狗收敛](assets/23-fleet-kernel-os-upgrades/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与定量模型 | 首选观测与执行工具 |
|---|---|---|---|
| 第 1 章 · 机群吞吐与热迁移 | 万台宿主机升级要跑几天？`kexec` 与热迁移能省多少时间？ | PDB/AZ 并发取小、Cold POST vs `kexec`、$`T_{\text{mig}} = M/(B-R)`$ | `kubectl drain`、`kexec -s`、QMP `migrate` |
| 第 2 章 · 不可变根分区与回退 | 新核启动即 Panic 失联如何 9 min 无人值守自愈？ | `bootctl` 启动计数、A/B `libostree`/Bottlerocket、BMC 看门狗 | `bootctl`、`grub-reboot`、`ipmitool` |
| 第 3 章 · 静默回归与统计浸泡 | 新核能正常启动为何几小时后 P99 飙升或偶发 Oops？ | 六类内核回归矩阵、双样本 z 检验功效、泊松暴露捕获率 | `bpftool`、`perf`、`schedstat`、Prometheus |
| 第 4 章 · 高危僵局与异构锁步 | 遇 PDB 死锁、网卡 `kexec` 挂死或 GPU/OFED 失步怎么办？ | Raft 选主移交、按机型降级冷重启、预构建驱动镜像矩阵 | `kubectl get pdb`、`ibstat`、`dcgmi` |
| 第 5–6 章 · 事故复盘与 Runbook | 真实升级事故如何演变成雪崩？值班上线前核验哪 12 项？ | Datadog 路由清空复盘、SKU 盲区推演、12 项量化 Runbook | `systemd-analyze`、`dmesg`、`talosctl` |

---

## 第 1 章 · 万台宿主机升级吞吐模型：驱逐预算、kexec 切换与 KVM 热迁移收敛

在万台机群中，升级速度是一道受业务中断预算、可用区冗余余量、单机停机机制与金丝雀验证时间共同约束的调度优化题。

### 1.1 分层波次与可用区并发上限：PDB、AZ 余量与总工期算例

大规模集群普遍采用指数递增波次推进内核与 OS 升级：单台探针验镜像，10 台验多硬件 SKU，随后扩展至 1%、5%、10% 承接线上流量，最后进入稳态批处理。稳态阶段单批最大并发主机数 $`C_{\text{AZ}}`$ 取决于可用区余量与业务中断预算两道刚性上限的最小值 [[1]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)：

$$C_{\text{AZ}} = \min\!\Big(C_{\text{headroom}},\; C_{\text{PDB}},\; C_{\text{ops}}\Big)$$

其中 $`C_{\text{headroom}}`$ 为该 AZ 承接驱逐 Pod 或迁移 VM 的空闲算力折算主机数，$`C_{\text{PDB}}`$ 为受核心业务 `PodDisruptionBudget` 约束的同时可排空主机数，$`C_{\text{ops}}`$ 为人工设定的单批爆炸半径红线。

下面通过 `calc/23.py` 模型 1 的 10,000 台算例核算全网工期。设机群均匀分布在 4 个 AZ（每区 2,500 台），每 AZ 预留 8% 余量（$`C_{\text{headroom}} = 200`$ 台），在线无状态服务 PDB 允许同故障域最多 5% 实例不可用（$`C_{\text{PDB}} = 125`$ 台），故单 AZ 有效并发锁死为 $`C_{\text{AZ}} = \min(200, 125) = 125`$ 台。五轮金丝雀（Wave 0–4）依次覆盖 1、10、100（全网 1%，4 AZ × 25）、500（5%，4 AZ × 125）与 1,000 台（10%，每 AZ 250 台拆成两批 125 台），每轮浸泡 24 h，合计覆盖 1,611 台并消耗 120.0 h（5.0 天）固定历时；余下 8,389 台进入稳态批处理，按每日 8.0 h 变更窗推进，批间附加 900 s（15 min）健康复核。

单台主机离线维护周期 $`T_{\text{node}} = T_{\text{drain}} + T_{\text{reboot}} + T_{\text{ready}}`$。无状态宿主机前置镜像在业务在线期静默就绪（0 s 离线）；`kubectl drain` 耗时 $`T_{\text{drain}} = 180\text{ s}`$，新核拉起 `kubelet` 与 DaemonSet 就绪耗时 $`T_{\text{ready}} = 90\text{ s}`$ [[13]](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/)。物理冷重启下，512 GiB–1 TiB 服务器 POST 内存训练耗时 240–420 s（中值 330 s），单机离线 600 s（单批 1,500 s）；改用 `kexec`（15–35 s，中值 25 s），单机离线压至 295 s（单批 1,195 s）。有状态存储或数据库池排空加副本追平需 $`T_{\text{drain}} = 1{,}800\text{ s}`$，且受重平衡带宽约束单 AZ 仅允许 1%（25 台/批）并发。

![并发上限决定无状态池工期，有状态池卡在副本追平](assets/23-fleet-kernel-os-upgrades/fig-02.svg)

| 升级策略与资源池（10,000 台算例） | 单批并发数 | 单机离线窗口 | 单批总周期 | 稳态批次数 | 稳态执行时长 | 总日历工期（含 5.0 d 金丝雀） |
|---|---:|---:|---:|---:|---:|---:|
| 无状态池 · 冷重启 · 单 AZ 1% | 25 台/批 | 600 s | 1,500 s | 336 批 | 140.0 h (17.5 d) | 22.5 天 |
| 无状态池 · 冷重启 · 单 AZ 5% PDB 上限 | 125 台/批 | 600 s | 1,500 s | 68 批 | 28.3 h (3.5 d) | 8.5 天 |
| 无状态池 · `kexec` · 单 AZ 5% PDB 上限（推荐） | 125 台/批 | 295 s | 1,195 s | 68 批 | 22.6 h (2.8 d) | 7.8 天 |
| 无状态池 · `kexec` · 4 AZ 并行 5% | 500 台/批 | 295 s | 1,195 s | 17 批 | 5.6 h (0.7 d) | 5.7 天 |
| 有状态存储池 · 冷重启 · 单 AZ 1% | 25 台/批 | 2,220 s | 3,120 s | 336 批 | 291.2 h (36.4 d) | 41.4 天 |
| 有状态存储池 · `kexec` · 单 AZ 1% | 25 台/批 | 1,915 s | 2,815 s | 336 批 | 262.7 h (32.8 d) | 37.8 天 |

这组算例揭示了三条机群工程规律：

1. **提高并发上限对工期的杠杆远大于缩短重启本身**：把无状态池单 AZ 并发从 1%（25 台）提升至 PDB 允许的 5%（125 台），即便仍用冷重启，工期也从 22.5 天砍至 8.5 天（缩减 62.2%）；在 5% 并发下换用 `kexec` 仅再省 0.7 天（8.5→7.8 天）。`kexec` 的核心价值在于把单机离线窗口缩短 50.8%（纯重启中断缩短 92.4%），压低维护期间叠加二次故障的概率。
2. **跨 AZ 并行提速边际有限，同步失效风险陡增**：4 AZ 并行 5%（500 台/批）只比单 AZ 串行（125 台/批）少 2.1 天（7.8→5.7 天），因为 5.0 天金丝雀浸泡已是刚性下界；一旦潜伏缺陷在跨 AZ 并行窗口爆发，四区同时丧失 5% 算力，失去跨 AZ 切流逃生余地。生产默认应锁死单 AZ 串行推进。
3. **有状态存储池瓶颈在于重平衡而非固件自检**：排空加副本追平高达 1,800 s 时，`kexec` 省下的 305 s 仅占单机周期的 13.7%，全网仍需 37.8 天。压缩有状态池工期须靠「带租约快速重启」（如存储开启 `noout` 配合 `kexec` 25 s 闪断，在重平衡触发前重返集群并仅追平 25 s 增量 WAL）。

### 1.2 冷重启与 kexec 的工程边界：验签、DMA 残留与热补丁分工

将 [SYS-09](./09-boot-kpatch-kdump.md) 拆解的单机 `kexec` 推广至万台异构机群，须守住三道边界 [[2]](https://docs.kernel.org/admin-guide/kdump/kdump.html) [[14]](https://man7.org/linux/man-pages/man2/kexec_load.2.html)：

1. **强制 `kexec_file_load(2)` 验签，封禁 `kexec_load(2)`**：传统 `kexec_load(2)` 允许用户态直接传入内存段，在启用 UEFI Secure Boot 或 Lockdown LSM 时构成绕过签名的缺口 [[14]](https://man7.org/linux/man-pages/man2/kexec_load.2.html)。生产内核应关闭 `CONFIG_KEXEC`，仅启用 `CONFIG_KEXEC_FILE=y` 与 `CONFIG_KEXEC_SIG_FORCE=y`，升级代理统一调 `kexec -s -l` 验签后加载。
2. **外设 `.shutdown()` 质量决定 `kexec` 稳定性**：冷重启由主板硬件拉低 PCIe `PERST#` 复位外设，而 `kexec` 依赖旧内核驱动 `.shutdown()` 停掉 DMA 与中断。旧固件 RoCE NIC、RAID 卡或 GPU 驱动一旦漏清在途 DMA，新核接管内存即可能被踩坏页表。Meta 在 LPC 2022 指出，规模化推行 `kexec` 须与硬件厂商逐代验证外设关停路径，且仍无法免除业务排空 [[15]](https://lpc.events/event/16/contributions/1199/)；部分边缘网络运营商因此在常规重启中禁用 `kexec`、仅留给 `kdump`。
3. **固件/微码变更与未认证机型走冷重启**：`kexec` 跳过 UEFI 固件与 ACPI 重建。编排器按决策矩阵路由：高危函数级 CVE 优先走 `livepatch`（0 ms 断连，受限于不可改全局结构体与 D 状态线程收敛 [[15]](https://lpc.events/event/16/contributions/1199/) [[16]](https://docs.kernel.org/livepatch/livepatch.html)）；通过 20 轮压测认证的机型纯内核升级走 `kexec -s`（25 s）；夹带 BIOS/BMC 固件、微码或未认证机型强制走冷重启（330 s）。

```bash
# 1. 预检内核是否强制启用签名校验版 kexec_file_load
$ grep -E 'CONFIG_KEXEC' /boot/config-$(uname -r)
CONFIG_KEXEC_CORE=y
# CONFIG_KEXEC is not set
CONFIG_KEXEC_FILE=y
CONFIG_KEXEC_SIG=y
CONFIG_KEXEC_SIG_FORCE=y

# 2. 业务在线期静默预加载目标内核（通过 -s 走 kexec_file_load 验签）
$ kexec -s -l /boot/vmlinuz-6.12.18-fleet \
    --initrd=/boot/initramfs-6.12.18-fleet.img \
    --reuse-cmdline

# 3. 完成 Pod 排空或 VM 迁出后，触发快速切核（跳过 POST，典型 15-35 s）
$ systemctl kexec
```

### 1.3 KVM 虚拟化宿主机热迁移脏页收敛模型与停机控制

对于承载公有云或私有云虚拟机的 KVM 宿主机，直接排空并重启意味着强制关停客户虚拟机，往往违反 SLA。Google Cloud 等超大规模云厂商通过实时热迁移（Live Migration）在宿主机内核、BIOS 与安全补丁维护期间将运行中的虚拟机平滑移出至同可用区健康宿主，把客户感知的停顿控制在亚秒级 [[17]](https://cloud.google.com/compute/docs/instances/live-migration-process)。

传统 Pre-copy 热迁移（详见 [SYS-07](./07-kvm-qemu-memory.md)）在虚拟机持续运行的同时，利用 KVM EPT 脏页位图迭代将修改过的内存页通过专用迁移网络发送至目标宿主 [[3]](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)。设虚拟机分配物理内存为 $`M`$，专用迁移网络有效吞吐为 $`B_{\text{net}}`$，虚拟机运行期间的平均脏页生成速率为 $`R_{\text{dirty}}`$。当 $`R_{\text{dirty}} < B_{\text{net}}`$ 时，每轮迭代后剩余未同步脏页按比例 $`\rho = R_{\text{dirty}} / B_{\text{net}}`$ 几何衰减，总迁移收敛时间近似满足：

$$T_{\text{mig}} = \frac{M}{B_{\text{net}} - R_{\text{dirty}}}, \qquad M_{\text{rem}} \le B_{\text{net}} \cdot T_{\text{downtime\_max}}$$

当剩余脏页集合缩小至停机预算上限 $`M_{\text{rem}}`$ 以下时，QEMU 暂停源端 vCPU，将最后一批脏页与设备寄存器状态一次性拷往目的端并恢复执行（Stop-and-Copy）。在 `calc/23.py` 模型 2 的算例中，设虚拟机内存 $`M = 128\text{ GiB}`$，宿主机配备独立 25 GbE 迁移网卡（扣除 TCP/TLS 加密与协议开销后有效带宽 $`B_{\text{net}} = 2.0\text{ GiB/s}`$，约 17.2 Gbps），SLA 要求最大停顿 $`T_{\text{downtime\_max}} = 0.30\text{ s}`$（300 ms），对应的最终停机拷贝门槛为 $`M_{\text{rem}} = 2.0 \times 0.30 = 0.60\text{ GiB}`$（614.4 MiB）。

![脏页速率逼近 2.0 GiB/s 时热迁移急剧发散](assets/23-fleet-kernel-os-upgrades/fig-03.svg)

| 虚拟机负载画像（128 GiB / 2.0 GiB/s 算例） | 脏页生成速率 $`R_{\text{dirty}}`$ | 净收敛速率 $`B_{\text{net}} - R_{\text{dirty}}`$ | Pre-copy 收敛状态 | 总迁移耗时 $`T_{\text{mig}}`$ |
|---|---:|---:|---|---:|
| 轻载 Web / 无状态 VM | 0.2 GiB/s | 1.80 GiB/s | 迅速收敛 | 71.1 s |
| 常规微服务 VM | 0.8 GiB/s | 1.20 GiB/s | 平稳收敛 | 106.7 s |
| 高频写入缓存 VM | 1.5 GiB/s | 0.50 GiB/s | 明显拖尾 | 256.0 s |
| 重度 OLTP 数据库 VM | 1.8 GiB/s | 0.20 GiB/s | 逼近带宽墙 | 640.0 s (10.7 min) |
| 超阈值内存计算 VM | 2.2 GiB/s | -0.20 GiB/s | 发散不收敛 | 永不收敛（$`\infty`$） |

从曲线斜率可以看到明显的非线性悬崖：脏页速率从 0.2 翻倍至 0.8 GiB/s 时，耗时只增加 35.6 s；但从 1.5 仅微增 0.3 GiB/s 到 1.8 GiB/s 时，净收敛带宽从 0.5 骤降到 0.2 GiB/s，耗时直接暴涨 2.5 倍至 640.0 s。一旦宿主机上混驻一台脏页速率 2.2 GiB/s 的内存计算或大内存数据库 VM，若编排器不做干预，整台宿主机排空将无限期卡死，拖垮整批升级进度。工程上必须按以下三阶策略处置高脏页虚拟机 [[4]](https://doi.org/10.1145/1618525.1618528) [[5]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)：

1. **开启 `multifd` 多通道并行与 `zstd`/XBZRLE 压缩**：单线程迁移容易受单核 CPU 与单 TCP 流限速，通过 QMP 启用 `multifd`（如 4–8 条并发 TCP 流）配 `zstd` 压缩，在内存页存在重复零块或文本结构时可把有效迁移吞吐等效放大 1.5–2.5 倍，优先把工作点拉回收敛区。
2. **启用 `auto-converge` 渐进式 vCPU 节流**：当连续两轮 Pre-copy 剩余脏页降幅不足 10% 时，QEMU 按步长向 Guest 注入休眠周期压低写内存速度 [[5]](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)。按模型 2 算例，对 2.2 GiB/s 负载施加 40% vCPU 节流后，脏页速率降至 1.32 GiB/s，净收敛速率恢复为 0.68 GiB/s，188.2 s 即可完成收敛；代价是迁移期间虚拟机内部计算吞吐同步下降 40%，须严格限定在非高峰变更窗触发。
3. **有限场景切换 `post-copy` 并防范网络闪断风险**：对极端写密集且不允许长时间降频的 VM，可先跑 1 轮全量 Pre-copy（耗时 $`128 / 2.0 = 64.0\text{ s}`$）将热页之外的大部分内存送达目的端，再瞬切目标端运行，未传页面在 Guest 缺页时经 `userfaultfd` 按需拉取 [[4]](https://doi.org/10.1145/1618525.1618528)。但 `post-copy` 切换后源端与目的端各持有一半有效内存状态，一旦迁移期间源宿主机崩溃或迁移网络断开，该虚拟机将直接丢失无法回滚，因此仅允许在冗余双上联专用迁移网且单 VM 具备应用层多副本保护时启用。此外，对于单机内存动辄 1–2 TiB、跨机迁出代价极高的超大规格虚拟机，业界正沿 Linux 6.16 合入的 Kexec HandOver（KHO）与 Live Update Orchestrator（LUO）方向演进，探索在本地 `kexec` 切核期间保留 `memfd` 客户内存页与设备句柄，从而在原地把宿主机升级停顿压至秒级以内。

```bash
# 通过 virsh / QMP 为高脏页 KVM 虚拟机启用 multifd、auto-converge 与 300 ms 停机上限
$ virsh migrate --live --p2p --persistent --undefinesource \
    --parallel --parallel-connections 8 \
    --comp-methods mt --auto-converge \
    --auto-converge-initial 20 --auto-converge-increment 10 \
    --bandwidth 2048 \
    vm-oltp-01 qemu+tls://kvm-host-042.internal/system

# 迁移过程中实时监控剩余脏页（remaining）与脏页速率（dirty-pages-rate）
$ virsh domjobinfo vm-oltp-01 --completed
```

---

## 第 2 章 · 原地升级与 A/B 不可变根分区：一次性切核、硬件看门狗与爆炸半径收敛

无人值守的万台数据中心里，新内核加载驱动时若在 `sshd` 与 `kubelet` 启动前批量 Panic，靠人工逐台接带外串口修复无异于灾难。升级架构必须把「失联自愈」做成纯硬件与引导器驱动的确定性机制。

### 2.1 三条系统交付与回退架构对比：为何必须淘汰原地包管理覆盖

跨大版本升级 OS（如 RHEL 8/Ubuntu 20.04 升至 RHEL 9/Ubuntu 24.04，或 Linux 5.15 升至 6.6/6.12）牵动内核、`initramfs`、`glibc`、`systemd` 与驱动栈联动变更。三条工程路线在回退速度与状态一致性上差异悬殊：

![A/B 不可变根分区靠看门狗实现 9 min 零漂移回退](assets/23-fleet-kernel-os-upgrades/fig-04.svg)

1. **路线 ①：传统原地包管理升级（`yum/dnf/apt` 覆盖根分区）**。直接在读写根文件系统上替换数千个包并重写 `/etc` 与 `/boot`。一旦断电、`dracut` 损坏 `initramfs` 或 `systemd` 冲突，既无原子回退点，也无法仅退内核还原已改写的 `glibc`。节点失联后只能靠 IPMI SOL 急救或 PXE 重装，按 `calc/23.py` 模型 3 算例，单机 RTO 高达 45.0 min（2,700 s）；批量失联时受 PXE 与 BMC 并发限制往往拖延数小时。
2. **路线 ②：同发行版内核升级 + `grub-reboot` / `bootctl --oneshot` + BMC 看门狗**。存量未改不可变根分区的节点若仅换核，可将新核设为非默认项并指定「仅下一次启动加载新核」 [[18]](https://www.freedesktop.org/software/systemd/man/latest/bootctl.html)，同时武装主板 IPMI 看门狗。新核崩溃触发硬复位后引导器自动读回旧核，自动回退 RTO 缩短至 540 s（9.0 min，提速 5.0 倍），但无法回退已原地覆写的用户态库。
3. **路线 ③：A/B 不可变根分区（`libostree` / Bottlerocket / Talos Linux）+ 自动启动评估（推荐）**。将内核、驱动、`/usr` 与运行时整体构建为只读、内容寻址或 `dm-verity` 校验镜像，磁盘划分对等 Slot A/B（或由 `libostree` 在 `/ostree/deploy/` 下维护两棵只读部署树，仅 `/var` 跨版本共享）[[7]](https://ostreedev.github.io/ostree/introduction/) [[8]](https://github.com/bottlerocket-os/bottlerocket) [[9]](https://www.talos.dev/latest/introduction/what-is-talos/)。在线静默写入空闲 Slot B 并设为一次性待验证槽位，重启通过健康检查后才提交为永久槽位；否则看门狗复位在 9.0 min 内退回完好 Slot A，用户态配置漂移为 0%。

### 2.2 `systemd-boot` 启动计数与 IPMI 硬件看门狗的自动回退时序

无人值守自动回退须串联引导器的「有限次尝试计数」与主板硬件的「失联强行复位」两个齿轮 [[6]](https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/) [[19]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html) [[20]](https://docs.kernel.org/watchdog/watchdog-api.html)。`systemd-boot` 自动启动评估在 EFI 引导项文件名编码剩余次数（如 `fleet-6.12.18+1.conf`）[[6]](https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/)；加载前先原子减一重命名为 `fleet-6.12.18+0-1.conf`，仅当网络、存储、`kubelet` 与控制面心跳均通过并触发 `systemd-bless-boot.service` 达成 `boot-complete.target`，才剥离后缀固化为永久槽位。为防止新核在驱动初始化阶段 Panic 或死锁黑屏，切核前必须由升级代理通过 IPMI 2.0 武装主板 BMC 看门狗（`kexec` 设 180 s，冷重启设 480–540 s 以覆盖最大 POST 耗时）[[19]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html)。

![新核启动失联 180 s 后由 BMC 复位退回旧槽位](assets/23-fleet-kernel-os-upgrades/fig-05.svg)

按上图时序核算单机自动回退 RTO（`calc/23.py` 模型 3）：控制面写入一次性 Slot B（`+1`）、启 180 s BMC 看门狗并切核；若 Slot B 驱动崩溃未达 `boot-complete.target`，满 180 s 后独立 BMC 拉低硬件复位引脚并记 SEL，节点经 330 s 冷 POST 清除硬件异常态，`systemd-boot` 见 Slot B 计数归零自动回落 Slot A，30 s 后旧系统就绪上报：

$$\text{RTO}_{\text{auto}} = 180\text{ s} + 330\text{ s} + 30\text{ s} = 540\text{ s} = 9.0\text{ min}$$

```bash
# 1. 使用 systemd-boot 为新槽位设置一次性启动，并在切核前武装 IPMI 硬件看门狗
$ bootctl list --json=short | jq '.[].id'
"fleet-6.6.52.conf"
"fleet-6.12.18+1.conf"
$ bootctl set-oneshot fleet-6.12.18+1.conf

# 2. 通过 IPMI 武装 180 s 启动看门狗（OS Load 阶段超时触发 Hard Reset；冷启场景调至 540 s）
$ ipmitool raw 0x06 0x24 0x04 0x01 0x00 0x10 0x08 0x07   # 1800 * 100ms = 180 s, Hard Reset
$ ipmitool mc watchdog reset
$ ipmitool mc watchdog get

# 3. 切入新核后，仅当节点健康自检与控制面心跳全部通过，才由 systemd-bless-boot 固化槽位并移交常规喂狗
$ systemctl status boot-complete.target systemd-bless-boot.service
$ bootctl status | grep -E 'Current Entry|Default Entry'
```

在传统 GRUB2 环境中，则须确认 `/etc/default/grub` 开启 `GRUB_DEFAULT=saved` 且 `/boot/grub2/grubenv` 位于支持 GRUB 原生写回的普通 ext4/XFS/FAT 分区（注意：若 `/boot` 位于 LVM/MDADM/Btrfs 加密卷上，GRUB2 引导阶段无法回写 `grubenv`，会导致 `grub-reboot` 退化为死循环重启）。上线前务必通过虚拟机或测试机实测「故意向新核传入 `panic=0` 与错误 `root=` 参数」，验证主板能否在 9.0 min 内自动回落并恢复 SSH 连通。

### 2.3 硬件 SKU 分层金丝雀与批次爆炸半径算例

运行数年的万台数据中心通常混杂多代 CPU 平台、4–6 款网卡型号与十余种 NVMe/RAID 固件版本。考虑 `calc/23.py` 模型 3 算例：全网 10,000 台（4 AZ × 2,500）中有 2,000 台（20%）搭载某旧版 25G/100G 网卡固件，与目标内核存在 ABI 冲突。

- **无 SKU 分层的随机金丝雀**：若 Wave 0–2 均抽中新机型，直到 Wave 4（1,000 台批次）才首次触及 200 台旧固件主机。按概率性崩溃（$`p_{\text{fail}} = 0.20`$）将瞬间失联 40 台；按确定性崩溃（$`p_{\text{fail}} = 1.00`$）将同时失联 200 台，吞掉单 AZ 8.0% 算力并吃光 8% 预设余量。
- **SKU 分层金丝雀 + 批次熔断**：Wave 1 选机前先按四元组 `(CPU_Model, NIC_PCI_ID + FW_Ver, NVMe_Model + FW_Ver, GPU_SKU)` 做等价类聚类，每元组至少抽中 1 台，并设两级硬熔断（单批启动失败率 $`> 2.0\%`$ 或绝对失败 $`\ge 2`$ 台即冻结晋级）。上述 ABI 缺陷在 Wave 1 触达第 1–2 台即被截停，爆炸半径锁死在 1–2 台（全网 0.02%），缩小 100 倍。

---

## 第 3 章 · 跨内核大版本的六类静默回归与金丝雀统计学浸泡校验

能拉起 `sshd` 与 `kubelet` 只代表通过浅层存活测试。跨大版本升级（如 Linux 5.15 升至 6.6/6.12）最危险的故障是「静默回归」：节点表面健康，承接高峰流量数小时后才出现尾延迟漂移、OOM 激增或低频内核 Oops。

### 3.1 绕过启动就绪探针的六类静默回归深度剖析

金丝雀阶段必须围绕六类高频回归布设专向遥测对比：

![六类内核静默回归绕过启动检查，须靠专向指标拦截](assets/23-fleet-kernel-os-upgrades/fig-06.svg)

1. **cgroup v1 向 cgroup v2 迁移的语义偏移**：Kubernetes 1.31 已将 cgroup v1 移入维护模式 [[21]](https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/)，升级现代 OS 常伴随切换统一层级 cgroup v2 [[10]](https://docs.kernel.org/admin-guide/cgroup-v2.html)（见 [SYS-11](./11-cgroups-v2-psi.md)）。老版 JVM/Go 读错路径会误判内存上限；v2 下 `memory.current` 统一计入内核 Slab 与页缓存并配合 `cgroup-aware OOM killer`，会令边缘容器提前 OOMKill；`cpu.shares` 到 `cpu.weight` 的二次映射也会改变混部争抢。专向指标盯容器 OOMKill 率与 PSI `some avg10`。
2. **eBPF CO-RE / BTF 与 Verifier 权限收紧失效**：BTF 与 CO-RE 虽消除了对内核头文件的强耦合 [[11]](https://docs.kernel.org/bpf/btf.html) [[22]](https://nakryiko.com/posts/bpf-core-reference-guide/)，但跨大版本内核删改结构体字段（如 `task_struct`/`sk_buff`）且 Agent 漏写 `bpf_core_field_exists()`，或 Verifier 收紧指针与 Helper 校验，仍会致 CNI 策略或安全观测探针静默降级。须在 `boot-complete.target` 前比对 `bpftool prog list` 与预期探针清单。
3. **调度器从 CFS 切换至 EEVDF 的尾延迟漂移**：Linux 6.6 起以 EEVDF 取代 CFS [[12]](https://docs.kernel.org/scheduler/sched-eevdf.html)（见 [SYS-02](./02-process-scheduler.md)），取消旧启发式 `sched_latency_ns` 并按虚拟截止时间分配切片。混部短时微突发 RPC 与计算批处理时，平均 CPU 稳定却常现 `/proc/schedstat` `runq` 等待与服务 P99 上漂 5–15%。
4. **TCP 与网络协议栈默认值变更**：跨代内核若调整拥塞控制默认值、GRO/TSO 分片合并、NAPI 预算或 conntrack 锁路径，会在晚高峰百万 PPS 时暴露 `ksoftirqd` 软中断 CPU 上涨 2–5 个百分点与 `TcpRetransSegs` 抬升。
5. **文件系统（XFS / ext4）与 NVMe `blk-mq` / `io_uring` 抖动**：队列映射、I/O 调度策略或 `io_uring` 默认行为变更（见 [SYS-04](./04-vfs-block-nvme.md)）会在高队列深度随机写节点引发 NVMe I/O P99 毛刺或 `I/O tag timed out` 复位日志。
6. **NVIDIA GPU 与 Mellanox OFED 闭源驱动 DKMS 失步**：内核 ABI（KABI）变更常致主机本地 DKMS 编译闭源内核模块（`nvidia.ko`、`nvidia-peermem.ko`、`mlx5_core.ko`）失败或与固件失配 [[23]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)。此类主机表面可正常启动，却在接流后出现 `nvidia-smi` 掉卡、NVLink 降级为 PCIe 或 RDMA RoCE 回退为普通 TCP，使训练集群吞吐腰斩。

```bash
# 节点升核后自动化健康验收脚本（在 boot-complete.target 之前执行，任一失败即拒绝对外接流）
# 1. 核验 cgroup v2 统一层级与 PSI 就绪
$ stat -fc %T /sys/fs/cgroup/ && test -r /proc/pressure/memory
cgroup2fs

# 2. 核验核心 eBPF 探针全部加载无降级且内核 BTF 可读
$ test -r /sys/kernel/btf/vmlinux && bpftool prog list -j | jq 'length'

# 3. 核验 dmesg 无新增内核 Oops / BUG / Call Trace / NVMe 超时 / 驱动加载失败
$ dmesg -T --level=emerg,alert,crit,err | grep -E 'BUG:|Oops:|Call Trace|nvme.*timed out|NVRM: Xid'

# 4. 异构节点额外核验 GPU 与 RDMA 链路速率锁步（非异构池跳过）
$ nvidia-smi --query-gpu=name,driver_version,pcie.link.gen.current --format=csv,noheader
$ ibstat | grep -E 'State:|Physical state:|Rate:'
```

### 3.2 金丝雀浸泡期的双样本统计学功效模型

在 10 台金丝雀机器上目测曲线正常却在全网放量后触发 P99 告警，根源在于小样本信噪比不足。将金丝雀组与同 AZ、同机型旧核对照组各取 $`n`$ 台做双样本检验：设对照组均值为 $`\mu_0`$、机间标准差为 $`\sigma`$，捕获向坏偏移 $`\Delta`$，取单侧显著性 $`\alpha = 0.01`$（$`z_{1-\alpha} = 2.3263`$）与统计功效 $`1 - \beta = 0.90`$（$`z_{1-\beta} = 1.2816`$），每组最小样本量及最小可检出偏移（MDE）为：

$$n = \left\lceil 2 \left(\frac{(z_{1-\alpha} + z_{1-\beta})\,\sigma}{\Delta}\right)^2 \right\rceil, \qquad \Delta_{\min}(n) = (z_{1-\alpha} + z_{1-\beta})\,\sigma \sqrt{\frac{2}{n}}$$

按 `calc/23.py` 模型 4 算例，设核心 RPC 基线 P99 为 $`\mu_0 = 20.0\text{ ms}`$、机间标准差 $`\sigma = 3.0\text{ ms}`$、拦截红线 $`\Delta = +1.5\text{ ms}`$（+7.5%）：每组理论需 $`n = 105`$ 台。扫描各波次灵敏度可见，Wave 1（10 台/组）$`\Delta_{\min}(10) = +4.84\text{ ms}`$（+24.2%），对 7–15% 劣化近乎失明；25 台/组（单 AZ 1%）为 +3.06 ms（+15.3%）；Wave 2（100 台/组，全网 1%）压至 +1.53 ms（+7.7%），基本触达目标精度。自动化审批应采用同池对照 Welch t 检验 / Mann-Whitney U 检验，并在 Wave 2 跨过完整昼夜波峰后裁决晋级。

### 3.3 泊松稀有事件模型：量化罕见内核崩溃的浸泡暴露量

另一类静默回归是低频并发竞争诱发的内核 Oops 或 RCU Stall。设单机失效率 $`\lambda = 0.002\text{ 次/(台}\cdot\text{h)}`$（每 500 台·h 发生 1 次；推上 10,000 台即每小时 20 次、每天 480 次中断）。在泊松模型下，$`n`$ 台浸泡 $`T_{\text{soak}}`$ 小时累计暴露量 $`E = n \cdot T_{\text{soak}}`$，捕获至少 1 次崩溃的概率与 95% 置信度暴露门槛为：

$$P(\ge 1\text{ Oops}) = 1 - e^{-\lambda n T_{\text{soak}}}, \qquad E_{95} = \left\lceil \frac{-\ln(0.05)}{\lambda} \right\rceil$$

按模型 4 算例，95% 捕获需 $`E_{95} = 1{,}498`$ 台·h。对照各级波次 24 h 浸泡表现：

![百台浸泡 24 h 才以 99.2% 概率捕获罕见崩溃](assets/23-fleet-kernel-os-upgrades/fig-07.svg)

| 金丝雀波次（算例 $`\lambda = 0.002/\text{台}\cdot\text{h}`$） | 升级节点数 $`n`$ | 浸泡时长 $`T_{\text{soak}}`$ | 累计暴露量 $`E`$ | 至少捕获 1 次崩溃概率 | 漏网放行风险 |
|---|---:|---:|---:|---:|---:|
| Wave 0（单机探针） | 1 台 | 24 h | 24 台·h | 4.69% | 95.31% |
| Wave 1（10 台 SKU 采样） | 10 台 | 24 h | 240 台·h | 38.12% | 61.88% |
| Wave 2（100 台 / 全网 1%） | 100 台 | 24 h | 2,400 台·h | 99.18% | 0.82% |
| Wave 3（500 台 / 全网 5%） | 500 台 | 24 h | 12,000 台·h | 100.00% | < 0.01% |

两条曲线共同指向同一拐点：100 台 × 24 h（2,400 台·h）是从试探迈向放量的统计学分水岭。Wave 2 未满 2,400 台·h 且零新增 Oops 与显著尾延迟偏移前，禁止晋级 5% 或 10% 批次。

---

## 第 4 章 · 生产高危僵局解剖：PDB 排空死锁、kexec 挂死与异构节点驱动锁步

理想状态下，控制面按波次排空、切核、浸泡、晋级一气呵成；但在真实万台集群里，升级流水线常会在三类特定节点池上陷入停滞甚至诱发局部雪崩：被错误 PDB 锁死的有状态节点、对 `kexec` 不兼容的网卡/固件机型，以及强耦合内核 ABI 的 GPU 与 RDMA 计算池。

### 4.1 有状态 Pod PDB 死锁与分布式共识多数派保护

执行 `kubectl drain` 时，API Server 会调用 Eviction 子资源逐一校验每个受保护 Pod 所属的 `PodDisruptionBudget` [[1]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/) [[13]](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/)。一旦当前允许中断次数 `disruptionsAllowed == 0`，Eviction 接口返回 `429 Too Many Requests` 并阻塞排空流程。生产中最常见的三类 PDB 死锁如下：

1. **静态配置死锁**：业务只部署了 1 个副本，却配置了 `minAvailable: 1` 或 `maxUnavailable: 0`；或者 2 副本服务配了 `minAvailable: 2`。这类 PDB 在任何时刻的 `disruptionsAllowed` 恒为 0，升级编排器若无限重试将永远卡死在该节点。严禁运维脚本直接加 `--disable-eviction` 或强删 Pod 绕过校验——正确做法是在进入变更窗前 72 h 自动扫描全集群 `disruptionsAllowed == 0` 的静态违规 PDB，按规则分流：无状态服务发单要求业务扩至 $`\ge 2`$ 副本或将 `maxUnavailable` 放宽至 1；确属单点实例则转入业务方签字审批的离线维护窗队列。
2. **有状态集群降级引发的合法阻塞**：一个 3 副本的 etcd、ZooKeeper 或 Raft 数据库集群通常配置 `minAvailable: 2`（仅容许 1 个节点离线）。如果集群里已有 1 个副本因磁盘故障处于 `NotReady` 或正在同步快照，此时 `disruptionsAllowed` 合法地降为 0。此时强行绕过 PDB 驱逐第二个副本会直接丧失多数派（Quorum），造成整个存储集群不可写甚至脑裂。升级控制面必须识别「合法降级阻塞」，自动跳过该节点并把该节点归入延迟重试队列，待副本数恢复 3/3 且 WAL 同步延迟低于阈值后再重新排队。
3. **Leader 原地驱逐引发选主抖动**：即便 3 副本全部健康，直接驱逐 Raft Leader 或 MySQL 主库也会触发被动超时选主，带来数秒至数十秒写抖动。成熟的有状态升级编排应采用「应用协同排空（Cooperative Drain）」：通过节点维护标签（如 `node-maintenance.io/pending=true`）先通知数据库 Operator，由 Operator 主动执行优雅主从切换（Switchover）或迁出分片 Leader，待节点仅剩健康从副本后才放行 `drain` 与切核。

```bash
# 升核窗口前扫描全集群会导致排空死锁的 PDB（Allowed Disruptions == 0）
$ kubectl get pdb -A -o json | jq -r '
  .items[] | select(.status.disruptionsAllowed == 0) |
  [.metadata.namespace, .metadata.name, .status.currentHealthy, .status.desiredHealthy, .status.expectedPods] | @tsv'

# 协同排空：先打 Cordon 禁新调度，再按安全超时驱逐非 DaemonSet Pod（严禁对有状态池盲加 --disable-eviction）
$ kubectl cordon node-db-017
$ kubectl drain node-db-017 --ignore-daemonsets --delete-emptydir-data \
    --pod-selector='app.kubernetes.io/tier!=stateful-primary' --timeout=600s
```

### 4.2 kexec 网卡/固件挂死与按机型自动降级策略

多代服务器混部时，SR-IOV 网卡若在旧驱动 `.shutdown()` 中漏清 VF 映射，或部分主板跳过 POST 后未复位 NVMe 控制器，就会出现机型相关的 `kexec` 挂死。工程上通过「硬件能力画像 + 自动降级冷重启」化解：新机型与新固件须在灰度实验室跑通连续 20 轮 `kexec -s` 循环并校验打流、VF 重建与零 `dmesg` 报错，才在 CMDB 标记 `kexec_capable=true`；Wave 0/1 阶段凡某 `(Chassis_Model, NIC_FW)` 元组出现 1 例 `kexec` 外设丢失、DMA 错误或超时触发 BMC 复位，编排器自动将其降级为冷重启（330 s）并提单修固件，避免单一机型卡死全网升级。

### 4.3 GPU 与 RDMA 计算节点的内核—驱动—OFED 锁步发布

万卡 AI 集群（见 [SYS-20](./20-gpu-cluster-sre.md)）中，NVIDIA 内核模块（`nvidia.ko`、`nvidia-uvm.ko`、`nvidia-peermem.ko`）、Mellanox/NVIDIA OFED 栈（`mlx5_core`、`mlx5_ib`）与 NVSwitch Fabric Manager 须与目标内核符号表严格锁步 [[23]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)。严禁在生产节点运行在线 `dkms autoinstall`，落实三条规范：（1）在离线 CI 针对目标内核精确版本预编译并签名全部 GPU/OFED 模块，打入 A/B 不可变镜像或预编译 `driver-container` [[23]](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)；（2）与训练调度器联动，对齐异步 Checkpoint 落盘边界执行节点替换；（3）切核后强制跑通 `dcgmi diag -r 1`、`nvidia-smi topo -m` 校验 NVLink 无降级及 `ibstat` 校验全部 400G RoCE/IB 端口满速 `Active`，任一项异常即打污点禁调度。

### 4.4 升级异常三路分流处置树与紧急全局熔断

触发批次告警（启动失败率超过 2.0%、批内失败达到 2 台、P99 显著偏移或新增 Oops）时，值班 SRE 先拉下全局暂停开关，再按三路分流树精准处置：

![升核遇 PDB 死锁、kexec 挂死或驱动失步三路分流](assets/23-fleet-kernel-os-upgrades/fig-08.svg)

紧急回退须分阶段执行：切入 Slot B 尚未固化 `boot-complete` 的崩溃节点由 IPMI 看门狗在 9.0 min 内自动回落 Slot A；已运行数小时、浸泡期暴露静默回归的已提交波次（如 Wave 2 百台），则沿同规格 PDB 限流逆向执行「排空 → `bootctl` 指回 Slot A → `kexec`（25 s）切回」，严禁取消并发限流导致百台同时重启酿成二次雪崩。

---

## 第 5 章 · 集群级升级故障复盘

以下复盘三起覆盖真实公开事件与典型机群推演的系统级升级故障，拆解缺乏波次编排、SKU 盲区与热迁移发散如何把常规维护放大为可用区乃至全网级中断。

### 5.1 【公开事故】2023 年 3 月 Datadog 多区域自动安全更新重启 `systemd-networkd` 致全网路由表清空

事件经过与公开根因：2023 年 3 月 8 日 06:03 UTC 起，Datadog 横跨多云平台的 US1、EU1、US3、US4 与 US5 区域同时陷入大规模网络连通性中断，直到次日 08:58 UTC 全区域服务才恢复正常 [[24]](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)。在 [SYS-09](./09-boot-kpatch-kdump.md) 从单机 `systemd` 启动机制视角剖析了其触发链；站在万台宿主机变更编排视角，这起事故是一份教科书级的反面教材：超过 90% 的节点已从 Ubuntu 20.04（`systemd v245`）升级到 Ubuntu 22.04（`systemd v249`，引入了启动时清空外部策略路由的新行为），却因为此前从未在容器网络就绪后原地重启过 `systemd-networkd` 而让隐患长期潜伏。3 月 7 日上游发布 `systemd` 安全更新后，各区域节点默认开启的 `unattended-upgrades` 在次日 06:00 UTC 窗口（仅 0–60 min 随机抖动）同步原地拉包并重启了 `systemd-networkd`，绕过所有区域隔离与金丝雀波次，在一小时内清空了多云多区域绝大多数节点的 Cilium 路由表 [[24]](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)。

机群升级教训：第一，生产宿主机必须彻底禁用 `unattended-upgrades`、`dnf-automatic` 等由单机定时器驱动的无编排原地自动更新，一切内核、OS 与系统守护进程变更必须收口至单一不可变镜像发布流水线；第二，跨地域与跨可用区之间必须设置强制的物理串行边界与最小浸泡间隔，严禁全球所有区域共用同一个 60 min 变更窗。

### 5.2 【示意】未做硬件 SKU 分层致 Wave 4 首遇旧网卡固件 ABI 崩溃，单批 200 台宿主机同时失联

场景还原（对应 `calc/23.py` 模型 3 算例）：某 10,000 台（4 AZ × 2,500）裸金属 Kubernetes 集群计划将内核从 Linux 5.15 LTS 原地跨代升级至 6.6 LTS。团队按 1→10→100→500→1,000 台设置了五级灰度，但选机策略仅按「负载最低优先」挑选，结果前四轮累计 611 台几乎全部落在了过去一年新采购的第四代服务器池（搭载新款 100G 网卡固件），全程零异常。进入 Wave 4（1,000 台）后，编排器首次纳入 200 台三年前采购的旧批次网卡机型。新内核对 IOMMU 页表映射的严格校验与该旧版网卡固件冲突，这 200 台主机在 `kexec` 切入新核 8 s 后加载网卡驱动时全部触发 `Kernel Panic`。由于此前为了「节省配置工作」既未配置 SKU 分层抽样，也未武装 IPMI 180 s 启动看门狗，200 台宿主机瞬间卡死在串口崩溃栈，直接打掉对应可用区 8.0% 的计算池（耗尽 8% AZ 余量），同时在线排空队列被阻塞，只能由十余名值班工程师花近两小时通过带外脚本逐批强制回退引导项并冷复位。

根因与加固：症结在于「选机抽样与硬件异构分布脱节」叠加「缺失无人值守看门狗自动回退」的复合失守。整改落地三项硬规矩：（1）Wave 1 选机按 `(CPU, NIC_FW, NVMe_FW, GPU)` 四元组强制全覆盖；（2）全网切核前强制启用 `systemd-boot` 启动计数 `+1` 与 IPMI 180 s 硬件看门狗，启动崩溃在 9.0 min 内自动回落旧槽位；（3）编排器按 `失败率 > 2.0%` 或 `失败台数 >= 2` 触发硬熔断，将同类硬件缺陷的爆炸半径缩小 100 倍至 1–2 台。

### 5.3 【示意】KVM 宿主机热迁移未启 `auto-converge` 遇高脏页数据库 VM 发散卡死变更窗

场景还原（对应 `calc/23.py` 模型 2 算例）：某 2,000 台 KVM 虚拟化集群升级宿主机内核，约定业务零停机，所有虚拟机经 25 GbE 独立迁移网（有效带宽 2.0 GiB/s）热迁至同 AZ 缓冲机后再执行 `kexec`。前两批承载普通微服务的宿主机（脏页速率 0.2–0.8 GiB/s）每台 128 GiB VM 仅 71.1–106.7 s 即迁完，进度极快。推进至承载核心 OLTP 与内存计算混部的宿主机时，单机上两台 128 GiB VM 持续产生 1.8–2.2 GiB/s 脏页。第一台 1.8 GiB/s VM 耗时 640.0 s 勉强收敛；第二台 2.2 GiB/s VM 因脏页速率持续高于 2.0 GiB/s 迁移带宽，在源宿主机与目的宿主机之间反复刷屏 Pre-copy 长达 90 min 始终无法落入 0.60 GiB（300 ms 停机）门槛，既占满目标机 25 GbE 迁移网卡拖慢同批次其他 15 台宿主机的迁出，又把整个 8 h 夜间变更窗彻底卡死。

根因与加固：编排器未对单 VM 热迁移设置脏页收敛监测与超限降级动作。整改措施：第一，迁移前先通过 `virsh domjobinfo` 采样 30 s 内存写速率，提前识别 $`R_{\text{dirty}} > 0.7 \times B_{\text{net}}`$ 的高脏页 VM 并将其调度至低峰时段独立排期；第二，对进入迁移后连续两轮剩余脏页降幅小于 10% 的 VM，自动激活 `multifd`（8 通道）与 `auto-converge`（将 2.2 GiB/s 降频 40% 至 1.32 GiB/s，188.2 s 内确定性收敛）；第三，设置单 VM 迁移超时上限 900 s，超时即优雅取消迁移并把该宿主机移出当前批次，防止一台「钉子户」虚拟机拖垮整批机群进度。

---

## 第 6 章 · 值班 Runbook 检查清单

启动万台规模 OS 与内核大版本升级前、波次推进中及紧急止血时，值班 SRE 必须逐项核对并保留以下 12 项量化记录：

- [ ] **1. 全局禁用单机无编排自动更新**：核查全网主机 `systemctl is-enabled unattended-upgrades apt-daily-upgrade.timer dnf-automatic.timer`。阈值：全部返回 `disabled` 或 `masked`，严禁任何非编排定时自动装包或静默重启守护进程。动作：在基础镜像打包阶段彻底移除自动更新定时器，统一收口至不可变镜像发布流水线。
- [ ] **2. 核算可用区并发上限与变更窗预算**：按 $`C_{\text{AZ}} = \min(C_{\text{headroom}}, C_{\text{PDB}}, C_{\text{ops}})`$ 复算每个 AZ 的最大并发主机数并运行 `calc/23.py` 校验总工期。阈值：单 AZ 并发绝不超过可用区余量（如 8%）与核心 PDB `maxUnavailable`（如 5%）两者之较小值，且默认锁定单 AZ 串行推进。动作：当 Wave 4 目标规模超过单 AZ 并发上限时，自动拆分为多轮合规子批执行。
- [ ] **3. 变更前 72 h 清零静态 PDB 死锁**：执行 `kubectl get pdb -A` 过滤 `.status.disruptionsAllowed == 0` 的工作负载清单。阈值：待升级节点池内因单副本或 `minAvailable=100%` 导致的静态死锁 PDB 数量为 0。动作：无状态服务协同扩副本或放宽 `maxUnavailable` 至 1；有状态集群接入应用协同排空，先主动转移主副本再放行 `drain`，严禁盲目加 `--disable-eviction`。
- [ ] **4. 强制硬件 SKU 四元组全覆盖抽样**：核验 Wave 1 候选机清单对全网 `(CPU_Model, NIC_PCI_ID+FW, NVMe_FW, GPU_SKU)` 等价类的覆盖率。阈值：硬件元组覆盖率达到 100%，每类至少包含 1 台生产流量承载节点。动作：若发现新增或孤立固件版本未进入 Wave 1，自动阻断审批并补齐代表节点后再启动灰度。
- [ ] **5. `kexec` 安全验签与机型白名单校验**：检查目标内核 `/boot/config-*` 中 `CONFIG_KEXEC_FILE=y`、`CONFIG_KEXEC_SIG_FORCE=y` 且关闭无验签 `CONFIG_KEXEC`，并比对 CMDB 机型 `kexec_capable` 标签。阈值：仅在通过 20 轮 `kexec -s` 压测认证的机型启用 25 s 快速切核；含 BIOS/微码变更或未认证机型全部走冷重启。动作：波次内任何机型出现 1 例 `kexec` 后外设丢失或 DMA 异常，自动将该机型降级为冷重启。
- [ ] **6. A/B 不可变槽位与 `bootctl` 一次性引导演练**：对非只读老旧系统优先迁至 `libostree`/Bottlerocket/Talos A/B 架构；演练阶段人为向测试机 Slot B 注入无效 `root=` 参数触发启动失败。阈值：节点在 180 s 看门狗超时后自动复位并回落 Slot A，总恢复 RTO $`\le 600\text{ s}`$（典型 540 s / 9.0 min），回退后用户态配置漂移为 0%。动作：若使用传统 GRUB2 `grub-reboot`，先验证 `/boot/grub2/grubenv` 所在分区可被引导器正常回写，否则改用 A/B 独立分区切换。
- [ ] **7. IPMI BMC 启动期看门狗超时阶梯对齐**：执行 `ipmitool mc watchdog get` 校验切核前看门狗预设。阈值：`kexec` 切核场景启动看门狗设为 180 s，物理冷重启场景设为 480–540 s（必须大于最大 POST 内存训练耗时 420 s + 内核初始化耗时），动作锁定 `Hard Reset`；切核达 `boot-complete.target` 后切回常规运行期 30 s/60 s 喂狗配置。动作：严禁将冷重启场景的启动看门狗设短于 420 s，防止内存训练中途被 BMC 误杀形成死循环。
- [ ] **8. KVM 热迁移带宽与高脏页降级预检**：切核前对宿主机在跑 VM 采样 30 s 脏页写速率并检查独立迁移网链路状态。阈值：迁移网有效带宽 $`\ge 2.0\text{ GiB/s}`$，对 $`R_{\text{dirty}} > 0.7 \times B_{\text{net}}`$ 的高脏页 VM 强制启用 `multifd`（8 通道）与 `auto-converge`，单 VM 迁移硬超时 900 s。动作：仅当目标池具备双上联冗余迁移网且业务具备多副本保护时才允许回落 `post-copy`，严禁单机热迁移发散阻塞整批进度。
- [ ] **9. 节点启动后六类静默回归本地自检**：在 `boot-complete.target` 固化新槽位前，由节点代理自动执行本地验收脚本。阈值：`/sys/fs/cgroup` 确认为预期层级、`/sys/kernel/btf/vmlinux` 可读、核心 eBPF 探针 100% 加载成功、`dmesg` 零 `Oops`/`BUG`/`Call Trace`/NVMe 超时日志。动作：任一项自检失败立即中止槽位固化，保持节点处于 `Cordoned` 状态并上报回退。
- [ ] **10. Wave 2 百台 24 h 统计学浸泡与对照审批**：核查 Wave 2（100 台）与同池旧核对照组（100 台）满 24 h（2,400 台·h）后的双样本检验报告。阈值：RPC P99 偏移量低于 +1.5 ms（+7.5%）且单侧检验 $`p > 0.01`$、容器 OOMKill 率与 TCP 重传率无显著上漂、全波次新增内核 Oops 计数严格为 0。动作：未攒满 2,400 台·h 或任一指标越界时严禁晋级至 Wave 3（5%），保留现场 `vmcore` 与 `perf` 采样转内核团队定界。
- [ ] **11. GPU 与 RDMA 异构节点预构建驱动锁步验收**：核验 GPU/RDMA 节点禁用在线 `dkms autoinstall`，且升级镜像内置经签名的匹配内核模块包。阈值：升级后 `nvidia-smi` 卡数完整、`nvidia-smi topo -m` 无 NVLink 降级、`dcgmi diag -r 1` 通过且 `ibstat` 全部 RDMA 端口速率满血 `Active`。动作：任何卡数缺失或 RDMA 降级为 TCP 立即打 `NoSchedule` 污点隔离并触发该批次暂停。
- [ ] **12. 批次自动熔断与受控逆向回退预案**：核验升级控制面已配置实时熔断器并演练过逆向回退通道。阈值：单批启动失败率 $`> 2.0\%`$ 或失败主机 $`\ge 2`$ 台在 60 s 内自动冻结后续波次。动作：对已固化新槽位却在浸泡后期暴露回归的批次，必须走与升级同规格的 PDB 并发限流逆向切回 Slot A，严禁一次性批量重启全部已升级主机。

## 延伸阅读

- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：拆解升级至 Linux 6.6+ 后 CFS 切换为 EEVDF 调度器引发尾延迟变化的内核根因。
- [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：对照跨内核版本升级后 XFS/ext4 与 NVMe `blk-mq` 写抖动的底层排查指标。
- [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：深入 eBPF Verifier、BTF 与 CO-RE 在跨内核版本运行时的兼容与降级边界。
- [SYS-07｜硬件与虚拟化｜KVM/QEMU 架构与内存虚拟化：EPT 嵌套页表、气球、KSM 与热迁移](./07-kvm-qemu-memory.md)：展开 EPT 脏页追踪位图、Pre-copy 与 Post-copy 内存热迁移机制细节。
- [SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md)：衔接单机 UEFI/TPM 度量链、`kexec` 切核、`livepatch` 边界、`kdump` 转储与四层硬件看门狗。
- [SYS-11｜容器运行时｜Cgroups v2 资源控制与 PSI 压力感知：CPU Throttling、内存回收与 OOM 协同](./11-cgroups-v2-psi.md)：解析操作系统升级伴随 cgroup v1→v2 切换后的内存计费、Slab 归属与 PSI 观测体系。
- [SYS-15｜集群与混部｜Kubelet 资源管理与驱逐机制：Allocatable、QoS、OOMScore 与 Eviction](./15-kubelet-qos-eviction.md)：衔接节点排空、压力驱逐与业务容灾优先级保护。
- [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：扩展至万卡 GPU 节点的驱动容器、DCGM 体检与硬件隔离流水线。
- [SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)：汇总全书排障决策树与跨层系统级故障索引。

## 参考文献

[1] Kubernetes Documentation. Disruptions & PodDisruptionBudget (2025) [https://kubernetes.io/docs/concepts/workloads/pods/disruptions/](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)

[2] Linux Kernel Organization. Documentation for Kdump — The kexec-based Crash Dumping Solution (Linux Kernel Administration Guide) [https://docs.kernel.org/admin-guide/kdump/kdump.html](https://docs.kernel.org/admin-guide/kdump/kdump.html)

[3] Christopher Clark, Keir Fraser, Steven Hand, Jacob Gorm Hansen, Eric Jul, Christian Limpach, Ian Pratt & Andrew Warfield. Live Migration of Virtual Machines (USENIX NSDI, 2005) [https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines](https://www.usenix.org/conference/nsdi-05/live-migration-virtual-machines)

[4] Michael R. Hines, Umesh Deshpande & Kartik Gopalan. Post-Copy Live Migration of Virtual Machines (ACM SIGOPS Operating Systems Review, 2009) [https://doi.org/10.1145/1618525.1618528](https://doi.org/10.1145/1618525.1618528)

[5] QEMU Project. QEMU QMP Reference Manual: Migration Capabilities & Parameters [https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)

[6] systemd Project. Automatic Boot Assessment [https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/](https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/)

[7] OSTree Project. libostree — Atomic Upgrades of Operating System Trees [https://ostreedev.github.io/ostree/introduction/](https://ostreedev.github.io/ostree/introduction/)

[8] Amazon Web Services. Bottlerocket OS — Purpose-Built Linux Distribution for Containers (GitHub) [https://github.com/bottlerocket-os/bottlerocket](https://github.com/bottlerocket-os/bottlerocket)

[9] Sidero Labs. Talos Linux — Immutable API-Driven Kubernetes OS [https://www.talos.dev/latest/introduction/what-is-talos/](https://www.talos.dev/latest/introduction/what-is-talos/)

[10] Tejun Heo & Linux Kernel Organization. Control Group v2 Documentation (Documentation/admin-guide/cgroup-v2.rst, 2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[11] Linux Kernel Organization. BPF Type Format (BTF) Documentation [https://docs.kernel.org/bpf/btf.html](https://docs.kernel.org/bpf/btf.html)

[12] Carlos Bilbao & Linux Kernel Organization. EEVDF Scheduler (Documentation/scheduler/sched-eevdf.rst, 2024) [https://docs.kernel.org/scheduler/sched-eevdf.html](https://docs.kernel.org/scheduler/sched-eevdf.html)

[13] Kubernetes Documentation. Safely Drain a Node (2025) [https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/)

[14] Linux man-pages Project. kexec_load(2) — load a new kernel for later execution [https://man7.org/linux/man-pages/man2/kexec_load.2.html](https://man7.org/linux/man-pages/man2/kexec_load.2.html)

[15] Song Liu, Rik van Riel & David Vernet. Kernel Live Patching at Scale (Linux Plumbers Conference, 2022) [https://lpc.events/event/16/contributions/1199/](https://lpc.events/event/16/contributions/1199/)

[16] Linux Kernel Organization. Livepatch Documentation (Linux Kernel Documentation) [https://docs.kernel.org/livepatch/livepatch.html](https://docs.kernel.org/livepatch/livepatch.html)

[17] Google Cloud Documentation. Live Migration Process During Maintenance Events (Compute Engine) [https://cloud.google.com/compute/docs/instances/live-migration-process](https://cloud.google.com/compute/docs/instances/live-migration-process)

[18] freedesktop.org. bootctl(1) — Control EFI firmware boot settings and manage boot loader [https://www.freedesktop.org/software/systemd/man/latest/bootctl.html](https://www.freedesktop.org/software/systemd/man/latest/bootctl.html)

[19] Intel, HP, NEC & Dell. Intelligent Platform Management Interface (IPMI) Specification Second Generation v2.0 rev 1.1 (2015) [https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html)

[20] Linux Kernel Organization. The Linux Watchdog Driver API (2024) [https://docs.kernel.org/watchdog/watchdog-api.html](https://docs.kernel.org/watchdog/watchdog-api.html)

[21] Harshal Patil. Kubernetes 1.31: Moving cgroup v1 Support into Maintenance Mode (Kubernetes Blog, 2024) [https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/](https://kubernetes.io/blog/2024/08/14/kubernetes-1-31-moving-cgroup-v1-support-maintenance-mode/)

[22] Andrii Nakryiko. BPF CO-RE Reference Guide [https://nakryiko.com/posts/bpf-core-reference-guide/](https://nakryiko.com/posts/bpf-core-reference-guide/)

[23] NVIDIA Corporation. NVIDIA GPU Operator Documentation [https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html)

[24] Datadog. 2023-03-08 multiregion infrastructure connectivity issue (Datadog Blog, March 2023) [https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)

---

上一篇：[SYS-22｜索引｜系统工程定量算术与核心速算手册](./22-system-arithmetic.md) · [目录](./README.md) · 下一篇：[SYS-24｜硬件与虚拟化｜机群时间同步、时钟源与跳变治理：NTP/chrony、IEEE 1588 PTP、GNSS 保持、闰秒与夏令时](./24-fleet-time-sync-ptp-chrony-dst.md)
