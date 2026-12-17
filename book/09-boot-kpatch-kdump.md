# SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog

> 把一台 `512 GiB` 内存、挂载多块 NVMe 的裸金属节点从上电复位稳定送达业务就绪，在零断连下封堵高危内核 CVE，并在 Ring 0 崩溃时用 `4.3 s` 留存现场、靠硬件看门狗自愈，依赖四道底层机制：UEFI 安全启动叠加 TPM 2.0 `PCR 0–11` 度量与 `kexec` `10 s` 热切核、基于 `ftrace` `5 B` 跳板的 `livepatch` 无锁替换、`crashkernel=512M` 配合 `makedumpfile -d 31` 的快速转储，以及 PMU NMI 与主板 BMC `60 s` 硬件看门狗。
> 本篇沿启动、在线修补、崩溃转储与死机自愈四条工程链路逐层拆解固件与内核机制。文中公开数据核对于 2026 年 12 月。

## 核心结论

- **大内存节点冷启动慢在固件内存训练，`kexec` 旁路硬件自检可将切核窗口从 `300 s` 压至 `10 s`**。双路 `512 GiB` DDR5 服务器 POST 信号校准耗时 `180–480 s`（均值约 `300 s`）。UEFI Spec `2.10` 安全启动与 TPM 2.0 固件度量负责 `PCR 0–7` [[1]](https://uefi.org/specifications) [[2]](https://trustedcomputinggroup.org/resource/pc-client-specific-platform-firmware-profile-specification/)，引导器（`PCR 8–9`）与统一内核镜像 UKI（`PCR 11`）继续向下扩展度量链 [[3]](https://uapi-group.org/specifications/specs/unified_kernel_image/)。若无需刷新 BIOS 或微码，用 `kexec -s -l` 直接跳转内存中的新 `vmlinuz` 可在约 `10 s`（典型估算）内重返用户态。
- **`/etc/fstab` 非根数据盘漏写 `nofail`，会把 `12 s` 的并行启动拖入 `90 s` 超时并坠入无网络的 `emergency.target`**。`systemd-fstab-generator` 默认将无 `nofail` 挂载项设为 `local-fs.target` 的强依赖（`Requires=`）[[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)。坏盘阻塞满 `DefaultTimeoutStartSec=90s`（总耗时 `94 s`）后直接切入单用户救援，`sshd.service` 未能拉起，只能靠带外 `ipmitool sol activate` 串口恢复 [[8]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html)。
- **`livepatch` 靠 `ftrace` 函数头 `5 B` 跳板实现 `0 ms` 无感修补，但 D 状态线程会阻塞逐任务一致性收敛**。开启 `CC_USING_FENTRY` 的内核在函数首部预埋 `5 B` NOP，热补丁将其原子改为跳板 `call` 并保留内存与 TCP 状态 [[9]](https://docs.kernel.org/livepatch/livepatch.html) [[13]](https://docs.kernel.org/trace/ftrace.html)。多函数变更须等所有线程离开旧函数栈帧，不可中断睡眠（D 状态）线程会使 `transition=1` 挂起，且无法修改全局结构体内存布局 [[10]](https://github.com/dynup/kpatch) [[12]](https://lpc.events/event/16/contributions/1199/)。
- **Hard Lockup 屏蔽了本地时钟中断，唯有 PMU NMI 能强行切入并借 `makedumpfile -d 31` 在 `4.3 s` 落盘现场**。持 `spin_lock_irqsave` 死循环时连 `hrtimer`（`20 s` Soft Lockup 探针）也被屏蔽，只能靠硬件性能计数器溢出触发 PMU NMI（默认阈值 `10 s`）拉起 `panic()` [[14]](https://docs.kernel.org/admin-guide/lockup-watchdogs.html)。预留 `crashkernel=512M` 后，`makedumpfile -d 31` 剥离无关页并经 `zstd` `2.5x` 压缩，将 `512.0 GiB` 转储压至 `6.4 GiB`，按 `1.6 GB/s` NVMe 仅需 `4.3 s` 写完 [[7]](https://docs.kernel.org/admin-guide/kdump/kdump.html) [[16]](https://github.com/makedumpfile/makedumpfile)。
- **全核关中断叠存储锁死令 `kdump` 失效时，唯有主板 `iTCO` 或 BMC `60 s` 硬件看门狗能保证确定性 RTO**。`systemd` 配 `RuntimeWatchdogSec=30s` 后每 `15 s` 喂 `/dev/watchdog` [[20]](https://docs.kernel.org/watchdog/watchdog-api.html) [[21]](https://0pointer.de/blog/projects/watchdog.html)。内核断喂后，所绑定的芯片组看门狗按 `30 s` 超时复位，独立运行的 IPMI `2.0` BMC 在 `60 s` 拉低主板物理复位引脚，配合控制面 `40 s` 探针摘流在分钟级收敛故障。

本篇从节点韧性底线展开四个工程维度。执行与调度侧审视 `systemd` 依赖图、`livepatch` 栈回溯收敛与软硬 Lockup；地址与容量侧核算 `initramfs` 页释放、`crashkernel=512M` 预留与 `makedumpfile -d 31` 五类页面剥离比。持久化与吞吐侧聚焦坏盘挂载阻塞、`vmcore` `1.6 GB/s` 落盘与 `pstore` 转储；隔离与防护侧贯通 UEFI + TPM 2.0 信任根、热补丁回退与四层硬件看门狗。文中内存容量采用二进制 `KiB / MiB / GiB`，磁盘吞吐采用十进制 `GB/s`（$`10^9\text{ B/s}`$）。

![kexec 旁路固件自检，大内存节点内核切换从 300 s 压至 10 s](assets/09-boot-kpatch-kdump/fig-01.svg)

| 章节 | 回答的线上问题 | 核心固件与内核机制 | 首选观测与操作工具 |
|---|---|---|---|
| 第 1 章 · 启动链路与极速切核 | 为何冷重启要等 `5 min`？漏写 `nofail` 为何失联？ | POST 训练、UEFI/TPM `PCR 0–11`、UKI、`switch_root`、`kexec` | `systemd-analyze`、`tpm2_pcrread`、`kexec` |
| 第 2 章 · 在线内核热补丁 | 高危 CVE 怎样 `0 ms` 不断连修复？`transition=1` 卡在哪？ | `ftrace` `5 B` `__fentry__`、Per-task 栈检查、Shadow 变量 | `kpatch`、`/sys/kernel/livepatch/` |
| 第 3 章 · 崩溃现场留存与解剖 | 死机为何没留 `vmcore`？`512 GiB` 怎样 `4.3 s` 落盘？ | `Oops`、Soft/Hard Lockup、`crashkernel`、`makedumpfile -d 31`、`pstore` | `kdumpctl`、`crash`、`pstore` |
| 第 4 章 · 四层看门狗死机自愈 | SSH、Agent 与中断全挂死时，谁按最后一下电源键？ | `/dev/watchdog`、`RuntimeWatchdogSec=30s`、`iTCO_wdt`、BMC 硬复位 | `wdctl`、`ipmitool mc watchdog` |
| 第 5–6 章 · 事故复盘与 Runbook | 节点双断怎样三步定界？上线前核验哪 12 项红线？ | CrowdStrike 启动死循环复盘、SOL 串口分流树、12 项验收清单 | `ipmitool sol activate`、`sysctl` |

## 第 1 章 · 现代 Linux 启动链路解剖、可信度量与极速切核

从敲下 `reboot` 到 `sshd` 重新监听，底层横跨硬件上电自检、UEFI 固件验签、引导器镜像度量、`initramfs` 根切换与用户态 `PID 1` 并行收敛五个特权阶段；任一环节缺失超时保护或签名校验，都会在批量重启时酿成机房级失联。

### 1.1 POST 内存训练、UEFI 安全启动与 TPM 2.0 PCR 度量链

服务器上电或硬复位后，BMC 释放 CPU 复位引脚进入上电自检（POST）。在插满 `16–24` 根 DDR5 RDIMM（总容量 `512 GiB` 至 `1–2 TiB`）的双路节点上，POST 最耗时的环节是内存信号完整性训练（Memory Training）：内存控制器须逐通道、逐 Rank 扫描读写时序、参考电压与端接电阻以抵消高频串扰，令 `512 GiB` 节点单次冷启动 POST 与 PCIe 枚举耗时高达 `180–480 s`（均值约 `300 s`）。

硬件自检后，遵循 UEFI Specification `2.10` 的固件接管控制权 [[1]](https://uefi.org/specifications)，直接从 FAT32 格式的 EFI 系统分区（ESP）加载 PE/COFF 引导镜像，并由两条机制构筑硬件信任根：

1. **UEFI Secure Boot（主动拒载未签名二进制）**：主板 NVRAM 维护平台密钥（`PK`）、密钥交换密钥（`KEK`）、白名单库（`db`）与吊销哈希黑名单（`dbx`）[[1]](https://uefi.org/specifications)。固件加载 `shimx64.efi`、引导器或内核前逐级核验签名链向 `db` 且未命中 `dbx`，否则当场阻断执行。
2. **TPM 2.0 Measured Boot（不可伪造状态扩展）**：安全启动防不住攻击者利用合法签名的旧内核配恶意启动参数（如 `init=/bin/sh`）提权。遵循 TCG PC Client 规范的度量启动在每跳移交前计算下一跳代码与配置的 SHA-256 摘要，经 `TPM2_PCR_Extend` 单向累加入 TPM 2.0 平台配置寄存器（PCR） [[2]](https://trustedcomputinggroup.org/resource/pc-client-specific-platform-firmware-profile-specification/)：

$$\text{PCR}_{\text{new}} = \text{SHA-256}\!\left(\text{PCR}_{\text{old}} \;\|\; \text{Digest}_{\text{component}}\right)$$

硬件保证 PCR 只能单向扩展、无法覆写回旧值。Linux 重点校验两段寄存器：`PCR 0–7` 记录固件代码、Option ROM 及 Secure Boot 证书状态（`PCR 7`）[[2]](https://trustedcomputinggroup.org/resource/pc-client-specific-platform-firmware-profile-specification/)。在 `PCR 8–11` 中，`PCR 8` 记录 `GRUB2` 命令与 `cmdline`，`PCR 9` 记录 `GRUB2` 读取的内核与 `initrd` 等文件，`PCR 10` 供 IMA 度量日志使用，`PCR 11` 记录统一内核镜像 UKI 各节区哈希 [[3]](https://uapi-group.org/specifications/specs/unified_kernel_image/)。用 `systemd-cryptenroll --tpm2-pcrs=7+11` 将 LUKS2 磁盘密钥封存进 TPM 后，任何篡改 `cmdline` 或替换 `initramfs` 的行为都会改变 `PCR 11`，使 TPM 拒绝解封密钥。

### 1.2 Bootloader 演进（GRUB2 / systemd-boot / UKI）与 initramfs 根切换

传统发行版依赖 GRUB2 解析 `grub.cfg`，分别读取离散的 `vmlinuz` 与宿主机本地生成的无签名 `initramfs.img`。这种架构不仅让 GRUB2 庞大代码库多次曝出安全启动绕过漏洞，未签名的 `initramfs` 也留下篡改缺口。现代零信任平台正转向 `systemd-boot` + UKI（Unified Kernel Image） [[3]](https://uapi-group.org/specifications/specs/unified_kernel_image/)：构建阶段用 `ukify` 将 `systemd-stub`、`.linux` 内核、`.initrd`、固化 `.cmdline` 与 `.uname` 打包进单一 `.efi` 文件整体签名，UEFI 一次验签拉起并逐节扩展进 `PCR 11`，防止拼装篡改。

跳入内核入口后，`vmlinuz` 自解压例程（优选数 `GB/s` 解压速率的 `zstd` 或 `lz4`）展开 `vmlinux`，初始化页表、伙伴分配器、Slab、APIC 与调度器。由于真实根分区（`/`）可能位于专有 RAID 卡、NVMe-oF 或 LUKS 加密卷之上，内核通过 `initramfs` 解开「挂载根盘前先加载根盘驱动」的循环依赖 [[4]](https://docs.kernel.org/filesystems/ramfs-rootfs-initramfs.html)：
1. 内核将随镜像载入内存的 `initramfs` `cpio` 归档解包进内部 `rootfs`（`ramfs`/`tmpfs`），拉起 `/init`（内嵌裁剪版 `systemd` 与 `udev`）。
2. `udev` 枚举总线并按需加载 `nvme`、`megaraid_sas`、`mlx5_core` 等驱动，组装阵列或解密卷后将真实根分区挂载至 `/sysroot`。
3. **为何传统上使用 `switch_root` 而非 `pivot_root`？** 在未引入 `nullfs` 真根挂载点的传统内核（包括 Linux 6.6/6.12 等主流 LTS）中，`initramfs` 所在的内部 `rootfs` 无法通过 `pivot_root` 卸载或迁出；若直接 `chroot`，临时驱动将滞留物理内存。`util-linux` 的 `switch_root` 会先递归 `unlink()` 清空 `rootfs` 释放页框，再将 `/sysroot` `mount --move` 覆盖至 `/`，最后在原 `PID 1` 槽位 `execve("/sbin/init")` 移交宿主机 `systemd`。较新上游内核引入不可变 `nullfs` 作为 VFS 真根后，`pivot_root()` 与卸载 `initramfs` 已可正常工作 [[4]](https://docs.kernel.org/filesystems/ramfs-rootfs-initramfs.html)。

### 1.3 PID 1 systemd 并行依赖图与 fstab 漏写 nofail 的失联陷阱

`systemd` 取代串行 SysVinit 脚本的核心机制是 Socket / D-Bus 预激活与有向无环依赖图（DAG）并行调度 [[5]](https://0pointer.de/blog/projects/systemd.html)。但在配置 `/etc/fstab` 多块数据盘时，一旦混淆顺序原语（`Before=` / `After=`）与强弱依赖原语（`Requires=` vs `Wants=`），就会埋下批量失联隐患 [[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)。

开机早期 `systemd-fstab-generator` 将 `/etc/fstab` 每行翻译为 `.mount` 单元挂入 `local-fs.target`：
- 若非根数据盘（如 `/dev/nvme1n1`）仅写 `defaults` 而漏写 `nofail`，生成器自动为 `local-fs.target` 注入 `Requires=data1.mount` 强绑定，后者又强依赖 `dev-nvme1n1.device` [[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)。
- 正常节点（下图前三条泳道）在 `0–4 s`（`4 s`）完成 `vmlinuz` 解压与 `switch_root`，`4–6 s`（`2 s`）挂齐本地盘达成 `local-fs.target`，`6–12 s`（`6 s`）拉起网络与 `sshd.service`，`12 s` 即对外就绪。
- 一旦该数据盘掉盘或缩容拆盘后未清理 `/etc/fstab`，下次重启第 `4 s` 起系统死等 `dev-nvme1n1.device` 直至耗尽 `DefaultTimeoutStartSec=90s`（停在第 `94 s`）[[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)。因 `Requires=` 强依赖失败，`local-fs.target` 触发 `OnFailure=emergency.target`，在第 `94–110 s` 取消后续全部常规单元，串口停在 `Give root password for maintenance`。排在后面的 `sshd.service` 根本未被拉起，节点无法联网。

![fstab 漏写 nofail 会阻塞 90 s 并把节点打入救援失联](assets/09-boot-kpatch-kdump/fig-02.svg)

为所有非根数据盘补上 `nofail` 后，生成器将其降级为弱依赖 `Wants=` 并解除 `Before=local-fs.target` 门禁 [[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)，主启动链在 `4–12 s`（`8 s`）异步跳过坏盘照常拉起 `sshd.service`。线上可用 `systemd-analyze` 与 `findmnt` 验收启动耗时与挂载合法性：

```bash
# 1. 拆分固件、引导器、内核、initrd 与用户态耗时，并打印最慢关键依赖链
$ systemd-analyze time
Startup finished in 4.812s (firmware) + 1.405s (loader) + 1.920s (kernel) + 2.080s (initrd) + 8.114s (userspace) = 18.331s
$ systemd-analyze critical-chain multi-user.target
multi-user.target @8.092s
└─containerd.service @5.910s +2.180s
  └─network-online.target @5.902s
    └─systemd-networkd-wait-online.service @3.112s +2.789s

# 2. 改完 /etc/fstab 严禁盲目重启，先重载单元并静态校验全部 UUID 与挂载参数
$ systemctl daemon-reload && findmnt --verify --verbose
```

### 1.4 kexec 双内核热切换：绕过硬件自检的 10 s 极速换核

常规 `reboot` 无法绕开 `512 GiB` 服务器 `180–480 s` 的 POST 内存训练。`kexec`（Kernel Execution）允许运行中的旧内核像 `execve()` 一样直接在物理内存里移交控制权给新内核 [[7]](https://docs.kernel.org/admin-guide/kdump/kdump.html)：
1. **预加载（`kexec -s -l`）**：业务运行期通过 `-s`（`--kexec-file-syscall`，或 `-a` 自动协商）走 `kexec_file_load(2)` 校验新 `vmlinuz` 的 Secure Boot PE 签名，将 `purgatory` 校验桩、新内核与新 `initramfs` 预先拷入空闲物理页，对在线业务零干扰。
2. **热切换（`systemctl kexec`）**：停业务卸载文件系统后，内核跳过 ACPI 硬复位，依次调用各 PCIe 驱动 `.shutdown()` 关闭总线 DMA、排空 APIC 中断并停下从核，由引导核直接长跳转至新内核 `startup_64` 入口。

因 DRAM 不断电免训练且跳过固件枚举，切核窗口从平均 `300 s` 降至约 `10 s`。落地须守住两条边界：升级 BIOS 或 CPU 微码仍须物理冷重启；含闭源 RAID/FPGA 驱动的新机型上线前须压测跑通 `20` 轮 `kexec` 循环，确认无残留旧 DMA 踩坏新内核页表。

## 第 2 章 · 不停机修复高危内核 CVE：livepatch / kpatch 一致性模型与边界

`kexec` 虽快至 `10 s`，仍会清空用户态内存并掐断全机长连接。面对 Dirty Pipe（CVE-2022-0847）、`nf_tables` 提权（CVE-2024-1086）等紧急漏洞，内核热补丁（上游 `livepatch`、Red Hat `kpatch`、SUSE `kGraft`）能在不重启节点、保留内存与 TCP 连接的前提下完成在线函数替换 [[9]](https://docs.kernel.org/livepatch/livepatch.html) [[10]](https://github.com/dynup/kpatch) [[11]](https://lwn.net/Articles/596854/)。

### 2.1 基于 ftrace __fentry__ 的 5 B 函数级无锁热跳板

在 SMP 多核机器上直接覆写运行中函数头插入 `5 B` `jmp` 指令，一旦指令横跨 `64 B` 缓存行边界，其他核取到半截指令会当场触发 `#UD` 非法指令 Panic。Linux `livepatch` 复用 `ftrace` 动态追踪基础设施化解了并发改码风险 [[9]](https://docs.kernel.org/livepatch/livepatch.html) [[13]](https://docs.kernel.org/trace/ftrace.html)：
1. **编译期预埋 `5 B` NOP**：发行版内核开启 `-pg -mfentry`（`CC_USING_FENTRY`），编译器在每个非内联函数首条指令前插入 `5 B` 的 `call __fentry__`，启动时统一替换为单条 `5 B` 硬件 NOP（`0f 1f 44 00 00`），常态损耗趋近于零 [[13]](https://docs.kernel.org/trace/ftrace.html)。
2. **运行期原子改写**：执行 `kpatch load` 加载补丁模块后，x86 架构下的 `ftrace` 通过 `text_poke_bp()` 先将首字节原子写为 `0xcc`（`int3` 断点拦截并发核），写完后 `4 B` 偏移再将首字节改为 `0xe8`（`call klp_ftrace_handler`）。
3. **篡改 `regs->ip` 转向新函数**：后续任何线程调用旧函数首指令即跳入 `klp_ftrace_handler`；因栈帧尚未建立，跳板经 RCU 无锁读取 `klp_ops` 栈顶，把保存的 `regs->ip` 改为模块内 `new_func` 地址，返回时直接滑入新版函数执行。

### 2.2 为什么不能直接硬切？kpatch / kGraft 融合的混合一致性模型

单函数简单判空补丁可即时生效，但涉及多函数协同加锁或参数契约变更时直接全局硬切会诱发崩溃。设补丁令新版 `A'()` 调用 `B'()` 前新增获取自旋锁 `L`，而 `B'()` 假定已持锁 `L`；若线程 `T1` 打补丁前已跑在未持锁的旧版 `A()` 中途睡眠，切完跳板后 `T1` 醒来调用 `B()` 就会直接进入新版 `B'()`，当场引发锁错乱崩溃。

初代 `kpatch` 靠 `stop_machine()` 冻结全核验栈，易引出毫秒级毛刺 [[10]](https://github.com/dynup/kpatch)；`kGraft` 则走逐进程新旧视图切换 [[11]](https://lwn.net/Articles/596854/)。Linux 4.12 引入混合一致性模型（Hybrid Consistency Model）：初期依赖帧指针与 `objtool` 可靠栈回溯，`ORC` 栈展开器于 4.14 合入并在 4.19 纳入 `HAVE_RELIABLE_STACKTRACE` [[9]](https://docs.kernel.org/livepatch/livepatch.html)：

![livepatch 靠 ftrace 5 B 跳板与逐任务栈检查实现无锁热替换](assets/09-boot-kpatch-kdump/fig-03.svg)

- **阶段 1：注册跳板与标记任务**。`klp_enable_patch()` 改写 `5 B` 跳板，将所有现存线程标为 `KLP_UNPATCHED` 并置位 `TIF_PATCH_PENDING`。跳板按 `current->patch_state` 分流：未切换线程调旧函数，已切换线程调新函数。
- **阶段 2：逐任务静默收敛与阻塞处置**。后台工作队列直接回溯休眠线程内核栈，栈上无待修补旧函数即原地切为 `KLP_PATCHED`；运行中线程则在系统调用/信号返回用户态边界（内核栈已空）自动切换。但若有线程长期睡在 `epoll_wait` 或因坏盘/NFS 断连卡死在不可中断睡眠（D 状态）且睡眠栈压着旧函数帧，`/sys/kernel/livepatch/<patch>/transition` 将长期卡在 `1`（`transition=1`），期间禁止叠加或卸载补丁 [[12]](https://lpc.events/event/16/contributions/1199/)。

Meta 在 LPC 2022 分享中指出，大规模集群中极低概率的过渡卡死（如 `events_unbound` 内核线程在 `btrfs` 回收路径上长期不切换）会随主机数放大为可观失败量 [[12]](https://lpc.events/event/16/contributions/1199/)。按内核 `livepatch` 文档，过渡期内核每 `15 s` 自动发伪信号唤醒可中断阻塞任务。运维侧可在 `transition=1` 超 `60 s`（示意阈值）时扫描 `/proc/[0-9]*/task/[0-9]*/patch_state` 定位值为 `0` 的线程，遇无法唤醒的 D 状态阻塞则向 `enabled` 写 `0` 取消过渡并改排 `kexec` [[9]](https://docs.kernel.org/livepatch/livepatch.html)：

```bash
$ kpatch list
Loaded patch modules:
kpatch_6_6_32_cve_2024_1086 [enabled]

# 排查 transition=1 超过 60 s 时仍未切换（patch_state=0）的阻塞线程与内核调用栈
$ head -n 1 /sys/kernel/livepatch/kpatch_6_6_32_cve_2024_1086/{enabled,transition}
$ grep -l '^0$' /proc/[0-9]*/task/[0-9]*/patch_state | while IFS=/ read -r _ _ pid _ tid _; do
    echo "PID=$pid TID=$tid ($(cat /proc/$pid/comm 2>/dev/null))"; cat /proc/$pid/task/$tid/stack
done
```

### 2.3 热补丁的能力禁区：数据结构语义与内存布局变更

`kpatch-build` 比对编译前后 `.o` ELF 节生成补丁（`kpatch` 仓库自 Linux 6.19 起进入维护与弃用状态，构建能力正由内核树内 `klp-build` 接替）[[10]](https://github.com/dynup/kpatch)，有三类变更触及热补丁能力边界：
1. **内联函数传染**：`inline` 函数无独立 `__fentry__` `5 B` 槽位，修改它必须将所有内联它的外层调用者一并拉入替换集，增大撞栈阻塞概率。
2. **全局或 Slab 结构体布局变更（硬禁区）**：`512 GiB` 内存中已躺着数百万个现存 `struct sock` / `inode` 实例，热补丁无法改写存量对象的字节尺寸与字段偏移。若仅需给存量对象外挂少量扩展标志，须改用内核 Shadow Variables（`klp_shadow_alloc`）以原对象地址为 Key 外挂哈希元数据 [[10]](https://github.com/dynup/kpatch)。
3. **跨全内核锁语义重构或 `__init` / 微码变更**：此类改动必须回归 `kexec` 或物理冷重启。三种路径的工程边界对比如下：

![三种内核修复路径在中断时长与可变更边界上严格互补](assets/09-boot-kpatch-kdump/fig-04.svg)

## 第 3 章 · 内核崩溃现场留存：Oops、Lockup、kdump 转储算术与 pstore

第三方驱动缺陷、极端并发竞态或硬件不可纠正位翻转（见 [SYS-01](./01-cpu-cache-hw.md)）一旦触发 Ring 0 异常，单机重启本身并不可怕，关键在于重启后能否留下一份可定位根因的堆栈与内存转储，避免同一内核缺陷在高峰期重复触发故障。

### 3.1 WARN、Oops、Soft Lockup（20 s）与 Hard Lockup（10 s PMU NMI）

Linux 按抢占与硬件中断存活状态将运行期异常分为五级 [[14]](https://docs.kernel.org/admin-guide/lockup-watchdogs.html) [[15]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)：
1. **`WARN_ON`**：可恢复条件断言告警，打印栈后继续运行；生产严守 `panic_on_warn=0`，防止普通驱动告警误杀整机 [[15]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)。
2. **普通 `Oops`**：进程上下文内核空指针或越界。默认 `panic_on_oops=0` 仅杀死当前违规线程，但死掉的线程若正持有 VFS 或 XFS 全局锁，内核不会替它解锁，几秒内全机关联进程将集体卡死为 D 状态僵尸。生产必须设 `oops=panic`（`kernel.panic_on_oops=1`）当场转储重启 [[15]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)。
3. **Soft Lockup（默认阈值 `20 s`）**：本地中断开启但关闭内核抢占死循环。每核 `stop` 调度类线程负责更新时间戳（Linux 4.19 起由 `stop_one_cpu_nowait` 派发至 `migration/N`，替代早期实时线程 `watchdog/N`），每 `4 s` 触发的硬中断 `hrtimer` 检查发现超 $`2 \times \text{watchdog\_thresh} = 20\text{ s}`$（默认 `watchdog_thresh=10`）未调度即告警，推荐配 `softlockup_panic=1` [[14]](https://docs.kernel.org/admin-guide/lockup-watchdogs.html)。
4. **Hard Lockup（PMU NMI 默认阈值 `10 s`）**：持 `spin_lock_irqsave` 关本地中断死锁时，连 `hrtimer` 时钟中断也被屏蔽，唯有硬件性能计数器周期溢出投递的不可屏蔽中断（PMU NMI）能强行切入。NMI 句柄按 `watchdog_thresh`（默认 `10 s`）周期抽检，发现整周期内该核无 `hrtimer` 心跳即判定硬锁死（随相位差，实际检出耗时约 `6–20 s`），配合 `hardlockup_panic=1` 与 `kernel.panic=10` 触发转储 [[14]](https://docs.kernel.org/admin-guide/lockup-watchdogs.html) [[15]](https://docs.kernel.org/admin-guide/sysctl/kernel.html)。裸金属须确认 BIOS 开启 PMU 且 `kernel.nmi_watchdog=1`。无 `vPMU` 的虚机可在较新内核启用 Buddy 模式由邻核代检，但 Buddy 模式无法检出全核同锁或直接抢占目标核抓栈。

![内核四类异常按抢占与中断存活度决定能否靠软件自愈](assets/09-boot-kpatch-kdump/fig-05.svg)

### 3.2 kexec + kdump 预留内存机制与 crashkernel 容量核算

指望页表或块队列已受损的生产内核自己写盘极易二次死锁或写坏业务数据。`kdump` 依托 `kexec -p` 预装独立的捕获内核（Capture Kernel） [[7]](https://docs.kernel.org/admin-guide/kdump/kdump.html)。生产内核启动时按 `crashkernel=512M` 由 `memblock` 划出连续 `512 MiB` 物理内存禁区（见 `/proc/iomem` `Crash kernel`）并装填精简内核与 `initramfs-kdump.img`。`panic()` 触发时经 NMI 冻结他核保存寄存器，不经固件直接带 `nr_cpus=1` 与 `reset_devices` 跳入捕获内核，将冰封的 `512 GiB` 生产内存映射为只读 ELF 视图 `/proc/vmcore`。

为何 `512 GiB` 多外设服务器沿用老旧 `crashkernel=160M` 必现二次 OOM？ 捕获内核自身与 `rootfs` 占 `95–130 MiB`；枚举多颗 PCIe Root Complex、`mlx5_core` 高速网卡与 `8–12` 块 NVMe 队列占 `80–140 MiB`；`makedumpfile` 位图与 `zstd` 缓冲占 `40–70 MiB`，合计达 `215–340 MiB`。`160 MiB` 会在挂载转储盘前触发捕获内核自身 OOM Panic。生产 `128–512 GiB` 节点须配 `crashkernel=512M`（`>=1 TiB` 配 `768M–1024M`），并在 `KDUMP_COMMANDLINE_APPEND` 加 `module_blacklist=nvidia,mlx5_ib,kvm` 剔除无关大驱动。

### 3.3 makedumpfile -d 31 过滤算术与 crash 离线解剖实战

若按 `-d 0` 全量裸拷 `512.0 GiB`（`549.76 GB`）内存，即便企业级 NVMe 跑出 `1.6 GB/s` 顺序写也需 `343.6 s`，既拖慢 RTO、易被外部 `60 s` 硬件看门狗中途断电中断，又撑爆 `/var` 分区并泄露用户隐私页。`makedumpfile` 解析 `mem_map` 页标志，通过位掩码 `-d 31` 精准剥离五类无关页（`1` 全零页 + `2` 非私有缓存 + `4` 私有缓存 + `8` 用户进程数据页 + `16` 伙伴空闲页 = `31`）[[16]](https://github.com/makedumpfile/makedumpfile)。在满载 `512.0 GiB` 宿主机上的压缩算术如下：
- **`-d 0`（全量物理页）**：`512.0 GiB`，写盘需 `343.6 s`，远超快速落盘红线 `20.0 GiB`；
- **`-d 17`（去零页与空闲页）**：剔除 `64.0 GiB` 后剩 `448.0 GiB`；
- **`-d 23`（再去全部 Page Cache）**：剔除 `224.0 GiB` 缓存后剩 `224.0 GiB`；
- **`-d 31`（再去 `208.0 GiB` 用户态页并加 `zstd` 压缩）**：仅剩 `16.0 GiB` 纯内核态页（Slab、页表、内核栈），经 `makedumpfile -z -d 31` 约 `2.5x` 压缩后仅 `6.4 GiB`（缩小 `80x`），按 `1.6 GB/s` 仅需 `4.3 s` 落盘。

![makedumpfile -d 31 剔除缓存与用户页，把 512 GiB 转储压至 6.4 GiB](assets/09-boot-kpatch-kdump/fig-06.svg)

将落盘的 `vmcore` 拉回分析机，配齐对应版本的 `kernel-debuginfo` 符号文件 `vmlinux`，用 `crash` 三条命令即可定位代码行 [[17]](https://crash-utility.github.io/crash/)：

```bash
$ crash /usr/lib/debug/lib/modules/6.6.32-prod.x86_64/vmlinux vmcore
      MEMORY: 512 GB
       PANIC: "BUG: kernel NULL pointer dereference, address: 0000000000000028"
     COMMAND: "kworker/u256:4"

# bt 定位异常 RIP 与空指针寄存器（RAX=0 叠偏移 0x28），dis -l 反查 C 源码精确行号
crash> bt
 #4 [ffffc9000c48fd58] page_fault_oops at ffffffff810923b0
 #5 [ffffc9000c48fdd0] asm_exc_page_fault at ffffffff81e00b82
    [exception RIP: buggy_drv_flush_req+104]
    RIP: ffffffffc0942188  RAX: 0000000000000000  CR2: 0000000000000028
crash> dis -l buggy_drv_flush_req+104
/usr/src/debug/buggy-drv-1.4/io_queue.c: 219
0xffffffffc0942188 <buggy_drv_flush_req+104>: mov    0x28(%rax),%rdx
crash> kmem -i | head -n 4
```

### 3.4 无盘与根盘损毁兜底：efi-pstore、ramoops 与 netconsole

面对无本地盘 GPU 刀片或根盘 NVMe 控制器自身挂死无法挂载 `/var/crash` 的盲区，需配齐三道轻量崩溃日志通道：
1. **`efi-pstore`**：`panic()` 时将压缩后的 `dmesg` 尾栈写入主板 SPI Flash 的 UEFI NVRAM，重启后在 `/sys/fs/pstore/` 读取（不同内核版本前缀为 `dmesg-efi-*` 或 `dmesg-efi_pstore-*`）。务必启用 `systemd-pstore.service` 自动归档并清空 `/sys/fs/pstore/`，否则 `64–256 KiB` NVRAM 被塞满后会导致 `efibootmgr` 写启动项失败。
2. **`ramoops`**：利用热复位不断电 DRAM 自刷新特性，通过 `ramoops.mem_address` 预留 `2 MiB` 物理高地址并配 Reed-Solomon 纠错，微秒级刷入 Panic 栈与 `ftrace` 轨迹 [[18]](https://docs.kernel.org/admin-guide/ramoops.html)。
3. **`netconsole`**：利用内核 `netpoll` 在关中断崩溃态直接轮询网卡发送环，将 `printk` 封装为裸 UDP 报文实时打往远端日志机 [[19]](https://docs.kernel.org/networking/netconsole.html)。

## 第 4 章 · 死机自愈最后防线：从 systemd 喂狗到主板 BMC 硬件复位

`livepatch` 与 `kdump` 生效的前提是 CPU 仍能响应外部中断或 NMI 并跑完数秒捕获代码。而在裸金属与异构 GPU 集群中，极端内存枯竭或总线锁死会让服务器陷入电源常亮、风扇狂转但内部完全无响应的假死态。

### 4.1 为什么软件探针在整机锁死时全部失灵？

节点内的监控 Agent、`kubelet` 探针或 Cron 自愈脚本在三类全局锁死面前命中率恒为零：
1. **全局直接内存回收（Direct Reclaim）活锁**：当物理内存被不可回收 Slab 泄漏或锁页内存耗尽且未触发 OOM Killer 时，`sshd`、`kubelet` 与 `systemd` 一旦产生缺页或申请套接字缓冲，便悉数卡进 `try_to_free_pages()` 同步扫描。此时网卡仍能回 `ICMP Echo`（能 Ping 通），但 `sshd` 无法派生子进程，一切带内远程指令均无响应。
2. **PCIe 总线锁死（Completion Timeout）与全核关中断死锁**：劣化 GPU 或 RAID 卡链路挂死且未启用 PCIe DPC 隔离时，CPU 的 MMIO 读指令长期卡在总线上，或全核死在关中断自旋锁且存储控制器失联。此时即便 PMU NMI 拉起 `panic()`，捕获内核也会在枚举故障总线时二次挂死。
3. **控制面驱逐的「脑裂」难题**：Kubernetes 控制面在 `40 s` 收不到心跳后虽能标 `NotReady` 并执行 `Cordon` 摘流，但对挂载独占块盘（`ReadWriteOnce`）的有状态副本，若无法确认旧宿主机已完成物理断电复位（Power Fencing），就不能在健康节点拉起新主，以防假死旧机恢复刷脏页引发双主写坏存储。

### 4.2 四层递进看门狗机制：/dev/watchdog、iTCO_wdt 与 BMC 硬复位

将极端死机的 RTO 收敛至确定性的 `60 s` 级，须在控制面、`PID 1`、内核中断与主板芯片间建立超时逐级递增的四层看门狗体系 [[8]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html) [[20]](https://docs.kernel.org/watchdog/watchdog-api.html) [[21]](https://0pointer.de/blog/projects/watchdog.html)：

![四层递进看门狗保证内核全死时仍能在 60 s 内硬复位自愈](assets/09-boot-kpatch-kdump/fig-07.svg)

1. **硬件底层：芯片组 `iTCO_wdt` 与 BMC 独立定时器（`60 s` 硬复位）**。保底看门狗必须运行在独立晶振电路上，即主板 PCH 内置定时器（Intel `iTCO_wdt` / AMD `sp5100_tco`）或经 KCS/BT 通信的 IPMI `2.0` BMC 看门狗（`ipmi_watchdog`）[[8]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html) [[20]](https://docs.kernel.org/watchdog/watchdog-api.html)。一旦 `/dev/watchdog` 打开后在 `60 s` 上限内未收到清零脉冲，硬件直接拉低主板 `RESET#` 引脚执行硬复位，并在 BMC SEL 写入 `Watchdog 2 - Hard Reset` 审计事件。
2. **用户态桥接层：`PID 1` `systemd` 原生喂狗（`RuntimeWatchdogSec=30s`）** [[21]](https://0pointer.de/blog/projects/watchdog.html)。在 `/etc/systemd/system.conf` 配置 `RuntimeWatchdogSec=30s` 与 `RebootWatchdogSec=2min`，`systemd` 直接将 `/dev/watchdog0`（如芯片组 `iTCO_wdt`）的硬件复位超时设为 `30 s`，并每隔半程（每 `15 s`）发送 `WDIOC_KEEPALIVE` 心跳。单次成功喂狗同时证明用户态 `PID 1` 未饿死、VFS 系统调用畅通且芯片组寄存器可达。
3. **多级超时单调递增原则（严防误杀正在写盘的 `kdump`）**：

$$T_{\text{HardLockup}}\;(10\text{ s}) \;<\; T_{\text{SoftLockup}}\;(20\text{ s}) \;<\; T_{\text{iTCO/systemd-wdt}}\;(30\text{ s}) \;<\; T_{\text{BMC-HardReset}}\;(60\text{ s})$$

需注意 `RuntimeWatchdogSec=30s` 设定的就是 `/dev/watchdog0`（`iTCO_wdt`）自身的硬件复位上限：若生产内核在 `panic()` 后切入捕获内核且未在捕获内核接管喂狗，`iTCO_wdt` 最多在距上次喂狗 `30 s`（余量 `15–30 s`）即先于 `60 s` 的 BMC 触发芯片组硬复位。倘若硬件复位被激进设为 `15 s`，捕获内核刚初始化完 NVMe、正准备花 `4.3 s` 刷写 `6.4 GiB` `vmcore` 时就会被提前断电中断。因此 `RuntimeWatchdogSec=` 须留足捕获内核启动与落盘余量（需更长 `kdump` 窗口时同步拉宽至 `60 s`），而独立供电的 BMC `60 s` 定时器则在芯片组看门狗异常时充当第二道硬复位保障。同时控制面在 `40 s` 摘流前须配置并发不可用比例熔断（如 `>5%` 停止自动驱逐），防止交换机闪断演变为全集群重启风暴。

```bash
# 核验 /dev/watchdog0 绑定真实硬件芯片（iTCO_wdt/IPMI 而非 softdog）及 BMC 60.0 s 倒计时状态
$ wdctl /dev/watchdog0
Device:        /dev/watchdog0
Identity:      iTCO_wdt [version 0]
Timeout:        30 seconds
Timeleft:       24 seconds

$ ipmitool mc watchdog get
Watchdog Timer Use:     SMS/OS (0x44)
Watchdog Timer Is:      Started/Running
Watchdog Timer Actions: Hard Reset (0x01)
Initial Countdown:      60.0 sec
Present Countdown:      51.4 sec
```

## 第 5 章 · 系统级故障复盘

以下复盘三起系统级故障，还原启动链路、转储预留与挂载依赖失守时的底层因果链。

### 5.1 【公开事故】2024 年 7 月 CrowdStrike Falcon 291 号通道文件致约 850 万台 Windows 设备崩溃

事件与根因：`2024-07-19` `04:09 UTC`（时间与文件名 `C-00000291-*.sys` 见 CrowdStrike 初步事故报告与技术通报），CrowdStrike 向在线 Windows 主机推送 `291` 号通道文件更新，由常驻 `Ring 0` 的传感器驱动（`csagent.sys`）解析 [[22]](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)。据官方外部技术根因报告，命名管道 IPC 模板定义声明了 `21` 个输入参数字段，而传感器调用内容解释器时仅传入 `20` 个输入值。此前测试与早期实例在第 `21` 字段使用通配匹配掩盖了缺陷；`2024-07-19` 下发的 `291` 号文件新实例首次在第 `21` 字段引入非通配匹配条件，迫使解释器越界读取无效指针并触发 `0x50`（`PAGE_FAULT_IN_NONPAGED_AREA`）系统崩溃 [[22]](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)。微软后续估算受影响 Windows 设备约 `850` 万台（不足全部 Windows 设备的 `1%`）。

![CrowdStrike 291 号配置越界致约 850 万台 Windows 设备崩溃](assets/09-boot-kpatch-kdump/fig-08.svg)

启动链教训：尽管 CrowdStrike 初步事故报告披露其在 `05:27 UTC`（`78 min` 后）撤回了问题内容更新，但已拉取坏配置的受影响主机重启时仍会反复崩溃。按官方根因报告说明，传感器内核驱动在系统启动早期、用户态进程拉起之前即加载运行 [[22]](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)，坏配置落盘后难以仅靠在线通道即时自愈，部分受影响终端须借助离线或人工恢复手段清除坏文件。映射到 Linux 平台须落实三条措施：（1）安全与观测探针优先采用经 BPF Verifier 静态证明无越界读的 `eBPF` 替代 `.ko` 模块（见 [SYS-05](./05-syscall-lock-ebpf.md)）；（2）被 `Ring 0` 解析的动态规则严格执行分层灰度金丝雀；（3）启用 `systemd-boot` 自动启动评估与启动计数回退（带 `+3` / `+3-0` 后缀的引导项未达 `boot-complete.target` 满 `3` 次即切回上一版完好镜像）。

### 5.2 【公开事故】`2023-03-08` Datadog 多区域跨云中断：自动安全更新重启 `systemd-networkd` 清空路由表

现象与时间线：`2023` 年 `3` 月 `8` 日 `06:03 UTC` 起，Datadog 横跨多云厂商的 `US1`、`EU1`、`US3`、`US4` 与 `US5` 区域全服务发生大规模失联与中断，监控告警停摆、浏览器与 API 均不可访问；当日 `09:13 UTC` 现初步恢复迹象，`16:44 UTC` 首个核心服务恢复，直至 `3` 月 `9` 日 `08:58 UTC` 全区域全服务才宣告恢复（历史数据回填完成于 `3` 月 `10` 日 `06:25 UTC`）[[23]](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)。

根因与系统韧性教训：事故源于三项隐蔽变更在运行期耦合 [[24]](https://www.datadoghq.com/blog/engineering/2023-03-08-deep-dive-into-platform-level-impact/)。第一，`systemd` 自 `v248` 起变更了 `systemd-networkd` 启动行为——启动时会清空所有不归自身管理的「外部」IP 策略路由规则（`v249` 新增了 `ManageForeignRoutingPolicyRules` 退出开关但默认仍管理）。第二，Datadog 当时超过 `90%` 的生产节点已从 Ubuntu `20.04`（`systemd v245`）升至 Ubuntu `22.04`（`systemd v249`）；此前仅新机首次拉起时运行过 `systemd-networkd`，而当时 CNI 尚未写入容器路由，隐患一直潜伏。第三，`3` 月 `7` 日 Ubuntu 仓库发布了 `systemd` 安全补丁 `249.11-0ubuntu3.7`，而各云节点沿用了默认开启的 `unattended-upgrades`（`apt-daily-upgrade.timer` 每日 `06:00 UTC` + `0–60 min` 随机延迟），导致多云多区域节点在同小时内同步升级并重启 `systemd-networkd`，瞬间清空 Cilium 写入的路由规则。教训：节点级基础设施组件严禁依赖未受分批灰度编排的 `unattended-upgrades` 在线原地热更新，应统一走「不可变镜像构建 → 实验/灰度区烘焙 → 跨区域滚动替换节点」的发布闸门。

### 5.3 【示意】批量换盘遗留 fstab 僵尸 UUID 致百台宿主机滚动升核坠入救援失联

现象与带外抢修：某集群对 `120` 台宿主机滚动升核重启，`15 min` 后有 `38` 台半年前做过临时缓存盘缩容的机器陷入 Ping 与 SSH 双断。值班 SRE 未盲敲硬复位，而是通过 IPMI SOL 串口读取屏幕最后 `50` 行日志 [[8]](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html)：

```bash
$ ipmitool -I lanplus -H 10.240.12.88 -U admin -f /etc/ipmi.pass sol activate
[ TIME ] Timed out waiting for device /dev/disk/by-uuid/8f4c2a19-33b0-4c9d-9e12-71a09b441021.
[DEPEND] Dependency failed for /mnt/scratch_nvme1.
[DEPEND] Dependency failed for Local File Systems.
Give root password for maintenance (or press Control-D to continue):
```

半年前拔除 `dev-nvme1n1.device` 时剧本漏删了 `/etc/fstab` 中无 `nofail` 的旧 UUID 行，本次重启第 `4 s` 起阻塞 `90 s`（至第 `94 s`）把机器全部打入无网络的 `emergency.target` [[6]](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)。经 SOL 批量清理僵尸行、补齐 `nofail` 并执行 `systemctl daemon-reload && systemctl default`，`38` 台节点 `10 s` 内恢复就绪。线上遭遇 Ping/SSH 双断时统一按以下三步决策树分流：

![节点 Ping 与 SSH 双断时靠带外串口三步分流根因](assets/09-boot-kpatch-kdump/fig-09.svg)

## 第 6 章 · Runbook：节点启动卡死、内核热补丁与 Crash 转储验收清单

新机入网验收、高危 CVE 止血及节点失联抢修统一核对以下 12 项量化清单：

- [ ] **1. 非根数据盘 `nofail` 与 `fstab` 静态门禁**：执行 `awk '$1 !~ /^#/ && $2 !~ /^(\/|\/boot.*|swap)$/ && $4 !~ /nofail/ {print $0}' /etc/fstab` 与 `findmnt --verify`。阈值：缺失 `nofail` 的非根行数为 `0` 且退出码为 `0`。动作：为所有非根盘补齐 `nofail` 并跑 `systemctl daemon-reload`，杜绝坏盘阻塞 `90 s` 跌入 `emergency.target`。
- [ ] **2. 启动关键路径耗时治理**：执行 `systemd-analyze time` 与 `systemd-analyze critical-chain multi-user.target`。阈值：`kernel + initrd + userspace < 25 s`，单服务阻塞 `network-online.target <= 10 s`。动作：用 `systemd-analyze blame` 排查慢单元，裁剪无用网口的 `wait-online` 等待。
- [ ] **3. UEFI Secure Boot 与 TPM 2.0 `PCR 0–11` 核验**：执行 `mokutil --sb-state` 与 `tpm2_pcrread sha256:0,7,11`。阈值：输出 `SecureBoot enabled` 且 PCR 摘要正常非零。动作：启用 LUKS 封存密钥的节点升核或换 UKI 前先用 `systemd-measure` 更新签名策略，防 `PCR 7` / `PCR 11` 变更锁盘。
- [ ] **4. 带外串口（IPMI SOL）连通性验收**：核查 `/proc/cmdline` 含 `console=ttyS0,115200n8` 并实测 `ipmitool -I lanplus ... sol activate`。阈值：`< 3 s` 内回显控制台提示符。动作：统一开启 BIOS Serial Redirection；节点失联先读最后 `50` 行串口输出再决定是否复位。
- [ ] **5. `kexec` 秒级热切换预检**：常规升核窗口先跑 `kexec -s -l /boot/vmlinuz-<ver> --initrd=/boot/initramfs-<ver>.img --reuse-cmdline`；启用 Secure Boot 时须加 `-s` 或 `-a` 走 `kexec_file_load(2)`。阈值：返回码 `0`，`systemctl kexec` 切核中断约 `10 s`（`< 25 s`）。动作：新外设机型压测跑通 `20` 轮 `kexec` 无 DMA 页错误再全网启用，固件/微码更新仍走冷重启。
- [ ] **6. `livepatch` / `kpatch` 收敛监控**：补丁加载后查 `kpatch list` 与 `/sys/kernel/livepatch/*/transition`。阈值：`enabled=1` 且 `transition` 在 `< 60 s` 内从 `1` 归 `0`。动作：若 `transition=1` 超 `60 s`，扫 `/proc/[0-9]*/task/[0-9]*/patch_state` 查阻塞栈；遇无法唤醒的 D 状态僵尸立即写 `enabled=0` 回滚并改排 `kexec`。
- [ ] **7. `crashkernel` 预留容量与 `kdump` 存活验收**：执行 `kdumpctl status` 与 `grep "Crash kernel" /proc/iomem`。阈值：服务 `operational`，`128–512 GiB` 节点预留 `>= 512 MiB`（`crashkernel=512M`），`>= 1 TiB` 节点 `>= 768 MiB`。动作：淘汰 `160M` 旧模板，并在 `KDUMP_COMMANDLINE_APPEND` 屏蔽 `nvidia,mlx5_ib,kvm` 防捕获内核二次 OOM。
- [ ] **8. `makedumpfile -z -d 31` 与 `/var/crash` 磁盘水位**：核查 `/etc/kdump.conf` 的 `core_collector` 与 `df -BG /var/crash`。阈值：启用 `makedumpfile -z -d 31`，目标分区可用空间 `>= 20.0 GiB`（够存 `2–3` 份 `6.4 GiB` `vmcore`）。动作：严禁 `-d 0` 全量裸拷（防 `343.6 s` 慢写与隐私泄露），上传归档后自动清理本地旧转储。
- [ ] **9. 内核异常与死锁 `sysctl` 五项基线对齐**：执行 `sysctl kernel.panic_on_oops kernel.panic_on_warn kernel.softlockup_panic kernel.hardlockup_panic kernel.panic`。阈值：锁定 `panic_on_oops=1`（`oops=panic`）、`panic_on_warn=0`、`softlockup_panic=1`（`20 s`）、`hardlockup_panic=1`（`10 s`）、`kernel.panic=10`。动作：修正偏离项并写入 `/etc/sysctl.d/99-resilience.conf`。
- [ ] **10. PMU 硬件不可屏蔽中断（`nmi_watchdog`）校验**：执行 `sysctl kernel.nmi_watchdog` 与 `grep NMI /proc/interrupts`。阈值：裸金属 `nmi_watchdog=1` 且压测时 `NMI/PMI` 计数递增。动作：若报 `Perf event create on CPU 0 failed`，进 BIOS 打开处理器 PMU 计数支持。
- [ ] **11. `systemd` 喂狗与主板 `iTCO` / BMC 看门狗阶梯对齐**：执行 `wdctl /dev/watchdog0` 与 `ipmitool mc watchdog get`。阈值：`RuntimeWatchdogSec=30s`（每 `15 s` 喂 `/dev/watchdog0`，`iTCO_wdt` 硬件超时 `30 s`；需更长 `kdump` 窗口则调至 `60 s`）、`RebootWatchdogSec=2min`，独立 BMC 看门狗设为 `60 s`（大于 `10 s` NMI + `4.3 s` 落盘），禁跑纯软件 `softdog`。动作：调宽短于 `30 s` 的硬件复位阈值，防止 BMC 中断正在落盘的 `vmcore`。
- [ ] **12. `pstore` 归档清理与人工 NMI 抓栈 SOP**：执行 `systemctl is-enabled systemd-pstore.service` 并查 `/sys/fs/pstore/`。阈值：服务启用且运行期 `/sys/fs/pstore/` 为空以保护 NVRAM。动作：开启 `kernel.unknown_nmi_panic=1`；遇全核关中断死寂无输出时，远程发 `ipmitool ... chassis power diag` 注入硬件 NMI 强行打入 `kdump` 抓全核栈。

## 延伸阅读

- [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](./01-cpu-cache-hw.md)：衔接不可纠正 ECC 错误触发 `#MC` 异常直连内核 `panic` 与硬件隔离机理。
- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：剖析阻塞 `livepatch` `transition=1` 的不可中断睡眠（D 状态）成因。
- [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：对照块层复位、`xfs_repair` 恢复与 `makedumpfile` 顺序写吞吐边界。
- [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：详解 `ftrace` 探针机制、RCU 保护及替代高危 `.ko` 驱动的 `eBPF` 验证器。
- [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：核查 `kexec` 与 `kdump` `reset_devices` 期间 PCIe 与 IOMMU 在途 DMA 清理。
- [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：从宿主机全局 `PID 1` `systemd` 延伸至容器内 `PID 1` 信号与僵尸收割。
- [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：扩展至 GPU 节点 `Xid 79` 掉卡锁死 PCIe 总线时的带外冷复位流水线。
- [SYS-21｜索引｜系统排障 Runbook 总表与系统级故障案例库](./21-system-runbook-index.md)：汇总全书排障决策树与系统级故障案例索引。

## 参考文献

[1] Unified Extensible Firmware Interface (UEFI) Forum. UEFI Specification Version 2.10 (UEFI Forum, 2022) [https://uefi.org/specifications](https://uefi.org/specifications)

[2] Trusted Computing Group (TCG). TCG PC Client Platform Firmware Profile Specification Family "2.0" Level 00 Version 1.06 (TCG, 2023) [https://trustedcomputinggroup.org/resource/pc-client-specific-platform-firmware-profile-specification/](https://trustedcomputinggroup.org/resource/pc-client-specific-platform-firmware-profile-specification/)

[3] UAPI Group. UAPI.5 Unified Kernel Images (UAPI Group Specifications) [https://uapi-group.org/specifications/specs/unified_kernel_image/](https://uapi-group.org/specifications/specs/unified_kernel_image/)

[4] Linux Kernel Organization. Ramfs, Rootfs and Initramfs Documentation (2024) [https://docs.kernel.org/filesystems/ramfs-rootfs-initramfs.html](https://docs.kernel.org/filesystems/ramfs-rootfs-initramfs.html)

[5] Lennart Poettering. Rethinking PID 1 (0pointer.de, April 30, 2010) [https://0pointer.de/blog/projects/systemd.html](https://0pointer.de/blog/projects/systemd.html)

[6] freedesktop.org. systemd.mount(5) — Mount unit configuration [https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html](https://www.freedesktop.org/software/systemd/man/latest/systemd.mount.html)

[7] Linux Kernel Organization. Documentation for Kdump - The kexec-based Crash Dumping Solution (Linux Kernel Administration Guide) [https://docs.kernel.org/admin-guide/kdump/kdump.html](https://docs.kernel.org/admin-guide/kdump/kdump.html)

[8] Intel, HP, NEC & Dell. Intelligent Platform Management Interface (IPMI) Specification Second Generation v2.0 rev 1.1 (2015) [https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html](https://www.intel.com/content/www/us/en/products/docs/servers/ipmi/ipmi-second-gen-interface-spec-v2-rev1-1.html)

[9] Linux Kernel Organization. Livepatch (Linux Kernel Documentation) [https://docs.kernel.org/livepatch/livepatch.html](https://docs.kernel.org/livepatch/livepatch.html)

[10] Josh Poimboeuf, Seth Jennings et al. kpatch: Dynamic Kernel Patching Architecture & Patch Author Guide (Red Hat / GitHub, 2024) [https://github.com/dynup/kpatch](https://github.com/dynup/kpatch)

[11] Jonathan Corbet. The initial kGraft submission (LWN.net, 2014) [https://lwn.net/Articles/596854/](https://lwn.net/Articles/596854/)

[12] Song Liu, Rik van Riel & David Vernet. Kernel Live Patching at Scale (Linux Plumbers Conference, 2022) [https://lpc.events/event/16/contributions/1199/](https://lpc.events/event/16/contributions/1199/)

[13] Steven Rostedt. ftrace - Function Tracer (Linux Kernel Documentation, 2024) [https://docs.kernel.org/trace/ftrace.html](https://docs.kernel.org/trace/ftrace.html)

[14] Linux Kernel Organization. Softlockup detector and hardlockup detector (nmi_watchdog) Documentation (2024) [https://docs.kernel.org/admin-guide/lockup-watchdogs.html](https://docs.kernel.org/admin-guide/lockup-watchdogs.html)

[15] Linux Kernel Organization. Documentation for /proc/sys/kernel/ (panic, panic_on_oops, panic_on_warn, sysrq) (2024) [https://docs.kernel.org/admin-guide/sysctl/kernel.html](https://docs.kernel.org/admin-guide/sysctl/kernel.html)

[16] Ken'ichi Ohmichi & Kazuhito Hagio. makedumpfile: Make a small dumpfile of kdump by excluding unnecessary pages (GitHub, 2024) [https://github.com/makedumpfile/makedumpfile](https://github.com/makedumpfile/makedumpfile)

[17] Dave Anderson & Kazuhito Hagio. crash utility documentation [https://crash-utility.github.io/crash/](https://crash-utility.github.io/crash/)

[18] Linux Kernel Organization. Ramoops oops/panic logger (Linux Kernel Documentation) [https://docs.kernel.org/admin-guide/ramoops.html](https://docs.kernel.org/admin-guide/ramoops.html)

[19] Linux Kernel Organization. Netconsole — Network Console Logging over UDP Polling Documentation (2024) [https://docs.kernel.org/networking/netconsole.html](https://docs.kernel.org/networking/netconsole.html)

[20] Linux Kernel Organization. The Linux Watchdog driver API & Hardware Watchdog Timer Guide (2024) [https://docs.kernel.org/watchdog/watchdog-api.html](https://docs.kernel.org/watchdog/watchdog-api.html)

[21] Lennart Poettering. Watchdogs — systemd for Administrators, Part XV (0pointer.de, 2012) [https://0pointer.de/blog/projects/watchdog.html](https://0pointer.de/blog/projects/watchdog.html)

[22] CrowdStrike Inc. External Technical Root Cause Analysis — Channel File 291 Incident (CrowdStrike Blog, August 6, 2024) [https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf](https://www.crowdstrike.com/wp-content/uploads/2024/08/Channel-File-291-Incident-Root-Cause-Analysis-08.06.2024.pdf)

[23] Datadog. 2023-03-08 multiregion infrastructure connectivity issue (Datadog Blog, March 2023) [https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)

[24] Datadog Engineering. 2023-03-08 incident: A deep dive into the platform-level impact (Datadog Blog, May 2023) [https://www.datadoghq.com/blog/engineering/2023-03-08-deep-dive-into-platform-level-impact/](https://www.datadoghq.com/blog/engineering/2023-03-08-deep-dive-into-platform-level-impact/)

---

上一篇：[SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md) · [目录](./README.md) · 下一篇：[SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)
