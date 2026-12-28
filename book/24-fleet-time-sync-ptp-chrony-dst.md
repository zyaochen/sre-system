# SYS-24｜硬件与虚拟化｜机群时间同步、时钟源与跳变治理：NTP/chrony、IEEE 1588 PTP、GNSS 保持、闰秒与夏令时

> 在万台规模的分布式数据库、交易网关、可观测链路与 Kubernetes 集群中，时间既不是免费的全局常量，也不是靠装一个 `chronyd` 就能高枕无忧的背景服务。主板普通晶振（50 ppm）失去上游授时 24 h 即可漂移 4,320 ms，两台反向漂移节点仅 1.39 h 就会击穿 500 ms 租约保护带；机房软件 NTP 受交换机排队与路由非对称制约，最坏误差达 450.10 us，而全链路硬件 IEEE 1588 PTP（GM + BC/TC + 网卡 PHC + `phc2sys`）可将其压进 0.57 us（收紧 789.6 倍）；一次未统一口径的闰秒 Smear 混跑或误读墙钟算差值，更会在午夜瞬间撕开 500.0 ms 脑裂或触发边缘服务雪崩。
> 本篇承接单机时钟源与 `vDSO`（见 [SYS-05](./05-syscall-lock-ebpf.md)）、虚拟化时钟与热迁移（见 [SYS-07](./07-kvm-qemu-memory.md)）、高速网卡硬件卸载（见 [SYS-08](./08-virtio-vfio-offload.md)）及机群变更编排（见 [SYS-23](./23-fleet-kernel-os-upgrades.md)），系统构建从 GNSS/原子钟、机房 PTP/NTP 骨干、宿主机伺服到业务时钟语义隔离与闰秒/夏令时治理的完整工程体系。文中定量模型均可由配套脚本 `calc/24.py` 与 `tools/arith.py`（`drift`/`slew`/`smear`）复算，公开规范与案例核对于 2026 年 12 月。

## 核心结论

- **单机取时性能取决于时钟源是否驻留 `TSC + vDSO`，业务正确性取决于是否将超时与差值强制隔离到 `CLOCK_MONOTONIC`**。x86-64 服务器在 `tsc` 稳定状态下，调用 `clock_gettime(2)` 经 `vDSO` 共享页仅需 15–25 ns 无陷入完成；退化至 `hpet`/`acpi_pm` 则跃升至 1,000–1,500 ns [[1]](https://man7.org/linux/man-pages/man2/clock_gettime.2.html) [[2]](https://man7.org/linux/man-pages/man7/vdso.7.html)。常规主板晶振 XO（50 ppm）断源 1 h 漂 180.0 ms、24 h 漂 4,320.0 ms（100 ppm 老化主板达 8,640.0 ms）；两台反向 50 ppm 节点（相对 100 ppm）仅 100.0 s 突破 10 ms 事务窗口、1.39 h 击穿 500 ms 短租约，须配机房 OCXO（50 ppb，24 h 漂 4.32 ms）、CSAC（1 ppb，86.4 us）或微型铷钟 MAC（0.01 ppb，0.864 us）支撑保持 [[3]](https://www.nist.gov/publications/handbook-frequency-stability-analysis)。
- **运行期严禁时钟硬跳变，生产 `chrony` 应限制调频速率，并用 4–5 源投票与近源拓扑封堵路径非对称**。运行期 `step` 回拨会诱发负 RTT 与租约闪断，`makestep 1.0 3` 仅限开机前 3 次校时 [[4]](https://chrony-project.org/doc/4.6/chrony.conf.html)。修正 1,000 ms 偏移时，传统 `adjtime`/`ntpd`（500 ppm）需 2,000.0 s，生产保守限速 `chrony`（1,000 ppm）需 1,000.0 s，Linux `chrony` 默认高速（83,333.333 ppm，8.33% 秒宽变形）需 12.0 s，内核硬上限（100,000 ppm）需 10.0 s [[4]](https://chrony-project.org/doc/4.6/chrony.conf.html)。NTP 无法观测单向延迟差，偏差受 $`\varepsilon_{\text{asym}} = (d_{\text{fwd}} - d_{\text{rev}})/2 \le \text{RTT}/2`$ 锁死（跨 AZ 非对称 ECMP 留 -1.00 ms、跨地域公网留 -15.00 ms）；宿主机须配 4–5 源与 `minsources 3` 才能在 1 台离线时仍踢出 1 台错源 [[5]](https://www.rfc-editor.org/rfc/rfc5905)。
- **压进微秒级误差靠全链路硬件 PTP 剥离交换机排队抖动，孤立启用网卡硬件戳收效甚微**。IEEE 1588 PTP 靠两步法四时间戳与透明/边界时钟（TC/BC）交换机累加驻留时间切掉队列抖动 [[6]](https://standards.ieee.org/ieee/1588/6825/)。4 跳机房算例中，软件 NTP 最坏上界 450.10 us（RSS 288.62 us）；仅启网卡硬件 PTP 而沿用非 PTP 交换机仍剩 45.39 us（队列占 45.00 us）；公有云虚拟 PHC（AWS ENA `/dev/ptp0`）压至 15.00 us（收紧 30.0 倍）；全链路硬件 PTP（GM + BC/TC + PHC + `phc2sys`）压进 0.57 us（570 ns，仅 PHC 0.32 us），较软件 NTP 收紧 789.6 倍、较缺 PTP 交换机收紧 79.6 倍，将 $`2\varepsilon`$ 提交等待从 900.20 us 降至 1.14 us [[7]](https://engineering.fb.com/2022/11/21/production-engineering/future-computing-ptp/) [[8]](https://aws.amazon.com/blogs/compute/its-about-time-microsecond-accurate-clocks-on-amazon-ec2-instances/) [[9]](https://www.usenix.org/conference/osdi12/technical-sessions/presentation/corbett)。
- **闰秒 Smear 与夏令时治理的头号铁律是全域单一时间口径，跨池混跑必致脑裂**。针对 +1 s 正闰秒，24 h 居中线性 Smear（Google / AWS 口径）频偏仅 -11.574 ppm，24 h 居中余弦峰值 -18.181 ppm（1.571 倍），12 h 线性 -23.148 ppm [[10]](https://developers.google.com/time/smear)。24 h 居中 Smear 午夜前夕相对 UTC 落后 500.0 ms、午夜后反超 +500.0 ms，与未 Smear 节点混跑会在午夜撕开 500.0 ms 裂口（与午夜后 12 h 拖尾 Smear 混跑更达 1,000.0 ms）。叠加全链路锁定 `TZ=UTC` 与多运行时同步 `tzdata`，方能根除夏令时引发的定时漏跑与重复扣款。

本篇沿全书四个系统维度拆解机群时间工程：执行与调度侧聚焦 `vDSO` 零陷入取时、闰秒 `hrtimer` 活锁与 `CLOCK_MONOTONIC` 定时器边界；地址与容量侧核算不同授时精度对应的 $`2\varepsilon`$ 提交等待窗口与分布式租约保护带容量；持久化与吞吐侧剖析跨节点 WAL 序关系、MVCC 物理时间戳与硬件戳卸载；隔离与保护机制侧贯通多星座 GNSS 防欺骗、原子钟 Holdover、Marzullo 错源隔离与全局时间策略一致性门禁。频率偏差用 `ppm`（$`10^{-6}`$）与 `ppb`（$`10^{-9}`$），时间延迟明确区分 `ns / us / ms / s`。

![从 GNSS 原子钟到业务 vDSO，机群授时由四层链路接力收敛](assets/24-fleet-time-sync-ptp-chrony-dst/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与定量模型 | 首选观测与执行工具 |
|---|---|---|---|
| 第 1 章 · 时钟源与晶振漂移 | 为何取时突然吃满 CPU？断源多久会击穿分布式租约？ | `TSC`/`vDSO` 退化、四类 POSIX 时钟域、七类振荡器自由漂移模型 | `current_clocksource`、`chronyc tracking`、`clock_gettime` |
| 第 2 章 · NTP/chrony 同步架构 | `step` 与 `slew` 怎么配？为何跨 AZ 同步永远差 1 ms？ | 调频收敛模型 $`T=\Delta/r`$、路径非对称上界 $`\text{RTT}/2`$、Marzullo 投票 | `chronyc sources -v`、`chronyc sourcestats`、`nts` |
| 第 3 章 · IEEE 1588 PTP 工程 | 买了 PTP 网卡为何还有 45 us 误差？云上如何进微秒级？ | 两步四时间戳与 TC 驻留补偿、端到端误差预算分解与 $`2\varepsilon`$ 代价 | `ethtool -T`、`ptp4l`、`phc2sys`、`pmc`、`clockbound` |
| 第 4 章 · 韧性、闰秒与夏令时 | GNSS 遭干扰如何撑 24 h？闰秒 Smear 混跑与 DST 有何暗坑？ | 多星座 + 铷钟 Holdover + 跨 DC 互校、Smear 曲线模型、UTC 锁定 | `ts2phc`、`timedatectl`、`zdump`、`tzdata` |
| 第 5–6 章 · 事故复盘与 Runbook | 真实闰秒与混跑事故如何演变成中断？值班上线前核哪 12 项？ | 2012 Linux `hrtimer`、2017 Cloudflare RRDNS、混跑脑裂推演与 12 项清单 | `dmesg`、`chronyc ntpdata`、`ptp4l` 告警门禁 |

---

## 第 1 章 · 单机时钟源、POSIX 时钟域与晶振漂移边界

在讨论跨越数千台主机的同步协议之前，必须先把单台服务器内部的物理计数器和内核时间子系统理顺。如果底层计数器本身不稳、读时退化为重型陷入，或者业务代码把会倒流的墙钟塞进了超时计算，即便上游接了氢原子钟也无济于事。

### 1.1 硬件时钟源演进：`TSC`、`HPET`、`ACPI PM`、KVM `pvclock` 与 `vDSO` 零陷入路径

Linux 内核维护一套抽象的 `clocksource` 框架，在启动阶段从主板与 CPU 提供的多个硬件计数器中按精度、读取速度和稳定性（Rating）自动挑选最优主计数器，供内核 `timekeeping` 子系统连续推进单调时钟与墙钟 [[1]](https://man7.org/linux/man-pages/man2/clock_gettime.2.html)。现代服务器常见时钟源的性能与行为差异横跨两个数量级：

| 时钟源名称 | 硬件载体与实现机制 | 典型单次读取耗时 | 是否支持 `vDSO` 无陷入 | 常见退化诱因与生产建议 |
|---|---|---:|---|---|
| `tsc` | x86-64 CPU 核内 64 位时间戳计数器（需 `constant_tsc` + `nonstop_tsc`） | 15–25 ns | 是（用户态 `rdtsc`/`rdtscp`） | 裸金属首选；跨 Socket 偏斜、热插拔 CPU 或异常 SMI 超时会触发内核降级 |
| `kvm-clock` | KVM 半虚拟化共享内存页（`pvclock`）+ 客户机 `TSC` 缩放补偿 | 20–35 ns | 是（配合 `TSC` 缩放） | KVM 虚机默认首选；跨不同主频宿主机热迁移后由 Hypervisor 更新缩放系数 |
| `hpet` | 主板南桥高精度事件定时器（MMIO 寄存器读取） | 900–1,500 ns | 否（强制系统调用陷入） | 一旦 `tsc` 校验失败内核会自动回落至此，高 QPS 服务延迟与 `%sys` 飙升 |
| `acpi_pm` | ACPI 电源管理 24/32 位低频计数器（3.579545 MHz，端口 I/O） | 1,200–2,000 ns | 否（强制系统调用陷入） | 比 `hpet` 更慢且易回绕，生产线上出现必须立即隔离排查 |
| `xen` | 旧版 Xen PV 时钟源接口 | 500–1,200 ns | 部分版本不可用 | 老旧云主机常见隐蔽瓶颈，高并发日志与数据库打点会吃掉数成 CPU |

用户态调用 `clock_gettime(2)` 之所以无需陷入内核付出数百纳秒上下文切换与 KPTI 页表税（见 [SYS-05](./05-syscall-lock-ebpf.md)），靠的是内核映射进进程空间的只读共享页 `vDSO` [[2]](https://man7.org/linux/man-pages/man7/vdso.7.html)。内核在时钟滴答与频率校准后，经顺序锁（`seqcount`）将基准秒数、TSC 计数值与线性换算因子写入 `vDSO`；用户态直接读 `rdtsc` 乘系数并复核 `seqcount` 未变更即返回，全程仅约 20 ns。

然而 Linux `clocksource_watchdog` 每 0.5 s 用 `hpet`/`acpi_pm` 交叉抽检 `tsc`。一旦旧版 BIOS 未对齐多路 `IA32_TSC_ADJUST`、SMI 中断冻结单核或极端过载拖慢看门狗读取，内核即打印 `Marking clocksource 'tsc' as unstable` 并把整机 `current_clocksource` 降级至 `hpet`/`acpi_pm`，`vDSO` 失效后每次取时陷入内核争抢主板 MMIO 锁，高 QPS 服务 P99 骤升数倍。虚拟化场景下（见 [SYS-07](./07-kvm-qemu-memory.md)），KVM 通过 `kvm-clock`（`pvclock`）与 Intel `TSC Scaling` / AMD `TSC Ratio MSR` 保证跨不同主频宿主机热迁移后的时钟连续性 [[11]](https://docs.kernel.org/virt/kvm/x86/timekeeping.html)；关闭硬件缩放则会退化为密集 `VM-Exit`。

```bash
# 1. 核查当前生效时钟源、可用时钟源列表与 CPU TSC 硬件标志（裸金属必须看到 tsc + constant_tsc + nonstop_tsc）
$ cat /sys/devices/system/clocksource/clocksource0/current_clocksource
tsc
$ cat /sys/devices/system/clocksource/clocksource0/available_clocksource
tsc hpet acpi_pm
$ grep -m1 -oE 'constant_tsc|nonstop_tsc|tsc_reliable|tsc_adjust' /proc/cpuinfo | sort -u
constant_tsc
nonstop_tsc
tsc_adjust

# 2. 检查内核日志中是否发生过 TSC 失稳降级或跨核偏移告警
$ dmesg -T | grep -iE 'clocksource|tsc.*unstable|timekeeping watchdog'
```

### 1.2 四类 POSIX 时钟域语义与业务隔离红线

哪怕底层 `TSC + vDSO` 健康运转，Linux 向用户态暴露的时钟域也并非铁板一块。`clock_gettime(2)` 提供了多类 `clockid_t` 接口，它们在单调性、受 NTP/PTP 调频影响及闰秒跳变行为上存在根本分歧 [[1]](https://man7.org/linux/man-pages/man2/clock_gettime.2.html)：

![四类 POSIX 时钟各有边界，超时与差值必须绑定单调时钟](assets/24-fleet-time-sync-ptp-chrony-dst/fig-02.svg)

1. **`CLOCK_REALTIME`（系统墙钟，UTC）**：代表日历时刻，既受 `chronyd`/`ptp4l` 调频，也在开机 `makestep` 或标准 UTC 闰秒时前后跳变。仅用于日志时间戳、证书有效期与跨机 UTC 交换，严禁用于耗时相减、RPC 超时、令牌桶与本地租约判断。
2. **`CLOCK_MONOTONIC`（受校频单调时钟）**：严格单调递增，彻底免疫阶跃与正闰秒回拨，同时跟随 `adjtimex(2)` 校频按真实物理秒推进。RPC 超时、RTT、退避重试与内存 TTL 须强制绑定此域（涉及休眠挂起时改用 `CLOCK_BOOTTIME` [[1]](https://man7.org/linux/man-pages/man2/clock_gettime.2.html)）。
3. **`CLOCK_MONOTONIC_RAW`（裸硬件单调时钟）**：直读底层 `TSC` 计数，忽略 NTP/PTP 调频微调。适合超短微基准与 `chronyd` 自身测量上游漂移，因保留主板原始静差而不宜用于长超时。
4. **`CLOCK_TAI`（连续国际原子时）**：剔除闰秒插入，2017 年至今恒定领先 UTC 37 s（借 `ADJ_TAI` 注入）。IEEE 1588 PTP 硬件域原生运行在 TAI，金融撮合与电信调度普遍内建 TAI 并将 UTC 格式化留在展现层。

主流语言已隔离两套时钟：Java 用 `System.nanoTime()` 区分 `currentTimeMillis()`，Rust 区分 `Instant` 与 `SystemTime`，Go 1.9+ 的 `time.Time` 同时携带双读数供 `time.Since` 优先走单调减法。但序列化跨进程传输后单调读数剥落，跨节点比对时间戳仍受墙钟同步误差界 $`\varepsilon`$ 约束。

### 1.3 七类振荡器自由漂移、Holdover 保持能力与分布式租约击穿模型

服务器断网或上游 NTP/PTP 授时中断后，本机时钟退化为靠主板或授时卡上的本地振荡器「自由奔跑（Free-Running / Holdover）」。振荡器的频率稳定度通常以百万分之一 `ppm`（$`1\text{ ppm} = 10^{-6}\text{ s/s}`$，即每秒偏移 1 us）或十亿分之一 `ppb`（$`1\text{ ppb} = 10^{-9}\text{ s/s}`$）度量 [[3]](https://www.nist.gov/publications/handbook-frequency-stability-analysis)。设振荡器频率偏差为 $`f_{\text{ppm}}`$，失去上游同步经过时长 $`T`$（`s`）后的累计自由漂移量 $`\Delta(T)`$ 与跌破误差 SLA 上限 $`\Delta_{\max}`$ 的保持时长（Holdover Time）满足：

$$\Delta(T) = f_{\text{ppm}} \times 10^{-6} \times T, \qquad T_{\text{holdover}}(\Delta_{\max}) = \frac{\Delta_{\max}}{f_{\text{ppm}} \times 10^{-6}}$$

下面依据 `calc/24.py` 模型 1，横向对比数据中心从廉价主板晶振到机房级原子钟共七类振荡器在断源 1 h、24 h 后的自由漂移量，以及维持 100 us PTP 级 SLA 与 1 us 高精 SLA 的保持时间：

![断源 24 h 漂移横跨七个数量级，普通主板晶振撑不过租约](assets/24-fleet-time-sync-ptp-chrony-dst/fig-03.svg)

| 振荡器类型与部署层级 | 典型频偏口径 | 断源 1 h 漂移 | 断源 24 h 漂移 | 100 us SLA 保持时长 | 1 us SLA 保持时长 | 典型工程定位 |
|---|---:|---:|---:|---:|---:|---|
| 老化/高温主板 XO | 100.0 ppm | 360.000 ms | 8,640.000 ms (8.64 s) | 1.0 s | 0.01 s | 故障硬件，须隔离换板 |
| 常规服务器主板 XO | 50.0 ppm | 180.000 ms | 4,320.000 ms (4.32 s) | 2.0 s | 0.02 s | 通用服务器默认配置，须持续伺服 |
| 优质常温主板 XO | 20.0 ppm | 72.000 ms | 1,728.000 ms (1.73 s) | 5.0 s | 0.05 s | 恒温机房新机主板，仍不耐断源 |
| 温补晶振 TCXO | 2.0 ppm | 7.200 ms | 172.800 ms | 50.0 s (0.01 h) | 0.5 s | 进阶授时网卡 / 边缘网关 |
| 机房恒温晶振 OCXO (50 ppb) | 0.05 ppm | 180.000 us | 4,320.000 us (4.32 ms) | 2,000.0 s (0.56 h) | 20.0 s | 入门级 Grandmaster / 机柜边界时钟 |
| 芯片级原子钟 CSAC (1 ppb) | 0.001 ppm | 3.600 us | 86.400 us | 100,000.0 s (27.78 h) | 0.28 h | 抗天馈短时中断的机房 Grandmaster |
| 微型铷原子钟 MAC (0.01 ppb) | 0.00001 ppm | 0.036 us | 0.864 us | 10,000,000.0 s (2,777.78 h) | 27.78 h | 超大规模数据中心 Time Card 核心保持 |

从表格可以清晰看到横跨七个数量级的物理鸿沟：普通服务器主板搭载的无温补石英晶振（XO）出厂标称多在 20–50 ppm，且频率对机箱进风温度高度敏感（风道积灰或 GPU 满载升温 15 °C 即可拉偏数十 ppm），老化或高温主板更容易触达 100 ppm。这意味着一台普通宿主机一旦 `chronyd` 进程意外退出或上游 ACL 阻断 UDP 123 端口，哪怕只断源 1 h 就会漂移 180.0 ms，断源一整天就偏出 4.32 s。

对于依赖物理时钟保护带的分布式锁、Leader 租约或分布式事务系统，真正决定安全边界的不是单机漂移，而是集群内最慢节点与最快节点之间的相对漂移速率 $`f_{\text{rel}} = |f_A - f_B|`$。在最坏反相场景下，两台同为 50 ppm 的普通服务器一台偏快 +50 ppm、另一台偏慢 -50 ppm，两者相对速率高达 100.0 ppm（每 10 s 裂开 1 ms）。代入 `calc/24.py` 模型 1 的三类分布式保护带算例：

| 分布式安全保护带场景 | 保护带阈值 | 双机反向 50 ppm（相对 100 ppm）击穿时长 | 击穿后的线上后果 |
|---|---:|---:|---|
| 分布式事务不确定性上限 | 10 ms | 100.0 s (1.67 min) | 提交等待窗口失效，外部一致性读出现旧值或因果倒置 |
| 短租约安全保护带 | 500 ms | 5,000.0 s (83.33 min / 1.39 h) | 原主节点认为租约仍有效，新主已接管写入，引发双主脑裂 |
| 共识选主 / 长租约容限 | 5,000 ms | 50,000.0 s (833.33 min / 13.89 h) | 心跳超时与租约续期失步，诱发频繁切主抖动或假失联 |

这个结果给出了一个反直觉的运维铁律：不要等 `chronyd` 失联一整天才触发告警。在 100 ppm 相对漂移下，短短 100 s 就足以打穿 10 ms 事务界限，不到 84 min 就会击穿 500 ms 短租约。因此，面向分布式数据库与状态机池的监控系统，必须把「上游时间源失锁时长（Unsynced Duration）」和「本地估计最大误差上界（Root Dispersion + Root Delay / 2）」纳入一等熔断指标——当失步时长或误差上界越过保护带一半时，宁可让节点主动放弃租约只读降级，也绝不能在时钟盲飞状态下继续接受写事务。

---

## 第 2 章 · 机群 NTP/chrony 同步架构：调频收敛、路由非对称与多源投票

绝大多数通用计算集群尚未将全网交换机替换为硬件 PTP 机型，仍以 NTPv4（RFC 5905）作为宿主机时间同步的基石 [[5]](https://www.rfc-editor.org/rfc/rfc5905)。在现代 Linux 发行版（RHEL 8+/9、Ubuntu 20.04+/24.04、Amazon Linux 2023）上，`chrony` 已全面取代老旧的 `ntpd`：它能在更宽的频率偏差区间快速收敛、内置硬件时间戳与 PTP 参考源支持、原生存活于间歇断网与虚拟机暂停恢复场景，且配置与可观测性更适合大规模自动化运维 [[4]](https://chrony-project.org/doc/4.6/chrony.conf.html)。但用好 `chrony` 的前提，是把调频速率、路径非对称与选源投票三道定量边界配准。

### 2.1 `step` 与 `slew` 调频收敛模型：从 `adjtime` 500 ppm 到 `chrony` 可控斜率

当宿主机检测到本地时钟与权威上游存在偏移 $`\Delta`$（单位 `s`）时，内核通过 `adjtimex(2)`（底层 `clock_adjtime`）提供两类修正手段 [[12]](https://man7.org/linux/man-pages/man2/adjtimex.2.html)：

- **阶跃跳变（Step）**：直接调用 `settimeofday` / `clock_settime` 改写 `CLOCK_REALTIME` 计数器。虽然能在 0 s 内消零，但一旦向后回拨，误用墙钟测耗时的代码会算成负数，按物理时间分桶的 WAL 或监控时序点出现重叠覆写，定时任务在同一秒重复触发。生产环境铁律是运行期严禁任何 Step，仅在开机启动初期服务尚未承接流量前允许有限次阶跃（例如 `chrony.conf` 的 `makestep 1.0 3`，表示仅在前 3 次校时且偏移大于 1.0 s 时才允许阶跃，之后永久禁止）[[4]](https://chrony-project.org/doc/4.6/chrony.conf.html)。
- **平滑调频（Slew）**：不直接改写当前时刻，而是临时微调走时速率 $`r_{\text{slew}}`$（单位 `ppm`），让时钟平滑追赶或等待权威时间，保证墙钟严格单调前进。修正偏移 $`\Delta`$ 所需的收敛时长为：

$$T_{\text{slew}} = \frac{|\Delta|}{r_{\text{slew}} \times 10^{-6}}$$

不同守护进程与参数配置下的调频上限差异极大。通过 `calc/24.py` 模型 2（亦可用 `python3 tools/arith.py slew <offset_ms> <ppm>` 复算），对比四种典型调频上限在修正 100 ms、500 ms 与 1,000 ms 偏移时的收敛耗时与秒宽变形代价：

![运行期禁硬跳变，生产 chrony 应将调频速率限在受控区间](assets/24-fleet-time-sync-ptp-chrony-dst/fig-04.svg)

| 调频策略与内核/守护进程上限 | 最大调频速率 | 相对真实秒伸缩幅度 | 修正 100 ms 耗时 | 修正 500 ms 耗时 | 修正 1,000 ms 耗时 | 生产适用场景 |
|---|---:|---:|---:|---:|---:|---|
| 传统 `adjtime` / `ntpd` | 500.0 ppm | 0.050% | 200.00 s | 1,000.00 s | 2,000.00 s (33.3 min) | 严格兼容老规范，但大偏移收敛偏慢 |
| 生产保守限速 `chrony` | 1,000.0 ppm | 0.100% | 100.00 s | 500.00 s | 1,000.00 s (16.7 min) | 金融计费、共识存储、高精监控默认推荐 |
| Linux `chrony` 默认值 | 83,333.333 ppm | 8.333% | 1.20 s | 6.00 s | 12.00 s | 无状态计算池（收敛快但 12 s 内秒宽变形 8.3%） |
| Linux 内核 `adjtimex` 硬上限 | 100,000.0 ppm | 10.000% | 1.00 s | 5.00 s | 10.00 s | 仅作内核安全护栏，不建议生产长期贴边跑 |

迁移到 `chrony` 常见的隐蔽坑是沿用 Linux 默认最大调频速率 `1/12`（83,333.333 ppm，8.333%）[[4]](https://chrony-project.org/doc/4.6/chrony.conf.html)。当虚机热迁移抖动冒出 500 ms 偏差时，默认 `chrony` 会在 6.00 s 内把秒宽缩放 8.33%，导致秒级令牌桶限流、行情聚合与短超时探针失真。数据库、交易与有状态节点须显式配置 `maxslewrate 1000`（0.1% 上限，100 ms 需 100 s、1 s 需 16.7 min），兼顾业务无感与收敛速度。

### 2.2 路径非对称误差上界与跨机房同步天花板

NTPv4 协议通过客户端与服务端交换四个时间戳来估算单次往返延迟与本地时钟偏移 [[5]](https://www.rfc-editor.org/rfc/rfc5905)：客户端于 $`T_1`$ 发出请求，服务端于 $`T_2`$ 收到请求并于 $`T_3`$ 发出应答，客户端于 $`T_4`$ 收到应答。设真实前向（客户端→服务端）传输耗时为 $`d_{\text{fwd}}`$，真实反向（服务端→客户端）传输耗时为 $`d_{\text{rev}}`$，真实时钟偏移为 $`\theta_{\text{true}}`$，则测得往返延迟 $`\delta`$ 与 NTP 估算偏移 $`\hat{\theta}`$ 为：

$$\delta = (T_4 - T_1) - (T_3 - T_2) = d_{\text{fwd}} + d_{\text{rev}}, \qquad \hat{\theta} = \frac{(T_2 - T_1) + (T_3 - T_4)}{2} = \theta_{\text{true}} + \frac{d_{\text{fwd}} - d_{\text{rev}}}{2}$$

核心物理死穴在于：NTP 隐含假设前向与反向链路延迟完全相等（$`d_{\text{fwd}} = d_{\text{rev}} = \delta/2`$）。只要真实网络存在单向拥塞、非对称 ECMP 哈希或跨运营商 BGP 绕行，NTP 就会把一半的路径差值错当成本机时钟偏移写进伺服，形成轮询滤波都无法消除的系统性静默偏差 $`\varepsilon_{\text{asym}}`$，其最坏绝对值上界严格受限于半往返时延：

$$\varepsilon_{\text{asym}} = \frac{d_{\text{fwd}} - d_{\text{rev}}}{2}, \qquad |\varepsilon_{\text{asym}}| \le \frac{\text{RTT}}{2}$$

代入 `calc/24.py` 模型 2 的四类典型生产拓扑算例，能够直观看出为何不能让业务宿主机跨地域或跨公网拉时间：

| 网络拓扑场景 | 前向时延 $`d_{\text{fwd}}`$ | 反向时延 $`d_{\text{rev}}`$ | 实测 RTT | 系统性偏差 $`\varepsilon_{\text{asym}}`$ | 最坏误差上界 $`\pm \text{RTT}/2`$ | 工程处置结论 |
|---|---:|---:|---:|---:|---:|---|
| 同机房对称链路 | 0.20 ms | 0.20 ms | 0.40 ms | +0.00 ms | ±0.20 ms | 理想 NTP 同步区，稳态亚毫秒级 |
| 同机房单向排队抖动 | 0.20 ms | 1.20 ms | 1.40 ms | -0.50 ms | ±0.70 ms | 须借助 `chrony` 滤波剔除高延迟样本 |
| 跨 AZ 非对称 ECMP | 1.00 ms | 3.00 ms | 4.00 ms | -1.00 ms | ±2.00 ms | 仅作备选交叉验证源，不作唯一主源 |
| 跨地域公网非对称路由 | 15.00 ms | 45.00 ms | 60.00 ms | -15.00 ms | ±30.00 ms | 严禁生产节点直连，误差轻易破 10 ms |

当同机房仅出现偶发单向排队抖动时，`chrony` 的最小延迟滤波（优先采纳 RTT 接近历史下界的包）能过滤掉绝大多数毛刺；但当跨 AZ 的 ECMP 哈希或跨地域路由在数小时内稳定把去程走 1.0 ms 链路、回程走 3.0 ms 链路时，RTT 本身表现得极其平稳，滤波算法完全无法察觉，只能默默让整组宿主机永久偏离真实 UTC 1.00 ms。因此机群 NTP 架构必须坚持「同机房/同 AZ 部署 Stratum 1/2 本地集群、本地宿主机就近同步」原则，只把跨 AZ 源作为防范单机房 GNSS 整体受扰的辅助仲裁源。

### 2.3 Marzullo 区间相交、4–5 源投票底线与 NTS 鉴权

即便链路完美对称，上游时间服务器自身也可能因固件漏洞、GNSS 欺骗或人为误操作吐出错误时间（NTP 术语称作 Falseticker）。RFC 5905 借用 Keith Marzullo 的区间相交算法：把每个上游源视为一个以估算偏移为中心、以自身根离散度与半根延迟之和为半径的置信区间，寻找被严格多数派（超过一半候选源）共同重叠的真值区间，并将落在真值区间之外的错源标为 `x`（Falseticker）直接踢出计算 [[5]](https://www.rfc-editor.org/rfc/rfc5905)。

按多数派裁决逻辑，上游源数量 $`N`$ 的选型直接决定集群在「维护窗口叠加单点错源」时的生死。对照 `calc/24.py` 模型 2 的仲裁容量表：

| 上游时间源数量 $`N`$ | 全在线可容忍错源数 | 1 台维护离线时仍可踢 1 错源 | 线上故障模式与架构评判 |
|---:|---:|---|---|
| 1 台 | 0 | 否 | 单点盲信：上游跳变或慢漂全盘照收，无从察觉 |
| 2 台 | 0 | 否 | 最危险反模式：两源分歧时 1 对 1 僵持，Marzullo 无法判真伪，往往导致整批主机放弃同步进入盲飞 |
| 3 台 | 1 | 否 | 脆弱底线：3 台全活可踢 1 错源；一旦某台升级维护，立即退化为 2 台脑裂态 |
| 4 台 | 1 | 是 | 生产最低合规底线：1 台离线维护时仍剩 3 台多数派，可干净踢出 1 台错源 |
| 5 台 | 2 | 是 | 高可用标准配置：配合 `minsources 3`，同时容忍 1 台离线 + 1 台错源，或全在线踢 2 台错源 |

另一个常被忽视的风险是网络层中间人篡改：传统未鉴权的 UDP 123 报文明文传输，恶意流量或错误 NAT 设备篡改时间戳即可诱导宿主机偏移，进而击穿 TLS 证书有效期校验、Kerberos 票据窗口（默认 5 min）甚至绕过 HSTS/缓存过期策略。RFC 8915 定义的 NTS（Network Time Security）通过 TLS 1.3 握手（TCP 4460）完成服务端证书认证并协商对称 AEAD 密钥与 Cookie，后续每次 UDP 123 校时报文仅附带轻量化加密扩展字段完成防重放与完整性校验，延迟开销微乎其微且无需像旧版对称密钥那样手工全网分发共享口令 [[13]](https://www.rfc-editor.org/rfc/rfc8915)。跨机房骨干 NTP 与接入外部公共源时应默认开启 `nts`。

```ini
# /etc/chrony.conf —— 生产高可用宿主机标准配置基线（chrony 4.6+）
# 1. 部署 4-5 个独立机房/跨区冗余源，禁用单源或双源；跨边界链路启用 nts
server ntp1.az1.internal iburst minpoll 4 maxpoll 6 nts
server ntp2.az1.internal iburst minpoll 4 maxpoll 6 nts
server ntp3.az1.internal iburst minpoll 4 maxpoll 6 nts
server ntp4.az2.internal iburst minpoll 4 maxpoll 6 nts
server ntp5.az3.internal iburst minpoll 4 maxpoll 6 nts

# 2. 至少 3 个可信源达成多数派共识才更新系统时钟，防止退化为单源盲信
minsources 3

# 3. 仅允许开机前 3 次偏移 > 1.0 s 时阶跃，运行期永久禁止 Step 硬跳变
makestep 1.0 3

# 4. 生产保守调频上限 1,000 ppm（0.1%），避免默认 83,333 ppm 导致秒宽陡变 8.3%
maxslewrate 1000

# 5. 闰秒策略必须与上游源严格对齐：若上游统一 Smear 则此处必须保持默认不做二次处理；
#    若上游为标准 UTC 且要求本机单调平滑，则设 leapsecmode slew（绝不可混配！）
leapsecmode slew
maxdrift 100

# 6. 记录晶振历史漂移率加速重启后收敛，并将同步状态周期同步回主板 RTC
driftfile /var/lib/chrony/drift
rtcsync
logdir /var/log/chrony
log tracking measurements statistics
```

值班巡检时，`chronyc tracking` 与 `chronyc sources -v` 是定位 NTP 同步健康度的首要探针：重点关注 `System time`（当前残留偏移）、`Frequency`（本机晶振固有漂移，常态应小于 50 ppm，超过 100 ppm 说明主板晶振老化或热异常）、`Root dispersion`（累积误差半径）以及源列表首列状态符（`*` 代表当前主选源、`+` 代表纳入组合的合格源、`-` 代表被剔除的冗余源、`x` 代表已被踢出的 Falseticker、`?` 代表不可达）。

---

## 第 3 章 · IEEE 1588 PTP 硬件授时与误差预算分解

当业务需求从「日志对齐（1–10 ms）」迈向「分布式事务低延迟提交等待（< 100 us）」「金融合规撮合打点（< 1–100 us）」或「超大规模网络微突发单向时延测绘（< 1 us）」时，软件 NTP 在 450 us 量级的天花板便彻底成为瓶颈。突破这一天花板必须把时间戳打点从操作系统中断一路下沉到网卡物理层（PHY/MAC）和交换机转发芯片（ASIC），这正是 IEEE 1588 PTP（Precision Time Protocol）的核心设计哲学 [[6]](https://standards.ieee.org/ieee/1588/6825/)。

### 3.1 PTP 两步法四时间戳与 BC/TC 交换机驻留时间补偿

软件 NTP 误差居高不下，主要栽在两段不可控延迟上：第一段是网络交换机排队抖动——高峰期交换机端口缓存微突发就能把校时包憋住几十到几百微秒；第二段是宿主机软中断与协议栈延迟——数据包抵达网卡后历经 DMA 搬运、中断聚合（NAPI）、内核 `sk_buff` 分配与进程唤醒，打上内核时间戳时已滞后几十至上百微秒。

IEEE 1588-2019（PTPv2 / v2.1）用两项硬件机制把这两段噪声连根拔除 [[6]](https://standards.ieee.org/ieee/1588/6825/) [[14]](https://docs.kernel.org/networking/timestamping.html)：

![IEEE 1588 PTP 靠四时间戳与 TC 驻留补偿剥离交换机排队抖动](assets/24-fleet-time-sync-ptp-chrony-dst/fig-05.svg)

1. **网卡 PHY/MAC 硬件时间戳与独立 PHC 时钟**：支持 PTP 的企业级网卡内置一枚独立的物理硬件时钟（PHC，PTP Hardware Clock，在 Linux 下暴露为 `/dev/ptp0` 字符设备）[[14]](https://docs.kernel.org/networking/timestamping.html)。每当 PTP 报文的帧起始定界符（SFD）穿过网卡 PHY/MAC 层瞬间，硬件电路直接锁存 PHC 寄存器并经由 `SO_TIMESTAMPING` 辅助控制消息传给用户态的 `ptp4l`，将网卡打点抖动从软件栈的 120 us 压缩至 20–40 ns（缩小三个数量级）。
2. **透明时钟（TC）驻留补偿与边界时钟（BC）逐跳再生**：在机房 Leaf-Spine 交换机侧，透明时钟（Transparent Clock，TC）在报文入端口与出端口各打一次硬件时间戳，算出报文在交换机内部缓存排队与转发消耗的精确驻留时间 $`c_i = t_{\text{egress}} - t_{\text{ingress}}`$，直接累加进 PTP 报文头的 `CorrectionField` 字段。边界时钟（Boundary Clock，BC）则更进一步，由交换机本身充当上联口的从时钟（Slave）并作为下联所有服务器端口的主时钟（Master），把大规模机群的 PTP 报文收敛在机柜顶交换机（ToR）本地，大幅减轻核心 Grandmaster 的报文吞吐压力。

在广泛部署的两步模式（Two-Step）端到端（E2E）测量中：Grandmaster 发出 `Sync` 报文并用硬件记录精确发包时刻 $`t_1`$，随后通过 `Follow_Up` 报文把 $`t_1`$ 送达宿主机；沿途全部 TC 交换机将下行排队驻留总和 $`c_1`$ 写进 `CorrectionField`；宿主机网卡硬件记录 `Sync` 抵达时刻 $`t_2`$。接着宿主机发出 `Delay_Req`（硬件记录发包时刻 $`t_3`$），沿途 TC 交换机将上行驻留总和 $`c_2`$ 累加进报文头，Grandmaster 记录收包时刻 $`t_4`$ 并经 `Delay_Resp` 返回。宿主机侧的 `ptp4l` 剔除沿途全部交换机排队耗时后，算得真实路径延时 $`\bar{d}`$ 与本地 PHC 偏移 $`\theta_{\text{PHC}}`$：

$$\bar{d} = \frac{(t_2 - t_1 - c_1) + (t_4 - t_3 - c_2)}{2}, \qquad \theta_{\text{PHC}} = \frac{(t_2 - t_1 - c_1) - (t_4 - t_3 - c_2)}{2}$$

随后 Linux PTP 栈通过两级接力把精度从网卡递送到业务进程 [[15]](https://github.com/richardcochran/linuxptp)：第一级由 `ptp4l` 运行 PI（比例积分）伺服算法持续微调网卡 `/dev/ptp0` 的频率与相位，使 PHC 紧咬 Grandmaster；第二级由 `phc2sys`（或把 `/dev/ptp0` 配置为 `chronyd` 的 `refclock PHC`）周期读取网卡 PHC 与宿主机系统 `CLOCK_REALTIME` 之间的差值（借助 PCIe PTM 精密时间测量或 `PTP_SYS_OFFSET_EXTENDED` 交叉采样剥离 PCIe 读延时），驱动内核时钟收敛至亚微秒级。

```bash
# 1. 验证网卡是否支持硬件收发时间戳与绑定 PHC 设备索引
$ ethtool -T eth0 | grep -E 'Capabilities|hardware-|PTP Hardware Clock'
Capabilities:
    hardware-transmit     (SOF_TIMESTAMPING_TX_HARDWARE)
    hardware-receive      (SOF_TIMESTAMPING_RX_HARDWARE)
    hardware-raw-clock    (SOF_TIMESTAMPING_RAW_HARDWARE)
PTP Hardware Clock: 0

# 2. 启动 ptp4l 伺服网卡 PHC（生产常配为 systemd 服务，-i 指定网卡，-f 指定配置）
$ ptp4l -i eth0 -f /etc/linuxptp/ptp4l.conf -m
# 常见输出：master offset -18 s2 freq +4120 path delay 1420  （单位 ns，s2 表示已锁定）

# 3. 用 phc2sys 将已锁定的网卡 PHC 同步至系统时钟（-a -r 自动追随 ptp4l 角色）
$ phc2sys -a -r -u 60 -m
# 或在 chrony.conf 中以 PHC 作权威参考源并叠加多台 NTP 作跨源防投毒仲裁：
# refclock PHC /dev/ptp0 poll 2 dpoll -2 offset 0 trust prefer
```

### 3.2 四种授时架构的端到端误差预算与 $`2\varepsilon`$ 提交等待代价

机群升级精准授时最常见的决策失误是「只买支持 PTP 的网卡，舍不得换掉机房里的普通交换机」，或者在分布式数据库架构评审时拍脑袋估算时间不确定度。端到端时钟误差上界 $`\varepsilon_{\text{worst}}`$ 必须沿物理链路的五个独立误差源逐项拆解求和（同时核对统计独立假设下的均方根值 RSS）：

$$\varepsilon_{\text{worst}} = \varepsilon_{\text{GM}} + \varepsilon_{\text{switch}} + \varepsilon_{\text{cable}} + \varepsilon_{\text{NIC}} + \varepsilon_{\text{OS}}, \qquad \varepsilon_{\text{RSS}} = \sqrt{\varepsilon_{\text{GM}}^2 + \varepsilon_{\text{switch}}^2 + \varepsilon_{\text{cable}}^2 + \varepsilon_{\text{NIC}}^2 + \varepsilon_{\text{OS}}^2}$$

在 Google Spanner TrueTime 风格的全局强一致分布式事务中，每台机器只知道真实物理时刻 $`t_{\text{abs}}`$ 必定落在区间 $`[\text{earliest}, \text{latest}] = [t_{\text{local}} - \varepsilon, t_{\text{local}} + \varepsilon]`$ 内 [[9]](https://www.usenix.org/conference/osdi12/technical-sessions/presentation/corbett)。为了保证事务 $`T_2`$ 若在物理时间上晚于 $`T_1`$ 提交则必定拿到严格更大的时间戳（外部一致性），协调者在选定提交时间戳 $`s = \text{latest}`$ 后，必须强制阻塞提交等待（Commit Wait）直到本机 `earliest > s`——最坏情况下等待时长恰好等于不确定度窗口宽度 $`2\varepsilon`$。

下面基于 `calc/24.py` 模型 3，把四种典型生产授时架构的五段误差分解、最坏上界、PHC 裸误差与 $`2\varepsilon`$ 提交等待代价全部摆在同一张表里对照：

![缺 PTP 交换机时网卡硬件戳仍剩 45.4 us，全链路 BC/TC 才压进 0.57 us](assets/24-fleet-time-sync-ptp-chrony-dst/fig-06.svg)

| 授时架构（4 跳机房基准算例） | GM 源误差 | 交换机排队误差 | 光纤非对称 | 网卡打点误差 | OS 伺服误差 | 最坏误差上界 $`\varepsilon_{\text{worst}}`$ | 统计 RSS | 仅 PHC 上界 | $`2\varepsilon`$ 提交等待 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 机房软件 NTP（4 跳普通交换机） | 0.05 us | 250.00 us | 0.05 us | 120.00 us | 80.00 us | 450.10 us | 288.62 us | 370.10 us | 900.20 us |
| 网卡硬件 PTP + 普通非 PTP 交换机 | 0.05 us | 45.00 us | 0.05 us | 0.04 us | 0.25 us | 45.39 us | 45.00 us | 45.14 us | 90.78 us |
| 公有云虚拟 PHC（AWS ENA `/dev/ptp0`） | 1.00 us | 0.00 us | 0.00 us | 8.00 us | 6.00 us | 15.00 us | 10.05 us | 9.00 us | 30.00 us |
| 全链路硬件 PTP（BC/TC + PHC + `phc2sys`） | 0.03 us | 0.20 us | 0.05 us | 0.04 us | 0.25 us | 0.57 us | 0.33 us | 0.32 us | 1.14 us |

这组误差分解直接打破了三个工程迷思：

1. **普通交换机排队会瞬间淹没 40 ns 的网卡硬件戳**：对比第 2 行与第 4 行，宿主机侧网卡打点误差已经压到 0.04 us（40 ns）、`phc2sys` 伺服仅 0.25 us（250 ns），但因为沿途 4 跳普通交换机不支持 BC/TC 驻留补偿，高峰微突发单向队列抖动高达 45.00 us，占去总误差的 99.1%，导致全链路最坏上界卡死在 45.39 us，与全链路硬件 PTP 的 0.57 us 相差整整 79.6 倍。如果在非 PTP 交换机网络上强行大规模铺开单播 PTP，不仅拿不到亚微秒精度，还会因为高频 `Sync`/`Delay_Req` 报文加重交换机控制面负担（若仍需在旧网压低 NTP 误差，采用软件/硬件混合时间戳的优化 NTP 架构——如 Meta 在无 TC 交换机网络上先期落地的硬件时间戳 NTP 或透明单播 PTP 滤波方案——性价比更高 [[7]](https://engineering.fb.com/2022/11/21/production-engineering/future-computing-ptp/)）。
2. **全链路硬件 PTP 可将 $`2\varepsilon`$ 提交等待压低 789.6 倍**：从软件 NTP 的 450.10 us 升级到全链路硬件 PTP 的 0.57 us（570 ns），不确定度收紧 789.6 倍，对应的强一致事务 $`2\varepsilon`$ 提交等待从将近 1 ms（900.20 us）骤降至微不足道的 1.14 us——对于高频交易与内存型分布式数据库，这意味着跨节点物理时间排序不再是延迟主瓶颈。若应用直接通过 `SO_TIMESTAMPING` 消费网卡 PHC 硬件时间戳而不经 OS 时钟，裸上界甚至仅 0.32 us（320 ns）。
3. **跨机光纤非对称与温度漂移是亚微秒级的最后边界**：在全链路硬件 PTP 压进 0.57 us 后，收发两根光纤若长度相差 10 m（光在光纤中传播约 5 ns/m，单向差 50 ns，折半误差 25 ns），或者不同波长在单纤双向（BiDi）光模块里的折射率差，都开始占到总预算的近 10%。机房骨干互联若追求百纳秒级，必须在施工验收阶段做光纤等长配对并在 `ptp4l` 配置 `delayAsymmetry` 静态补偿。

### 3.3 从物理机 PTP 到云上虚拟 PHC 与容器集群透传

在公有云虚拟化或 Kubernetes 容器集群中，租户往往无法直接控制底层物理交换机或挂载卫星天线。现代云平台与内核演化出了两条成熟路径，把宿主机底层的硬件授时红利安全透传给上层负载：

- **公有云虚拟 PHC 与有界误差守护进程（AWS ENA `/dev/ptp0` + ClockBound）**：在 AWS Nitro 等新一代虚拟化架构下，物理宿主机先通过机房底层 GNSS + 原子钟 + 硬件 PTP 链路把宿主机时钟锁进微秒级，再通过 ENA 虚拟网卡向 EC2 客户机直接暴露一个虚拟 PTP 硬件时钟设备 `/dev/ptp0`（配合内核 `ena` 驱动或 KVM 的 `ptp_kvm` 设备）[[8]](https://aws.amazon.com/blogs/compute/its-about-time-microsecond-accurate-clocks-on-amazon-ec2-instances/)。客户机里的 `chronyd` 通过 `refclock PHC /dev/ptp0` 毫秒级本地采样，跳过全部网络跳数，把误差上界压至 15.00 us（比传统机房软件 NTP 收紧 30.0 倍，$`2\varepsilon`$ 降至 30.00 us）。更关键的是，AWS 开源的 `ClockBound` 守护进程不再只给业务吐一个裸时间戳，而是结合 `chronyd` 实时根离散度、本地漂移率与失联时长，直接通过共享内存向数据库提供类似 TrueTime 的 `[earliest, latest]` 误差区间 API，并在时钟失步时显式返回 `UNSYNCHRONIZED` 状态阻断危险提交 [[16]](https://github.com/aws/clock-bound)。
- **Kubernetes 集群时间隔离规范**：Linux 尚未（也不宜）对普通应用开放独立的时钟调整特权。默认情况下所有容器共享宿主机的 `CLOCK_REALTIME` 与 `CLOCK_MONOTONIC`（Time Namespace 仅允许做静态开机偏移量 `boottime/monotonic` 偏移用于快照迁移，不改变频率同步）。生产 K8s 集群严禁授予业务 Pod `CAP_SYS_TIME` 能力，时间同步统一由宿主机 `systemd` 或带特权的节点级 `DaemonSet`（如 `linuxptp-daemon`）单点接管；业务容器若需读取有界误差区间，则通过只读 `hostPath` 挂载 `ClockBound` 或本地时间状态共享内存文件，绝不允许在容器里另起第二个 `chronyd`/`ntpd` 与宿主机争夺 `adjtimex` 控制权。

---

## 第 4 章 · GNSS 抗干扰、原子钟保持、闰秒 Smear 与夏令时治理

硬件 PTP 与 `chrony` 解决了「把时间从机房源头精准送到万台宿主机」的传输问题；但在真实世界里，最大的系统性灾难往往发生在两个极端：源头本身遭干扰或欺骗，以及全球人类日历规则（闰秒、夏令时与 `tzdata` 变更）向底层机器时间注入非连续跳变。

### 4.1 GNSS 干扰、欺骗与四道纵深防御

数据中心最顶层的 Stratum 0 / Grandmaster 主时钟普遍依赖天台 GNSS（GPS、Galileo、北斗、GLONASS）接收机吐出的 1PPS（每秒脉冲）与 TOD（日时报文）信号。然而卫星信号到达地面时功率极其微弱（约 -130 dBm），在城市楼宇密集区、港口机场周边或恶意无线电环境下，极易遭遇三类威胁：无意或恶意的同频压制干扰（Jamming）、伪造广播星历缓慢拉偏时间的欺骗攻击（Spoofing），以及台风雷暴或施工剪断天馈线导致的物理断联 [[17]](https://csrc.nist.gov/pubs/ir/8323/r1/final)。

如果一个机房只装了单台仅收 GPS L1 单频的便宜授时盒，且业务集群所有宿主机都盲从这一套 Grandmaster，那么一次持续两小时的卫星信号干扰就会拖着整座数据中心的时钟脱轨，甚至被欺骗信号牵引着整体偏移数秒。按照 NIST IR 8323r1 PNT 韧性框架与 Meta / OCP Time Appliances Project 的生产实践，数据中心级时间源必须构筑四道纵深防线 [[7]](https://engineering.fb.com/2022/11/21/production-engineering/future-computing-ptp/) [[17]](https://csrc.nist.gov/pubs/ir/8323/r1/final) [[18]](https://github.com/Time-Appliances-Project/Time-Card)：

![防 GNSS 干扰与单点投毒须组合多星座、铷钟保持与跨中心光纤互校](assets/24-fleet-time-sync-ptp-chrony-dst/fig-07.svg)

1. **物理层多星座双频与欺骗检测**：天台部署高仰角抗遮挡天线，接收机同时锁定 GPS + Galileo + 北斗双频信号并开启静态坐标锁定——坐标位移、$`C/N_0`$ 突跳或星座解算差超 100 ns 即判欺骗并切离 GNSS。
2. **本地 OCP Time Card + 原子钟 Holdover**：切离 GNSS 后由开源 OCP Time Card（多星座接收器 + FPGA 硬件戳 + 板载高稳钟）接管 [[18]](https://github.com/Time-Appliances-Project/Time-Card)。对照模型 1：OCXO（50 ppb）在 100 us SLA 下仅撑 33.3 min；CSAC（1 ppb）撑 27.78 h（24 h 漂 86.4 us）；微型铷钟 MAC（0.01 ppb）断星 24 h 仅漂 0.864 us，在 1 us SLA 下亦可撑 27.78 h。
3. **跨数据中心光纤互校**：同城或邻近机房通过低抖动专线光纤建立跨 DC PTP/NTP 互校链路，当园区 A 的 GNSS 受扰偏移数百微秒时，与机房 B、C 比对即刻剔除污染源。
4. **宿主机 4–5 源投票与失步熔断**：宿主机 `chronyd` 同时接入本地 PTP PHC 与 4 台跨机柜/跨 AZ NTP 源（`minsources 3`），借助 Marzullo 拦截投毒；强一致存储误差上界越界即阻断租约续期。

### 4.2 闰秒处理机制、Smear 数学模型与混跑脑裂危机

地球自转速度受潮汐摩擦与地壳质量分布变化影响并不均匀，为了让民用太阳时（UT1）与均匀原子时（TAI）的偏差保持在 0.9 s 以内，国际地球自转服务机构（IERS）自 1972 年起不定期在 6 月 30 日或 12 月 31 日的 UTC 午夜插入一个额外秒 `23:59:60`（正闰秒，历史上已插入 27 次，使 TAI 领先 UTC 37 s；理论上还存在跳过 `23:59:59` 的负闰秒）。

在 POSIX 标准里，每天被硬编码为精确 86,400 s，无法表达 `23:59:60`。标准 Linux 内核收到 NTP 报文的 `LI`（Leap Indicator）标志后，在午夜的原生动作是把 `23:59:59` 重复走两遍——在 `00:00:00` 瞬间将 `CLOCK_REALTIME` 回拨 1,000 ms。这种剧烈阶跃引发了历史上诸多系统崩溃。

为了消灭午夜回拨，Google、AWS、Meta 等云厂商普遍采用闰秒摊平（Leap Smearing）策略：不向宿主机播报 `LI` 闰秒标志，而是在午夜前后的长窗口 $`W`$ 内主动把时间服务器的频率轻微调慢，把多出来的 1 s 无缝抹匀到数万秒之中 [[10]](https://developers.google.com/time/smear)。以 +1 s 正闰秒为例，最常见的两类数学曲线为：

- **居中线性 Smear（窗口 $`W`$，如 24 h = 86,400 s，范围 $`t \in [-W/2, +W/2]`$）**：全程恒定调慢速率 $`r_{\text{lin}} = \Delta t / W`$，无斜率突变点，利于下游 `chronyd`/`ntpd` 的 PLL/PI 频率环平稳追踪。
- **居中余弦 Smear（窗口 $`W`$）**：累计偏移曲线为 $`s(t) = \frac{\Delta t}{2}\!\left[1 - \cos\!\left(\frac{\pi (t + W/2)}{W}\right)\right]`$，两端起止斜率为 0，但在午夜中点 $`t = 0`$ 处达到最大瞬时频偏 $`r_{\text{cos,peak}} = \frac{\pi \cdot \Delta t}{2W} \approx 1.571 \cdot r_{\text{lin}}`$。

依据 `calc/24.py` 模型 4（可用 `python3 tools/arith.py smear 1 24` 复算），对比五种闰秒策略的频偏代价与相对标准 UTC 的最大偏移：

| 闰秒处理策略（+1 s 正闰秒） | 摊平窗口 $`W`$ | 峰值频偏 | 相对标准 UTC 峰值偏移 | 午夜瞬时硬跳变 | 工程评价 |
|---|---:|---:|---:|---:|---|
| UTC 硬回拨（`step / system`） | 0 h | 0.000 ppm | 0.0 ms | -1,000.0 ms | 严禁用于运行期在线集群，易引爆负差值与定时活锁 |
| 24 h 居中线性 Smear（Google / AWS） | 24.0 h | -11.574 ppm | ±500.0 ms | 0.0 ms | 业界事实标准：频偏温和且恒定，易被下游伺服跟踪 |
| 24 h 居中余弦 Smear | 24.0 h | -18.181 ppm | ±500.0 ms | 0.0 ms | 峰值频偏为线性的 1.571 倍，对 PLL 跟踪阶跃更敏感 |
| 12 h 居中线性 Smear | 12.0 h | -23.148 ppm | ±500.0 ms | 0.0 ms | 频偏翻倍，仅适用于对 UTC 偏差持续时长敏感场景 |
| 午夜后 12 h 拖尾 Smear（Trailing） | 12.0 h | -23.148 ppm | +1,000.0 ms | 0.0 ms | 午夜瞬间相对 UTC 领先整 1 s，跨池混跑裂口最大 |

然而 Smear 并非没有代价的银弹——其最大工程杀手是跨机群混跑不同策略。下面追踪 `calc/24.py` 模型 4 输出的午夜前后 24 h 轨迹，观察三类 Smear 相对标准 UTC（0 ms 基准线）的墙钟偏移演变：

![居中线性 Smear 压低频偏至 11.6 ppm，但混跑未 Smear 节点午夜裂开 500 ms](assets/24-fleet-time-sync-ptp-chrony-dst/fig-08.svg)

| 相对 UTC 午夜时刻 | 24 h 居中线性 vs UTC | 24 h 居中余弦 vs UTC | 午夜后 12 h 拖尾 vs UTC | 线性 Smear 与硬回拨池相对裂口 | 线性 Smear 与拖尾池相对裂口 |
|---|---:|---:|---:|---:|---:|
| -12 h（12:00 UTC） | 0.0 ms | 0.0 ms | 0.0 ms | 0.0 ms | 0.0 ms |
| -6 h（18:00 UTC） | -250.0 ms | -146.4 ms | 0.0 ms | 250.0 ms | 250.0 ms |
| -3 h（21:00 UTC） | -375.0 ms | -308.7 ms | 0.0 ms | 375.0 ms | 375.0 ms |
| 00:00-（午夜前夕） | -500.0 ms | -500.0 ms | 0.0 ms | 500.0 ms | 500.0 ms |
| 00:00+（午夜回拨后） | +500.0 ms | +500.0 ms | +1,000.0 ms | 500.0 ms | 500.0 ms |
| +3 h（03:00 UTC） | +375.0 ms | +308.7 ms | +750.0 ms | 375.0 ms | 375.0 ms |
| +6 h（06:00 UTC） | +250.0 ms | +146.4 ms | +500.0 ms | 250.0 ms | 250.0 ms |
| +12 h（12:00 UTC） | 0.0 ms | 0.0 ms | 0.0 ms | 0.0 ms | 0.0 ms |

风险非常直观：若一个混合云或跨机房数据库集群里，公有云 A 区域同步 24 h 居中线性 Smear NTP，而自建机房 B 区域同步标准未 Smear UTC 源，那么从闰秒前 12 h 起两池时钟逐渐分道扬镳，到午夜 00:00 前夕稳稳撕开 500.0 ms 裂口（若 B 池采用午夜后 12 h 拖尾 Smear，午夜后相对未 Smear 节点裂口更达 1,000.0 ms）；若宿主机同时配了 2 台 Smear 源与 2 台非 Smear 源，更会把 `chronyd` 的 Marzullo 投票拖入 2 对 2 脑裂失锁。因此，整个互联互通的集群必须执行全域唯一闰秒口径——要么全网统一上游 24 h 居中线性 Smear（下游严禁重复回拨或混接外部公网池），要么全网统一标准 UTC 叠加下游一致的 `leapsecmode slew`。

值得同步关注的长期演进趋势是：2022 年 11 月第 27 届国际计量大会（CGPM）通过第 4 号决议，决定在 2035 年或之前放宽 UT1 与 UTC 的最大偏差阈值，从而实质上终结常规闰秒插入 [[19]](https://www.bipm.org/en/cgpm-2022/resolution-4)。然而在 2035 年正式落地之前，地球近年自转微幅加速甚至让学界首次严肃讨论「历史上第一个负闰秒（删掉 `23:59:59`）」的可能性——对软件生态而言，负闰秒从未在真实互联网大规模演练过，Smear 策略需要反向加快频率 +11.574 ppm，业务和内核在 2026–2035 过渡期仍必须定期用离线沙箱演练正/负闰秒回归测试，切不可提前放松戒备。

### 4.3 夏令时（DST）与 `tzdata` 变更治理

相比数年才出现一次的闰秒，夏令时（Daylight Saving Time，DST）每年在欧美、澳洲、智利等数十个时区稳定上演两次，且各国政府随时可能通过立法提前数周临时取消或调整切换日期。夏令时在本地时间轴上制造两类结构性奇点：

- **春季拨快（Spring Forward，如 01:59:59 直接跳至 03:00:00）**：本地 `02:00`–`02:59` 这一整小时在日历上彻底蒸发。凡配置了本地时区 `02:30` 运行的批处理、日切对账或证书续签 `cron` 任务将直接静默跳过，直到次日才被发现漏跑。
- **秋季拨慢（Fall Back，如 01:59:59 回拨至 01:00:00）**：本地 `01:00`–`01:59` 在同一天真实重演两遍。本地日志时间戳出现一小时倒流与重叠；配置了 `01:30` 的非幂等计费任务会双倍扣款；未带时区偏移量（Naive Datetime）落库的订单记录根本无法区分属于首次 01:30 还是二次 01:30。

防范夏令时与 `tzdata` 漂移的工程铁律有三条：第一，所有服务器操作系统、容器镜像、数据库实例、消息队列、日志落盘与调度器（`cron` / Kubernetes `CronJob`）一律强制锁定 `TZ=UTC`（`/etc/localtime -> /usr/share/zoneinfo/UTC`），仅在面向终端用户的最外层前端或报表展现层按用户偏好动态换算本地时区；第二，跨服务接口与存储字段统一使用带显式时区偏移的 RFC 3339 / ISO 8601 字符串或 UTC Unix Epoch 整数，严禁裸存无时区本地时间；第三，针对必须在展现层或合规报表层做本地时区换算的服务，建立 IANA `tzdata` 变更自动追踪流水线——同步升级 OS `tzdata`、容器 JVM（`tzupdater`）、Python（`tzdata` wheel）、Go（`time/tzdata` 静态嵌入）与 PostgreSQL/MySQL 时区表，避免上游 OS 与下游运行时因规则版本错位差出整整 1 小时 [[20]](https://www.iana.org/time-zones)。

### 4.4 时间异常三层定界决策树

值班收到「节点偏移超阈值」「`chronyd` 失锁」「分布式锁异常双主」或「定时任务漏跑/重跑」告警时，严禁盲目重启 `chronyd` 或直接敲 `chronyc makestep` 硬拨时钟（这会抹掉现场甚至把软偏移变成硬回拨雪崩）。应遵循下方三层定界树自底向上只读排查：

![时间异常排查先判时钟源退化、再分网络非对称与策略分裂](assets/24-fleet-time-sync-ptp-chrony-dst/fig-09.svg)

```bash
# 黄金 30 秒只读定界命令包（零写副作用，严禁直接执行 makestep）
$ cat /sys/devices/system/clocksource/clocksource0/current_clocksource
$ chronyc tracking && chronyc sources -v && chronyc sourcestats -v
$ timedatectl status
$ ls -l /etc/localtime && zdump -v /etc/localtime | tail -n 6
# 若节点启用了硬件 PTP，同步检查 PHC 锁相状态与端口角色
$ pmc -u -b 0 'GET CURRENT_DATA_SET' 'GET TIME_STATUS_NP' 'GET PORT_DATA_SET'
```

1. **第一层：单机时钟源与硬件晶振层**。先确认 `current_clocksource` 是否仍是 `tsc`/`kvm-clock`；若跌至 `hpet`/`acpi_pm`，直指 BIOS/内核 TSC 失稳。再看 `chronyc tracking` 的 `Frequency`：若单台机器固有漂移长期高于 100 ppm 或随负载温度剧烈摆动，实锤主板晶振硬件退化，直接隔离报修换板。
2. **第二层：网络与授时骨干层**。若本机硬件健康，检查 `chronyc sources -v` 中的 `Reach`（八进制 `377` 为最近 8 次全达）与状态符。若出现批量 `?` 查防火墙/UDP 123 与交换机 ACL；若单源标 `x` 且 `sourcestats` 偏移稳定偏离其余源数毫秒，查该路径是否出现非对称路由或该上游源自身 GNSS 失锁；PTP 节点则用 `pmc` 核查 `gmPresent`、`master_offset` 与 `portState` 是否停留在 `SLAVE` 稳态。
3. **第三层：闰秒与时区语义层**。若 `chronyc tracking` 与 `ptp4l` 偏移均在微秒级却依然出现负耗时、午夜节点间差 500 ms、或早晚整点任务异常，立即排查三件事：两端主机是否混跑了 Smear 与非 Smear 上游源；业务代码是否误用 `CLOCK_REALTIME` 替代 `CLOCK_MONOTONIC`；以及节点 `TZ` 或运行时内置 `tzdata` 版本是否偏离全局 UTC 基线。

---

## 第 5 章 · 机群时间与跳变故障复盘

以下复盘四起覆盖真实公开事件与机群级量化推演的经典时间故障，剖析底层时钟回拨、代码误用墙钟、Smear 混跑脑裂与非 PTP 网络叠加断源漂移如何演变为服务中断。

### 5.1 【公开事件·审计报告】2012 年 6 月 Linux 闰秒 `hrtimer` 缺陷致机群高负载活锁

事件经过与公开根因：2012 年 6 月 30 日 23:59:60 UTC 正闰秒插入瞬间，大批运行 Linux 内核的服务器（涵盖 Java、MySQL、Hadoop 等高并发定时唤醒负载）出现 CPU 负载骤升甚至活锁 [[21]](https://lwn.net/Articles/504744/)。LWN.net 披露的内核根因显示：内核在午夜执行 1 s 闰秒回拨更新墙钟基时漏调 `clock_was_set()` 刷新 `hrtimer` 偏移缓存，致使 `hrtimer` 认为当前时刻提前了 1 s，所有小于 1 s 的短定时器入队即被判已到期并唤醒线程，用户态重新挂起又瞬间触发，形成空转死循环推满整机 CPU，直至手动重置日期触发 `clock_was_set()` 才缓解 [[21]](https://lwn.net/Articles/504744/)。

机群治理教训：标准 UTC 午夜硬回拨在内核定时器与中间件链路上耦合极脆；生产机群须全面改用全域一致闰秒平滑（统一 24 h 居中线性 Smear 或一致的 `leapsecmode slew`），并将短超时统一绑定 `CLOCK_MONOTONIC`。

### 5.2 【公开事故】2017 年 1 月 Cloudflare RRDNS 闰秒负差值 Panic 致边缘 DNS 报错

事件经过与公开根因：2017 年 1 月 1 日 00:00:00 UTC 正闰秒插入瞬间，Cloudflare 边缘负责解析上游权威 DNS 的 Go 服务 `RRDNS` 报错，峰值约影响 0.2% 解析请求并持续约 6 h（00:00 至 06:45 UTC 修复完成）[[22]](https://blog.cloudflare.com/how-and-why-the-leap-second-affected-cloudflare-dns/)。官方复盘直指一行 Go 1.6 代码：按历史延迟给上游加权选路时对两次 `time.Now()` 相减，因 Go 1.6 仅读可回拨的 `CLOCK_REALTIME`，午夜回拨 1 s 产生负差值传入 `rand.Int63n()` 触发 `panic`，导致处理协程崩溃 [[22]](https://blog.cloudflare.com/how-and-why-the-leap-second-affected-cloudflare-dns/)。

机群治理教训：该事故推动 Go 1.9 在 `time.Time` 内建单调读数。工程上须落地三条规矩：时间差、限流与超时强绑单调时钟且对外部时间差做 `max(0, delta)` 防御；闰秒前在预发环境跑通回拨与 Smear 混沌压测；禁止可预见的单点时间异常触发进程级 `panic`。

### 5.3 【示意】跨机房混跑 24 h 居中线性 Smear 与标准 UTC 硬回拨池致午夜 500 ms 脑裂与租约双主

场景还原（对应 `calc/24.py` 模型 4 与模型 1 算例）：某跨同城双机房分布式元数据库设 500 ms 主租约保护带。公有云机房 A 对接 24 h 居中线性 Smear（-11.574 ppm），自建机房 B 执行标准 UTC 午夜硬回拨。正闰秒前 12 h（12:00 UTC）起机房 A 持续放慢，18:00 落后 250.0 ms、21:00 落后 375.0 ms、23:59:59 前夕精准拉开 500.0 ms 触碰保护带上限。机房 A 原主按较慢墙钟认为租约未过期继续放行写请求，机房 B 按标准 UTC 判定超时抢主，引发双主并发写与 MVCC 因果倒置；午夜回拨后机房 B 倒退 1,000 ms，偏移反转为机房 A 领先 +500.0 ms，再起二次震荡。

根因与加固：跨机房互联系统须执行全域唯一闰秒口径（B 池统一改 24 h 居中线性 Smear 并禁混接外部源）；租约续期全部迁至 `CLOCK_MONOTONIC` + 逻辑任期；新增跨池相对偏移巡检，超保护带 25%（125 ms）即熔断写入。

### 5.4 【示意】普通非 PTP 交换机叠加路由非对称与主板晶振 50 ppm 断源拖垮分布式事务提交等待

场景还原（对应 `calc/24.py` 模型 1–3 算例）：某数据库池换装 PTP 硬件网卡跑 `ptp4l`，却保留 4 跳普通非 PTP 交换机。虽然网卡打点仅 0.04 us，但交换机排队贡献 45.00 us，总误差卡在 45.39 us（比全链路 0.57 us 差 79.6 倍），$`2\varepsilon`$ 提交等待达 90.78 us。随后一次 ACL 变更误封备用校验口，仅剩的 2 台源在 1 台重启后因另一台跨 AZ 非对称 ECMP（1.0 ms / 3.0 ms）带入 -1.00 ms 偏差失锁；50 ppm 主板节点进入盲飞后仅 100.0 s 即因反向 100 ppm 漂移突破 10 ms 事务界限，触发写熔断半小时。

根因与加固：高精池须升级 ToR/Spine 支持 BC/TC 驻留补偿（或改用 15.00 us 虚拟 PHC）将 $`2\varepsilon`$ 压进 1.14 us；上游源扩至 5 台配 `minsources 3` 消除 2 源脑裂；将 UDP 123、TCP 4460 与 UDP 319/320 列入 ACL 保护白名单。

---

## 第 6 章 · 值班 Runbook 检查清单

新机房交付、授时升级、分布式数据库评审及闰秒/夏令时窗口前，值班 SRE 逐项核验并留存以下 12 项量化记录：

- [ ] **1. 锁定 `tsc`/`kvm-clock` 与 `vDSO` 生效**：查 `/sys/devices/system/clocksource/clocksource0/current_clocksource` 与 `dmesg`。阈值：裸金属 100% 为 `tsc`（带 `constant_tsc`、`nonstop_tsc`），KVM 虚机为 `kvm-clock`/`tsc`，零 `hpet`/`acpi_pm` 退化。动作：退化节点摘流修 BIOS `IA32_TSC_ADJUST` 与 SMI 后恢复。
- [ ] **2. 隔离晶振老化与高频偏主板**：巡检 `chronyc tracking` 的 `Frequency`。阈值：稳态频偏 $`\le 50\text{ ppm}`$ 为健康，$`> 100\text{ ppm}`$（断源 24 h 漂 8.64 s）判硬件劣化。动作：超 100 ppm 节点打污点报修换板，严禁调大 `maxdrift` 掩盖。
- [ ] **3. 运行期禁 Step 与保守 Slew 限速**：审计 `/etc/chrony.conf`。阈值：仅允许开机 `makestep 1.0 3`（禁运行期无限跳变）；数据库、计费与共识节点 `maxslewrate` 锁在 500–1,000 ppm（秒宽变形 $`\le 0.1\%`$）。动作：清退 `cron` 定时 `ntpdate`，整改高危配置后方准上线。
- [ ] **4. 上游 4–5 源冗余与 `minsources 3` 投票**：查 `chronyc sources -v`。阈值：每机配 4–5 个跨机柜/跨 AZ 独立源，`minsources >= 3`，在线合格源（`*`/`+`）$`\ge 3`$，禁 1 源盲信与 2 源脑裂。动作：维护单源前确认余下健康源不少于 3 台；跨区边界启用 RFC 8915 `nts`。
- [ ] **5. 近源拓扑与非对称误差上界核验**：查 `chronyc tracking` 的 `Root delay` 与 `sourcestats`。阈值：同机房主源 RTT $`< 1.0\text{ ms}`$（非对称上界 $`< 0.5\text{ ms}`$），严禁直连跨地域公网源。动作：单源持续偏移 > 1 ms 或标 `x` 时排查 ECMP 路由对称性与队列拥塞。
- [ ] **6. 全链路硬件 PTP 逐段验收**：对高精度池查 `ethtool -T`、`pmc` 与 `phc2sys`。阈值：网卡支持硬件收发戳、交换机启用 BC/TC 驻留补偿（否则 4 跳普通交换机留 45.39 us），全链路偏移 $`< 570\text{ ns}`$（PHC $`< 320\text{ ns}`$）。动作：非 PTP 交换机网下偏移 > 10 us 时改走硬件戳 NTP 或升级 BC/TC。
- [ ] **7. 公有云虚拟 PHC 与 ClockBound 校验**：查 `/dev/ptp0` 与 `clockbound`。阈值：`chronyd` 绑定 `refclock PHC /dev/ptp0`，误差上界 $`\le 15.0\text{ us}`$（$`2\varepsilon \le 30.0\text{ us}`$），状态 `SYNCHRONIZED`。动作：禁业务容器加 `CAP_SYS_TIME` 或另起时间进程，仅只读共享内存暴露误差区间。
- [ ] **8. GNSS 防欺骗、原子钟 Holdover 与跨 DC 互校**：查 Grandmaster / OCP Time Card 锁星与坐标锁定状态。阈值：锁定 $`\ge 2`$ 星座双频并开欺骗检测，核心机房配 CSAC（100 us 撑 27.78 h）或 MAC 铷钟（24 h 飘 0.864 us）及 $`\ge 2`$ 条跨 DC 光纤互校。动作：每半年拔天线演练 Holdover。
- [ ] **9. 分布式租约失步熔断配置**：按 `calc/24.py` 模型 1 复算双机 100 ppm 击穿时长（10 ms 对应 100 s、500 ms 对应 1.39 h）。阈值：上游失锁告警短于击穿时长 20%，误差上界超保护带 50% 自动写熔断或让出租约。动作：租约与心跳绑定 `CLOCK_MONOTONIC` + 逻辑任期。
- [ ] **10. 闰秒全网单一策略审计**：核查多云、自建机房与边缘池上游闰秒口径。阈值：互联集群 100% 统一口径（推荐 24 h 居中线性 Smear，-11.574 ppm），严禁 Smear 与硬回拨池混跑（午夜裂开 500.0 ms）。动作：IERS 公告正/负闰秒前 60 天在沙箱完成全链路回归。
- [ ] **11. 全链路 `TZ=UTC` 与 `tzdata` 版本对齐**：查 `/etc/localtime`、`timedatectl` 与各运行时 `tzdata`。阈值：100% 服务器、容器、DB、日志与 `cron`/K8s `CronJob` 锁定 `Etc/UTC`，OS/JVM/Python/Go/DB 的 `tzdata` 版本一致且滞后 IANA 不超 30 天。动作：禁无时区本地时间入库或按本地 DST 编排日切账务。
- [ ] **12. 代码静态门禁封堵墙钟差值**：在网关、存储与中间件 CI 扫描 `currentTimeMillis()`、`time.time()`、`gettimeofday()` 相减逻辑。阈值：超时、RTT、令牌桶与退避 100% 绑定 `CLOCK_MONOTONIC`，跨机时间差做非负防御校验。动作：检出违规即阻断合入，杜绝负差值 Panic。

## 延伸阅读

- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：深入高精度定时器 `hrtimer` 唤醒链路与 2012 年闰秒触发高负载活锁的调度器背景。
- [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：对照 `vDSO` 零陷入机制与 `tsc` 退化至 `hpet`/`xen` 时引发的系统调用性能悬崖。
- [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：展开虚拟化环境下的 `kvm-clock`、硬件 TSC 缩放与热迁移停顿期间的客户机时钟追赶。
- [SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)：衔接支持 IEEE 1588 硬件时间戳的企业级网卡、SR-IOV 虚拟功能与 DPU 卸载链路。
- [SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md)：结合开机阶段 `makestep` 时序、硬件 RTC 回写与看门狗喂狗时间源隔离。
- [SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)：在全书值班排障总表中检索时钟源退化、闰秒与跨层系统级事故案例。
- [SYS-22｜索引｜系统工程算术速查：七组公式、适用条件与复算脚本](./22-system-arithmetic.md)：使用 `tools/arith.py`（`drift` / `slew` / `smear`）与 `calc/24.py` 复算晶振漂移、调频收敛与 Smear 偏移模型。
- [SYS-23｜硬件与虚拟化｜万台宿主机 OS 与内核大版本原地升级：驱逐预算、kexec 切换与无感灰度回滚](./23-fleet-kernel-os-upgrades.md)：衔接跨机群升级期间维护离线源数量核算与 `kexec` 快速切核后的时钟收敛门禁。

## 参考文献

[1] Linux man-pages Project. clock_gettime(2) — clock and time functions [https://man7.org/linux/man-pages/man2/clock_gettime.2.html](https://man7.org/linux/man-pages/man2/clock_gettime.2.html)

[2] Linux man-pages Project. vdso(7) — overview of the virtual ELF dynamic shared object [https://man7.org/linux/man-pages/man7/vdso.7.html](https://man7.org/linux/man-pages/man7/vdso.7.html)

[3] William J. Riley & David A. Howe (NIST). Handbook of Frequency Stability Analysis (NIST Special Publication 1065, 2008) [https://www.nist.gov/publications/handbook-frequency-stability-analysis](https://www.nist.gov/publications/handbook-frequency-stability-analysis)

[4] Miroslav Lichvar & chrony Project. chrony.conf(5) Configuration Manual (v4.6) [https://chrony-project.org/doc/4.6/chrony.conf.html](https://chrony-project.org/doc/4.6/chrony.conf.html)

[5] David L. Mills, Jim Martin, Jack Burbank & William Kasch. RFC 5905: Network Time Protocol Version 4: Protocol and Algorithms Specification (IETF, 2010) [https://www.rfc-editor.org/rfc/rfc5905](https://www.rfc-editor.org/rfc/rfc5905)

[6] IEEE Instrumentation and Measurement Society. IEEE Std 1588-2019: IEEE Standard for a Precision Clock Synchronization Protocol for Networked Measurement and Control Systems [https://standards.ieee.org/ieee/1588/6825/](https://standards.ieee.org/ieee/1588/6825/)

[7] Ahmad Byagowi & Oleg Obleukhov (Meta Engineering). How Meta Built Precision Time Protocol Infrastructure for the Future of Computing (November 2022) [https://engineering.fb.com/2022/11/21/production-engineering/future-computing-ptp/](https://engineering.fb.com/2022/11/21/production-engineering/future-computing-ptp/)

[8] Amazon Web Services. It's About Time: Microsecond-Accurate Clocks on Amazon EC2 Instances (AWS Compute Blog, November 2023) [https://aws.amazon.com/blogs/compute/its-about-time-microsecond-accurate-clocks-on-amazon-ec2-instances/](https://aws.amazon.com/blogs/compute/its-about-time-microsecond-accurate-clocks-on-amazon-ec2-instances/)

[9] James C. Corbett, Jeffrey Dean, Michael Epstein et al. (Google). Spanner: Google's Globally-Distributed Database (USENIX OSDI, 2012) [https://www.usenix.org/conference/osdi12/technical-sessions/presentation/corbett](https://www.usenix.org/conference/osdi12/technical-sessions/presentation/corbett)

[10] Google Developers. Google Public NTP — Leap Smear [https://developers.google.com/time/smear](https://developers.google.com/time/smear)

[11] Linux Kernel Organization. KVM x86 Timekeeping Documentation (kvm-clock & pvclock) [https://docs.kernel.org/virt/kvm/x86/timekeeping.html](https://docs.kernel.org/virt/kvm/x86/timekeeping.html)

[12] Linux man-pages Project. adjtimex(2) — tune kernel clock [https://man7.org/linux/man-pages/man2/adjtimex.2.html](https://man7.org/linux/man-pages/man2/adjtimex.2.html)

[13] Daniel Franke, Dieter Sibold, Kristof Teichel, Marcus Dansarie & Ragnar Sundblad. RFC 8915: Network Time Security for the Network Time Protocol (IETF, 2020) [https://www.rfc-editor.org/rfc/rfc8915](https://www.rfc-editor.org/rfc/rfc8915)

[14] Linux Kernel Organization. Networking Hardware Timestamping (SO_TIMESTAMPING) [https://docs.kernel.org/networking/timestamping.html](https://docs.kernel.org/networking/timestamping.html)

[15] Richard Cochran et al. The Linux PTP Project (ptp4l / phc2sys / pmc, GitHub) [https://github.com/richardcochran/linuxptp](https://github.com/richardcochran/linuxptp)

[16] Amazon Web Services. ClockBound — Bounded Clock Error Daemon for EC2 (GitHub) [https://github.com/aws/clock-bound](https://github.com/aws/clock-bound)

[17] National Institute of Standards and Technology. NIST IR 8323r1: Foundational PNT Profile — Applying the Cybersecurity Framework for the Responsible Use of Positioning, Navigation, and Timing Services (2023) [https://csrc.nist.gov/pubs/ir/8323/r1/final](https://csrc.nist.gov/pubs/ir/8323/r1/final)

[18] Open Compute Project. Time Appliances Project — Time Card (GitHub) [https://github.com/Time-Appliances-Project/Time-Card](https://github.com/Time-Appliances-Project/Time-Card)

[19] Bureau International des Poids et Mesures (27th CGPM). Resolution 4: On the Use and Future Development of UTC (November 2022) [https://www.bipm.org/en/cgpm-2022/resolution-4](https://www.bipm.org/en/cgpm-2022/resolution-4)

[20] Internet Assigned Numbers Authority (IANA). Time Zone Database (tzdata) [https://www.iana.org/time-zones](https://www.iana.org/time-zones)

[21] Jonathan Corbet. Leaping seconds and looping servers (LWN.net, July 2012) [https://lwn.net/Articles/504744/](https://lwn.net/Articles/504744/)

[22] John Graham-Cumming (Cloudflare). How and why the leap second affected Cloudflare DNS (Cloudflare Blog, January 2017) [https://blog.cloudflare.com/how-and-why-the-leap-second-affected-cloudflare-dns/](https://blog.cloudflare.com/how-and-why-the-leap-second-affected-cloudflare-dns/)

---

上一篇：[SYS-23｜硬件与虚拟化｜万台宿主机 OS 与内核大版本原地升级：驱逐预算、kexec 切换与无感灰度回滚](./23-fleet-kernel-os-upgrades.md) · [目录](./README.md) · 关联：[SYS-05｜系统调用、锁与性能剖析](./05-syscall-lock-ebpf.md)
