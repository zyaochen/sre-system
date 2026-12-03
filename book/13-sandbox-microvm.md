# SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机

> **一句话**：Namespace 与 cgroups 仅裁剪视图与配额，所有 `runc` 容器仍直通宿主机内核的 `454` 个系统调用与共享页缓存——这解释了为何剥离 `41` 项 Capabilities 且设只读根的非特权容器仍会被 Dirty Pipe（`CVE-2022-0847`）覆写宿主镜像、为何旧节点 `seccomp` 错返 `EPERM` 会令升级 `glibc 2.34+` 的服务崩溃、为何 gVisor 将空调用压至 `350 ns` 却在 `50,000` 次冷文件打开上慢 `14` 倍，以及为何多租户 Serverless 与 AI Agent 沙箱最终收敛至 `< 5 MiB` 底噪、`8 ms` 快照唤醒的 Firecracker 微虚机与开启 `virtio-fs` DAX 的 Kata Containers。
>
> 🎯 **这篇文档解决什么问题**：前序三篇（`SYS-10`～`SYS-12`）拆解了标准 OCI 容器的名字空间、cgroups v2 与 OverlayFS 链路。内部可信服务共享内核可换取启动速度与页缓存复用；一旦承载多租户插件、Serverless 函数或 AI Coding Agent 实时生成的任意代码，共享 Ring 0 内核就成为单点逃逸隐患。本篇沿「共享内核加固 → 用户态内核拦截 → 极简硬件微虚机 → 机密容器」四层防线，量化钩子损耗、调用转译边界、快照页共享与双份页缓存陷阱。
>
> 使用方式：第 1 章剖析 Capabilities、`seccomp-bpf`、Landlock 与 eBPF LSM；第 2 章拆解 gVisor（`runsc`）的 Sentry/Gofer 架构、`Systrap` 补丁与 I/O 边界；第 3 章深入 Firecracker `125 ms` 冷启动、`8 ms` 快照克隆及 Kata `3.x` 的 `virtio-fs` DAX；第 4 章给出 `1,000` 沙箱容量复算、`RuntimeClass` 矩阵与 GPU 机密容器；第 5 章复盘三起公开故障。线上加固与排障可直跳第 6 章执行 12 项 Runbook。公开数据核对于 2026 年 12 月。

## 导读 · 先给结论

- **共享内核逃逸集中在边缘系统调用，首道防线须同时收紧 `41` 项 Capabilities 与 `seccomp-bpf` 白名单**。Linux `6.6`（`x86_64`）暴露 `454` 个系统调用，仅 `io_uring` 便曾占 Google kCTF 内核漏洞提交的 `60%` [[4]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)。生产容器须剥离全部高危能力（严禁 `--privileged` 或放行超 `25%` 特权检查点的 `CAP_SYS_ADMIN`）[[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)，开启默认封禁 `44+` 个高危调用的 `RuntimeDefault` `seccomp-bpf`（BPF JIT 下单次过滤约 `50 ns`）[[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html) [[3]](https://docs.docker.com/engine/security/seccomp/)，并叠加 Linux `5.13+` Landlock 或 Tetragon eBPF LSM 弥补指针解引用盲区 [[6]](https://docs.kernel.org/userspace-api/landlock.html) [[8]](https://tetragon.io/docs/concepts/enforcement/)。
- **gVisor（`runsc`）以 Go 用户态内核 Sentry 切掉宿主攻击面，`Systrap` 免除了嵌套虚拟化，但冷小文件打开仍是性能边界**。Sentry 在用户态实现 `270+` 个系统调用与 Netstack 协议栈，自身仅放行约 `68` 个宿主调用且禁调 `openat` [[9]](https://gvisor.dev/docs/architecture_guide/architecture/)。`Systrap` 用 `5 B` `jmp` 原地替换 `2 B` `syscall` 指令，将 `getpid()` 从 `ptrace` 的 `12,000 ns`（`12 us`）压至 `350–600 ns`（最低约 `350 ns`）[[10]](https://www.usenix.org/conference/hotcloud19/presentation/young) [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)；但 `50,000` 次（`5 万`次）冷文件打开经 `LISAFS` 跨进程调 Gofer 单次耗 `35 μs`（`35 us`），总耗时 `1,750 ms`，较原生 `125 ms` 慢 `14` 倍 [[11]](https://gvisor.dev/blog/2022/05/16/lisafs/)。
- **Firecracker 凭极简 `4` 设备与按需快照克隆，将硬件虚机压进 `< 5 MiB` 底噪与 `8 ms` 唤醒**。Rust 编写的 Firecracker 砍掉 BIOS 与 PCI 枚举，单实例 VMM 底噪 `< 5 MiB`，冷启动 `125 ms`（`12 ms` VMM + `113 ms` 内核引导）[[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)。AI Coding Agent 沙箱（如 E2B）结合预热快照 `mmap(MAP_PRIVATE)` 写时复制，实现 `8 ms` 唤醒、`7 ms` 重播熵与网络、`15 ms` 内端到端就绪 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md) [[15]](https://github.com/e2b-dev/E2B)，`1,000` 个并发沙箱仅占 `128.98 GiB` 内存，逼平 `runc` 的 `128.97 GiB`。
- **Kata Containers `3.x` 兼容多容器 Pod 与 GPU 直通，但漏开 `virtio-fs` DAX 或漏配 `PodOverhead` 会触发外层 OOM**。漏开 DAX（`2 MiB` 切片直映宿主页缓存）会使客户机文件缓存退化为宿主不可回收匿名页，令 `820 MiB` 文件占用翻倍 [[16]](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md) [[17]](https://virtio-fs.gitlab.io/)；未配 `PodOverhead`（典型 `256 MiB`）则会让父级 cgroup 提前强杀 VMM [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)。
- **集群应借 `RuntimeClass` 分级混跑，敏感多租户 GPU 负载需演进至 TDX + H100 CC 机密容器**。可信服务跑 `runc`，无 `/dev/kvm` 云主机跑 `gVisor`，瞬时代码沙箱跑 Firecracker 快照，多租户 GPU 推理/微调采用 `Kata 3.x + VFIO` 叠加 Intel TDX / AMD SEV-SNP 与 NVIDIA H100 CC 全链路加密 [[20]](https://confidentialcontainers.org/docs/overview/) [[21]](https://www.nvidia.com/en-us/data-center/solutions/confidential-computing/)。

围绕四个核心维度：**隔离与护栏**贯穿四层沙箱与硬件 TEE 边界；**执行与调度**量化 BPF JIT、`Systrap` 跳板与 `VM-Exit` 时延；**地址与容量**复算 VMM 底噪、快照 CoW 共享、`virtio-fs` DAX 与 `PodOverhead`；**持久化与吞吐**拆解 Gofer `LISAFS` 代理与 GPU 机密计算弹跳缓冲区损耗。EPT 与 VFIO 底层机制见 `SYS-07`、`SYS-08`。

![容器直通宿主 454 个系统调用，四层沙箱逐级收敛内核攻击面](assets/13-sandbox-microvm/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与关键组件 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 共享内核四重加固 | 如何以 `< 1%` 损耗封堵九成提权漏洞且不误伤业务？ | `41` 项 Capabilities、`seccomp-bpf`、Landlock、eBPF LSM | `capsh --print`、`grep Seccomp /proc/pid/status` |
| 第 2 章 · gVisor 用户态内核 | 无嵌套虚拟化的云主机如何隔离负载？为何编译慢？ | Sentry、Netstack、Gofer `LISAFS`、`Systrap` `5 B` 补丁 | `runsc --platform=systrap`、`runsc debug` |
| 第 3 章 · Firecracker 与 Kata | 微虚机怎样做到 `8 ms` 唤醒与零双份页缓存？ | 极简 `4` 设备、快照 `mmap`、`runtime-rs`、`virtio-fs` DAX | `kata-runtime check`、`pmap -x <vmm_pid>` |
| 第 4 章 · 选型矩阵与机密容器 | `1,000` 个沙箱占多少内存？GPU 如何防宿主窥探？ | `RuntimeClass`、`PodOverhead`、Intel TDX、H100 CC | `kubectl get runtimeclass`、`nvidia-smi conf-compute` |
| 第 5–6 章 · 故障复盘与 Runbook | 遇 Dirty Pipe、`clone3` `EPERM` 或虚机 OOM 如何止血？ | `CVE-2022-0847`、`ENOSYS` 契约、12 项核查清单 | `ausearch -m SECCOMP`、`strace -e clone3` |

## 第 1 章 · 共享内核攻击面与第一层纵深：Capabilities、`seccomp-bpf`、Landlock 与 eBPF LSM

在标准 `runc` 容器内执行 `syscall` 指令，CPU 会在数纳秒内切入宿主机唯一的 Ring 0 内核态。Namespace 仅隔离局部查找表，拦不住内核代码路径自身的内存破坏漏洞。

### 1.1 `454` 个系统调用攻击面与 `41` 项 Linux Capabilities 拆解

Linux `6.6` LTS 的 `arch/x86/entry/syscalls/syscall_64.tbl`（`6.x` 系列共 `450+` 个）定义了 **`454` 个**系统调用。常规微服务仅依赖 `40`～`70` 个核心调用，其余近 `400` 个入口指向复杂内核子系统。历年逃逸统计表明，**高危提权 CVE 高度集中在边缘调用与新型异步子系统**：Google `2023` 年 kCTF 悬赏复盘显示，仅 `io_uring` 一个子系统就占全部 Linux 内核漏洞利用提交的 **`60%`**，促使其在 ChromeOS、Android 与 GKE 中对不可信进程默认禁用 `io_uring` [[4]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)；此外，`nf_tables` 状态机漏洞（如 `CVE-2024-1086`）常借 User Namespace 内的 `CAP_NET_ADMIN` 提权，而 `userfaultfd` 则被普遍用于挂起内核缺页路径、人为拉长条件竞争窗口。

收敛攻击面的第一步是拆分 `root` 特权。至 Linux `5.9` 引入 `CAP_CHECKPOINT_RESTORE`（编号 `40`）后，Linux `6.x` 共定义 **`41` 项 Capabilities**（编号 `0`～`40`），以 `64` 位掩码存于 `task_struct->cred` 的五组集合 [[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)：`CapEff`（内核 `capable()` 实际鉴权位）、`CapPrm`（可激活上限池）、`CapInh` 与 `CapAmb`（允许 `uid 1000` 非特权进程跨 `execve` 仅保留单项 `CAP_NET_BIND_SERVICE` 绑定低端口），以及 **`CapBnd`（边界封顶集，剥离后即便容器内有 `SUID` 程序也无法重获该能力）**。

Docker 与 `containerd` 默认仅保留 `14` 项基础能力并剥离 `27` 项。线上最危险的反模式有二：一是开启 `privileged: true`（`--privileged`），将 `41` 位全开（`/proc/<pid>/status` 呈 `000001ffffffffff`）、透传宿主 `/dev` 块设备并关停 `seccomp` 与 AppArmor；二是滥授 **`CAP_SYS_ADMIN`**——它在内核中放行超 **`25%`** 的 `capable()` 分支（含 `mount`、`swapon`、`setns`、`bpf`、`perf_event_open`），等同准 `root` 跳板 [[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)。遵循 Kubernetes Restricted PSS 标准，生产容器应声明 `drop: ["ALL"]` 与 `allowPrivilegeEscalation: false`（置位 `PR_SET_NO_NEW_PRIVS`）。

### 1.2 `seccomp-bpf` 过滤链、封禁 `44+` 个高危调用与 `50 ns` JIT 开销

剥离特权位后，非特权进程仍能触发免特权调用（如 `userfaultfd`、`io_uring_setup`、`keyctl`），需由 **`seccomp-bpf`（Linux `3.5+`）** 在系统调用入口处拦截 [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html)。线程置位 `TIF_SECCOMP` 后，`do_syscall_64()` 在查 `sys_call_table` 前先进入 `__secure_computing()`，向 `task_struct->seccomp.filter` 链表上的 cBPF 程序传入 `64 B` 只读上下文：

```c
/* Linux 6.6: include/uapi/linux/seccomp.h */
struct seccomp_data {
    int   nr;                   /* 系统调用号（x86_64 与 ia32/arm64 编号不同） */
    __u32 arch;                 /* AUDIT_ARCH_X86_64，必验字段以防 int 0x80 错位绕过 */
    __u64 instruction_pointer;  /* 用户态 RIP 指令地址 */
    __u64 args[6];              /* 6 个寄存器数值或指针地址（禁止解引用用户态内存） */
};
```

内核会遍历链表上所有过滤器并取最严动作（`KILL_PROCESS` > `KILL_THREAD` > `TRAP` > `ERRNO` > `USER_NOTIF` > `TRACE` > `LOG` > `ALLOW`），子进程追加规则无法放宽父进程限制 [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html)。Moby 与 `containerd` 的 **`RuntimeDefault`** 采用白名单机制：显式放行 **`300+` 个**常规调用，默认封禁 **`44+` 个**高危系统调用 [[3]](https://docs.docker.com/engine/security/seccomp/)，核心拦截项包括：内核与字节码注入类（`kexec_load`、`kexec_file_load`、`init_module`、`finit_module`、`delete_module`、`bpf`）、竞争放大与高频漏洞类（`userfaultfd`、`io_uring_setup`、`io_uring_enter`、`io_uring_register`、`keyctl`、`add_key`、`request_key`、`perf_event_open`）及宿主状态篡改类（`mount`、`umount2`、`pivot_root`、`swapon`、`clock_settime`、`acct`、`ioperm`、`iopl`、`open_by_handle_at`）。

![seccomp-bpf 在分发前过滤调用，错返 EPERM 会阻断 glibc 降级](assets/13-sandbox-microvm/fig-02.svg)

开启 BPF JIT（`net.core.bpf_jit_enable = 1`）后，单次 `seccomp-bpf` 过滤仅耗时 **`30`～`80 ns`**（均值约 **`50 ns`**）。复算高并发网关损耗（示意）：单核每秒执行 `100,000` 次系统调用，每秒过滤开销仅为 $`100,000 \times 50\text{ ns} = 5\text{ ms}`$，仅占单核 CPU 的 `0.5%`。但如上图右侧所示，当新镜像 `glibc` 尝试调用 `clone3`（调用号 `435`）而旧节点白名单未收录时，若默认返回 **`EPERM`（错误码 `1`）** 会直接导致 `pthread_create` 崩溃；必须按新版 OCI 规范将未知调用 `defaultErrnoRet` 设为 **`ENOSYS`（错误码 `38`）**，触发 `glibc` 平滑降级至 `clone`（调用号 `56`）[[5]](https://github.com/opencontainers/runtime-spec/pull/1087)。Kubernetes `1.27+` 已将 `SeccompDefault` 推至 GA，建议节点级全局启用。

### 1.3 AppArmor / SELinux 与 Linux `5.13+` Landlock 无特权自沙箱

`seccomp` 无法判断打开的具体路径，文件与网络对象级访问控制由 **LSM** 承担：Ubuntu 默认用 **AppArmor** `container-default` 禁写 `/proc/sys/**` 与 `/sys/firmware/**`；RHEL / Fedora CoreOS 用 **SELinux** `svirt_lxc_net_t` 配合随机 MCS 类别标签（如 `s0:c123,c456`）阻断跨容器文件访问。但二者均依赖宿主机 `root` 预置静态策略。

Linux `5.13` 引入、经 `6.4`（ABI v4 网络 TCP `bind`/`connect` 控制）演进的 **Landlock LSM** 允许容器内**无特权进程**（置位 `PR_SET_NO_NEW_PRIVS` 后）在初始化完成后动态自缚手脚，最多叠加 **`16` 层**规则集 [[6]](https://docs.kernel.org/userspace-api/landlock.html)：

```c
/* Linux 6.4+ Landlock：无特权进程锁定只读库目录与网络端口 */
struct landlock_ruleset_attr attr = {
    .handled_access_fs  = LANDLOCK_ACCESS_FS_EXECUTE | LANDLOCK_ACCESS_FS_READ_FILE |
                          LANDLOCK_ACCESS_FS_WRITE_FILE,
    .handled_access_net = LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP,
};
int ruleset_fd = syscall(__NR_landlock_create_ruleset, &attr, sizeof(attr), 0);
struct landlock_path_beneath_attr usr_ro = {
    .allowed_access = LANDLOCK_ACCESS_FS_EXECUTE | LANDLOCK_ACCESS_FS_READ_FILE,
    .parent_fd      = open("/usr", O_PATH | O_CLOEXEC),
};
syscall(__NR_landlock_add_rule, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, &usr_ro, 0);
prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0);
syscall(__NR_landlock_restrict_self, ruleset_fd, 0); /* 子孙进程强制继承，不可逆 */
```

Landlock 将规则直接锚定在内核 VFS `inode` 层级上，天然免疫符号链接绕过。

### 1.4 `seccomp` 的 TOCTOU 盲区与 eBPF LSM（Tetragon）内核态同步阻断

为何 `seccomp-bpf` 严禁读取 `openat` 参数里的文件名指针？因为刚进系统调用时字符串仍在用户态内存中，若过滤器检查完 `/tmp/ok` 放行，攻击者的并发线程可在内核真正执行 `getname_flags()` 前的百纳秒窗口内原地篡改为 `/etc/shadow`，形成经典的 **TOCTOU（Time-of-Check to Time-of-Use）双重取指竞争** [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html) [[7]](https://docs.kernel.org/bpf/prog_lsm.html)。

Linux `5.7+` 的 **eBPF LSM** 将拦截点下沉至参数已拷入内核结构体（`struct file *`、`struct linux_binprm *`）之后的 `200+` 个 `security_*` 钩子上 [[7]](https://docs.kernel.org/bpf/prog_lsm.html)。借助 Cilium **Tetragon**（或 Aqua Tracee），SRE 可下发 `TracingPolicy` 实时监控非宿主根空间进程：一旦触碰 `/proc/sys/kernel/core_pattern` 等逃逸跳板，直接在内核态投递 `SIGKILL` 同步阻断 [[8]](https://tetragon.io/docs/concepts/enforcement/)：

```yaml
apiVersion: cilium.io/v1alpha1
kind: TracingPolicy
metadata:
  name: block-core-pattern-escape
spec:
  kprobes:
    - call: "security_file_permission"
      syscall: false
      args: [{index: 0, type: "file"}, {index: 1, type: "int"}]
      selectors:
        - matchNamespaces: [{namespace: Pid, operator: NotIn, values: ["host_ns"]}]
          matchArgs:
            - {index: 0, operator: "Equal", values: ["/proc/sys/kernel/core_pattern"]}
            - {index: 1, operator: "Equal", values: ["2"]} # MAY_WRITE
          matchActions: [{action: Sigkill}]
```

即便拉满上述四层加固，白名单内放行的常规调用（如 `pipe2`、`splice`、`mmap`）一旦爆出零日漏洞仍会击穿宿主机。要彻底切断内核共享，必须引入用户态应用内核（gVisor）或轻量级硬件微虚机（Firecracker / Kata）。

## 第 2 章 · 用户态内核拦截路线：Google gVisor（`runsc`）架构与性能边界

gVisor（OCI 运行时 **`runsc`**）的核心思路是：用具备内存安全与边界检查的 **Go 语言**在用户态重写一层「应用内核」，当场消化不可信容器的系统调用，避免其直触宿主机 Ring 0 代码 [[9]](https://gvisor.dev/docs/architecture_guide/architecture/)。

### 2.1 Sentry 应用内核、Netstack 与 Gofer `LISAFS` 隔离模型

`containerd-shim-runsc-v1` 为每个沙箱拉起两个权限严苛分离的用户态进程 [[9]](https://gvisor.dev/docs/architecture_guide/architecture/)：

![gVisor 用 Sentry 拦截系统调用，借 Gofer 隔离宿主文件访问](assets/13-sandbox-microvm/fig-03.svg)

1. **Sentry 与 Netstack**：Sentry 在用户态实现了 **`270+` 个** Linux 系统调用（含进程表、虚拟内存管理、信号及纯 Go 编写的用户态 TCP/IP 协议栈 **Netstack**）。应用收发网络包在 Sentry 堆内完成协议解析，宿主机仅见 `AF_PACKET` 原始以太网帧；即便畸形报文触发解析缺陷，也只会引发单沙箱 Go `panic` 退出。同时，Sentry 启动后用宿主机 `seccomp-bpf` 将自身锁死在约 **`68` 个**宿主基础调用（`mmap`、`futex`、`epoll_wait`、`read/write` 等）内，**严禁调用 `openat`、`socket` 或 `execve`** [[9]](https://gvisor.dev/docs/architecture_guide/architecture/)。
2. **Gofer 文件代理与 `LISAFS` 协议**：容器需打开镜像或卷文件时，Sentry 通过预建的 `AF_UNIX` 套接字请求独立的 **Gofer** 代理进程。`2022` 年起 gVisor 用自研 **`LISAFS`** 取代了高往返开销的 `9P2000.L` [[11]](https://gvisor.dev/blog/2022/05/16/lisafs/)：支持单次共享内存 RPC 批量穿透多级目录（Batch Walk），并经 `SCM_RIGHTS` 将宿主打开的 `fd` 传回 Sentry，使后续大块顺序读写与 `mmap` 直接操作该 `fd`。

### 2.2 三代平台拦截后端：`ptrace` → `KVM` → `Systrap`（`5 B` 跳转补丁）

未修改的容器二进制执行 `syscall` 时如何被劫持进 Sentry？gVisor 的 **Platform** 抽象经历了三代演进 [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young) [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)：

![Systrap 用 5 B 跳转补丁省掉陷入开销，空调用压至 350 ns](assets/13-sandbox-microvm/fig-04.svg)

1. **初代 `ptrace` 平台**：借 `PTRACE_SYSEMU` 跟踪线程，单次调用需陷入宿主内核并经历 **`2` 轮跨进程调度唤醒**读写寄存器，空调用 `getpid()` 耗时高达 **`12,000 ns`（`12 us`）**（原生仅约 `60 ns`）。USENIX HotCloud `2019` 论文实测证实其系统调用密集负载退化超一个数量级 [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young)。
2. **二代 `KVM` 平台**：将 Sentry 放入虚机 **Guest Ring 0**、应用放入 **Guest Ring 3**，利用环级切入省掉宿主进程切换，`getpid()` 降至 **`1,500 ns`（`1.5 us`）**；但 Sentry 调宿主接口会触发 `VM-Exit`，且**强依赖 `/dev/kvm`**，无法在默认关闭嵌套虚拟化的普通公有云虚拟机上运行。
3. **三代 `Systrap` 平台（`2023` 年起默认主力）**：彻底摆脱 `/dev/kvm` 依赖 [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)。应用首次执行 **`2 B`** 的 `syscall` 指令（`0f 05`）时由 `seccomp` 返回 `SECCOMP_RET_TRAP` 触发 `1` 次 `SIGSYS` 信号；信号处理函数随即扫描周边指令窗口，将这 `2 B` 连同相邻安全前导字节**原地热替换为一条 `5 B` 的 `jmp rel32` 无条件跳转指令**，直跳用户态跳板页！后续调用在纯用户态 Ring 3 经共享内存槽位与 `sys_futex_waitv`（Linux `6.6` 主线优化原语）交接给 Sentry 协程，**零内核陷入、零信号开销**，热路径 `getpid()` 压至 **`350–600 ns`（最低约 `350 ns`）**，比 `ptrace` 快超 `20` 倍且反超 `KVM` 平台 [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)。

### 2.3 性能边界复算：为何纯计算近原生，而 `50,000` 次冷文件打开慢 `14` 倍？

纯 CPU 计算与大块内存流式读写不经过拦截器，损耗 `< 5%`；但 `npm install`、`go build` 或大型 Python 包冷导入会触发海量首次冷文件元数据请求。复算访问 **`50,000` 个（`5 万`个）**未缓存小文件的 `openat + fstat + close` 耗时（示意）：

- **原生 `runc`（宿主热页缓存）**：单组约 `2.5 μs`，合计 $`50,000 \times 2.5\text{ }\mu\text{s} = 125\text{ ms}`$。
- **gVisor `runsc` 冷打开（或开启 `--file-access=shared` 共享卷）**：每次未命中 Sentry 缓存均需跨 `AF_UNIX` 经 `LISAFS` 往返 Gofer 调宿主 VFS，单组耗时升至约 **`35 μs`（`35 us`）**，合计 $`50,000 \times 35\text{ }\mu\text{s} = 1,750\text{ ms}`$，足足慢了 **`14` 倍**！

生产调优铁律：将构建与解压目录挂为 `emptyDir: { medium: Memory }`（走 Sentry 内部纯内存 `tmpfs`，零 Gofer RPC）；根镜像保持 `--file-access=exclusive` + `--overlay2=root:self`；若业务强依赖 `io_uring` 或 `100%` 完整内核 ABI，直接选用硬件微虚机。

## 第 3 章 · 轻量级硬件虚拟化沙箱：Firecracker 微虚机与 Kata Containers `3.x`

面对多租户 Serverless 与大模型生成代码执行场景，最彻底的防线是用硬件虚拟化（VT-x/AMD-V + EPT）将每个租户关进独立 Guest Linux 内核，同时把 VMM 裁剪到容器级体量。

### 3.1 AWS Firecracker：极简 `4` 设备、`125 ms` 冷启动与 `8 ms` 快照克隆

传统 QEMU 累积了超 **`140 万`行** C 代码，模拟 BIOS/UEFI、PCI 总线、软驱与显卡等繁杂外设，不仅冷启动需 `1`～`3 s`、单实例底噪 `30`～`130 MiB`，模拟层更曾爆出 Venom（`CVE-2015-3456`）逃逸漏洞。AWS 在 USENIX NSDI `2020` 发布的 **Firecracker**（Lambda 与 Fargate 底座）用约 **`50,000` 行 Rust 代码**重写了专用 KVM VMM [[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)：

1. **零固件直引与 `4` 类极简设备**：砍掉 BIOS 与 PCI 枚举，直接将 `vmlinux` 加载至长模式入口；全机仅保留 **`4` 类设备**——`virtio-net`、`virtio-block`、`virtio-vsock` 及极简串口/复位控制器，并内建网络与磁盘令牌桶限速器。生产中由伴生 **`jailer`** 先行完成 `chroot`、独立 Namespace、cgroups 限额、非特权 `uid` 降权与约 `35` 个调用的极窄 `seccomp` 囚禁。
2. **NSDI `2020` 核心实测数据**：单微虚机 VMM 内存底噪 **`< 5 MiB`**（单裸金属机可高密并发 **`4,000` 台**），端到端冷启动仅 **`125 ms`**（其中 VMM 初始化 **`12 ms`**，极简 Guest 内核引导 **`113 ms`**）[[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)。

![Firecracker 冷启动需 125 ms，快照按需映射将唤醒压至 8 ms](assets/13-sandbox-microvm/fig-05.svg)

在 **AI Coding Agent 代码沙箱（如 E2B [[15]](https://github.com/e2b-dev/E2B)）** 中，冷启动后再 `import pandas, numpy` 仍需 `600`～`800 ms`。如上图所示，**Firecracker 预热快照克隆**先把导完库的待命虚机冻结导出设备状态与内存文件 `mem.bin`；新会话到达时，新 VMM 以 **`mmap(..., MAP_PRIVATE)`** 按需映射宿主 Page Cache 中的 `mem.bin`（远端存储可配 `userfaultfd` 懒加载），仅需 **`8 ms`** 即可唤醒 vCPU，叠加 **`7 ms`** 熵池重播与网络重置，**`15 ms`** 内端到端就绪，且千台克隆实例通过宿主机写时复制（CoW）共享全部只读内存页 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md) [[15]](https://github.com/e2b-dev/E2B)！注意克隆安全铁律：同一快照恢复的虚机初始 CSPRNG 状态完全一致，必须启用 **`VMGenID`**（Linux `5.18+` 原生支持）在恢复瞬间触发客户机重播种 `/dev/urandom` 并刷新应用随机种子，严防密钥流重放 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)。

### 3.2 Kata Containers `3.x`：`runtime-rs` 与 `virtio-fs` DAX 根除双份页缓存

Firecracker 不支持宿主目录共享（`virtio-fs`）与 PCIe/VFIO GPU 直通。对接标准 Kubernetes 多容器 Pod 与异构设备的主力方案是 **Kata Containers `3.x`**（`1` 个 Pod = `1` 台微虚机）[[16]](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md)：宿主机由 **`containerd-shim-kata-v2`** 对接 CRI（`3.x` 的纯 Rust **`runtime-rs`** 更将 shim 与内置 **Dragonball** VMM 合入单进程，亦可切换 **Cloud Hypervisor** 或 QEMU [[18]](https://github.com/cloud-hypervisor/cloud-hypervisor)），经 `AF_VSOCK` 驱动虚机内约 `10 MiB` 的 `kata-agent` 管理业务与 Sidecar 容器。

Kata 将宿主机 OverlayFS 根镜像共享给客户机依赖 **`virtio-fs`**，此处藏着微虚机最经典的内存陷阱——**双份页缓存（Double Page Cache）** [[17]](https://virtio-fs.gitlab.io/)：

![Kata 借 virtio-fs DAX 直映宿主页缓存，消除 820 MiB 双份缓存](assets/13-sandbox-microvm/fig-06.svg)

- **漏开 DAX 时的翻倍占用**：当微虚机内 `RSS` 为 **`1,150 MiB`** 的容器读取 **`820 MiB`** 依赖库与样本时，宿主 `virtiofsd` 产生 `820 MiB` Host Page Cache；数据拷入虚机后，Guest 内核又分配 **`820 MiB`** Guest Page Cache——而客户机缓存对宿主机而言属于 VMM 进程的**不可回收匿名页**，无法被宿主内存回收器释放，极易撑爆父级 cgroup！
- **开启 `virtio-fs` DAX 窗口直映**：配置 `virtio_fs_cache_size = 1024`（`1 GiB` PCI BAR 窗口）后，`virtiofsd` 响应 `FUSE_SETUPMAPPING` 按 **`2 MiB`** 切片调用 `mmap`，直接将宿主机 Page Cache 物理页帧填入客户机 **EPT 二阶段页表** [[17]](https://virtio-fs.gitlab.io/)。客户机读写文件原地直达宿主单份 `820 MiB` 页缓存，彻底消灭客户机重复缓存并支持同节点多台微虚机跨实例共享基础镜像物理页。

## 第 4 章 · 多租户沙箱选型矩阵、节点容量复算与 GPU 机密容器演进

生产集群无需全量承担虚拟化损耗，标准做法是通过 **Kubernetes `RuntimeClass`** 按信任等级在同一集群内分级混跑 [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)。

### 4.1 Kubernetes `RuntimeClass` 分流与 `PodOverhead` 外层配额保护

运维在节点 `/etc/containerd/config.toml` 注册多套运行时插件表后，业务 Pod 只需指定 `spec.runtimeClassName` 即可分流。微虚机上线最关键的配置是声明 **`overhead.podFixed`（PodOverhead）** [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)：

```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: kata-clh
handler: kata-clh
overhead:
  podFixed:
    cpu: "150m"
    memory: "256Mi"        # 覆盖 VMM + virtiofsd + Guest Kernel 固定底噪（256 MiB）
scheduling:
  nodeSelector:
    katacontainers.io/kata-runtime: "true"
```

在 `cgroups v2` 树下，`kubelet` 将业务容器与宿主机 `shim`、VMM、`virtiofsd` 统一放进父级 `pod<uid>.slice`。若漏配 `podFixed`，父级 `memory.max` 严格等于容器 `limits.memory`，业务刚吃满配额就会把外层 VMM 一起拖入宿主 OOM！声明 `256Mi`（`256 MiB`）后，调度器扣减资源与 `kubelet` 设置父级 `memory.max` 时均会自动加上这 `256 MiB` 基础设施余量。

### 4.2 `256 GiB` 节点并发运行 `1,000` 个沙箱的整机内存复算

给定单台宿主机物理内存上限 **`256 GiB`**，并发运行 **`1,000` 个**沙箱实例；单实例私有工作集为 **`128 MiB`**，且均加载一份 **`64 MiB`** 的公共只读标准库（示意复算）：

1. **`runc + seccomp`**：单实例 `shim` 底噪 **`~4 MiB`**（取 `4 MiB`），公共库经宿主页缓存全局仅存 `1` 份：
   $$M_{\text{runc}} = 64\text{ MiB} + 1,000 \times (128 + 4)\text{ MiB} = 132,064\text{ MiB} \approx 128.97\text{ GiB}$$
2. **Firecracker 快照克隆（`MAP_PRIVATE` CoW）**：母本含 `16 MiB` 极简内核与 `64 MiB` 公共库（共 `80 MiB` 单份共享），单实例 VMM 底噪 **`< 5 MiB`**（取 `4 MiB`）加 `128 MiB` 业务脏页：
   $$M_{\text{fc-snap}} = 80\text{ MiB} + 1,000 \times (128 + 4)\text{ MiB} = 132,080\text{ MiB} \approx 128.98\text{ GiB}$$
3. **gVisor `Systrap`**：Sentry + Gofer 底噪约 **`~24 MiB`**（取 `24 MiB`），只读镜像复用宿主页缓存：
   $$M_{\text{gvisor}} = 64\text{ MiB} + 1,000 \times (128 + 24)\text{ MiB} = 152,064\text{ MiB} \approx 148.50\text{ GiB}\ (148.5\text{ GiB})$$
4. **Kata `3.x`（开启 vs 漏开 DAX）**：单 Pod 微虚机固定底噪约 **`~140 MiB`**（取 `140 MiB`）。开启 DAX 时总占用为 $`64 + 1,000 \times (128 + 140) = 268,064\text{ MiB} \approx 261.78\text{ GiB}`$，略超 `256 GiB` 上限（同节点安全并发需压至约 `850` 个）；若**漏开 DAX**，每个虚机额外复制 `64 MiB` Guest Page Cache，总占用飙至 $`268,064 + 1,000 \times 64 = 332,064\text{ MiB} \approx 324.28\text{ GiB}`$，直接触发整机 OOM！

![1,000 个并发沙箱下，快照共享内存把整机占用压在 128.98 GiB](assets/13-sandbox-microvm/fig-07.svg)

### 4.3 四类沙箱选型决策矩阵与 GPU 机密容器（CoCo）演进

综合隔离边界、启动耗时（`runc` `50–80 ms`、gVisor `120–180 ms`、Firecracker 冷启 `125 ms`/快照 `8 ms`、Kata `250–500 ms`）、单实例底噪、`50,000` 次（`5 万`次）冷文件打开耗时、系统调用兼容性（`100%` 全集禁 `44+` 高危调用 vs `270+` 调用）与 GPU 支持，选型矩阵如下：

![快照微虚机兼顾强隔离与 8 ms 启动，GPU 机密计算必选 Kata](assets/13-sandbox-microvm/fig-08.svg)

在多租户 AI 推理与微调场景中，`runc` 仅挂载宿主 `/dev/nvidia*` 共享 `nvidia.ko` 驱动；gVisor 虽提供实验性 `nvproxy` 转发部分 CUDA `ioctl`，仍无法隔离内核驱动漏洞或防宿主机 `root` 窥探权重。**Kata Containers `3.x` + CNCF Confidential Containers（CoCo）** 给出了硬件级零信任方案 [[20]](https://confidentialcontainers.org/docs/overview/) [[21]](https://www.nvidia.com/en-us/data-center/solutions/confidential-computing/)：CPU 内存由 **Intel TDX** 或 **AMD SEV-SNP** 按虚机密钥实时硬件加密；GPU 通过 IOMMU + VFIO 将开启机密计算模式的 **NVIDIA H100（`H100 CC`）** 直通进 Kata 虚机，经 **SPDM** 硬件远程证明协商会话密钥，跨 PCIe 总线传输的权重与激活张量全程经 **AES-GCM 引擎与加密弹跳缓冲区（Bounce Buffer）** 密文搬运 [[21]](https://www.nvidia.com/en-us/data-center/solutions/confidential-computing/)。尽管 Bounce Buffer 令 PCIe 小包 H2D/D2H 带宽折损 `15%`～`30%`，但大模型解码阶段计算常驻显存，端到端吞吐损耗 `< 5%`。

## 第 5 章 · 公开安全逃逸与生产排障复盘

### 5.1 案例一：Dirty Pipe（`CVE-2022-0847`）覆写宿主机只读镜像页缓存逃逸

- **现象与冲击**：`2022` 年 Max Kellermann 披露 Linux `5.8–5.16.10`（`5.8`～`5.16.10`）漏洞 **Dirty Pipe（`CVE-2022-0847`）** [[22]](https://dirtypipe.cm4all.com/)。一个以非特权 `uid 1000` 运行、剥离全部 `41` 项 Capabilities、开启 `RuntimeDefault` seccomp 且设 `readOnlyRootFilesystem: true` 的 `runc` 容器，无需特权即可将提权载荷直接覆写进宿主只读镜像层 `/usr/bin/su`，令同节点共享该镜像层的容器与 `exec` 会话瞬间沦陷。

![Dirty Pipe 借残留合并标志绕过只读校验，直接覆写宿主共享页缓存](assets/13-sandbox-microvm/fig-09.svg)

- **根因与防线对比**：进程先写满再读空匿名管道，使 `struct pipe_buffer` 槽位残留 `PIPE_BUF_FLAG_CAN_MERGE`（**`0x10`**）合并标志；随后调用 `splice()` 将只读文件的 **`4 KiB`** 宿主机共享 Page Cache 零拷贝挂入该槽位时，内核漏掉了 `buf->flags = 0` 清零 [[22]](https://dirtypipe.cm4all.com/)！紧接着调 `write()` 写管道，内核误判可合并，绕过 VFS 只读校验与 OverlayFS Copy-up 原地改写宿主页缓存。由于 `pipe2`/`splice`/`write` 均属 `seccomp` 必放行的常规调用，共享内核防线被直接穿透；而 **gVisor**（管道在用户态 Go 内存中实现）与 **Firecracker / Kata**（独立客户机内核隔离宿主机 `pipe_buffer`）天然免疫。修复需升级宿主内核至 `5.16.11` / `5.15.25` / `5.10.102+`。

### 5.2 案例二：旧版 `seccomp` 错返 `EPERM` 阻断 `glibc 2.34+` 降级引发 `clone3` 崩溃

- **线上现象**：微服务基础镜像升至 Ubuntu `22.04`（`glibc 2.35`）后，灰度至存量旧节点（Docker `20.10.7` / `containerd 1.4`）时，JVM 启动即报 `pthread_create failed (EPERM)` 崩溃，`apt-get` 与 Python 子进程全面报错 `Operation not permitted`。
- **根因与止血**：宿主机 `strace -f -e trace=clone3,clone,faccessat2` 捕获到关键现场：

```text
[pid 28419] clone3({flags=CLONE_VM|CLONE_FS|...}, 88) = -1 EPERM (Operation not permitted)
```

`glibc 2.34+` 优先尝试新系统调用 **`clone3`（`435`）** 与 `faccessat2`（`439`）（早期 `statx` `332` 亦同）。按兼容契约，沙箱不识别新调用须返回 **`ENOSYS`（错误码 `38`）**，触发 `glibc` 自动回退至传统 **`clone`（`56`）**；但旧版 `RuntimeDefault` 将未知调用默认拦截为 **`EPERM`（错误码 `1`）**，`glibc` 认定权限被显式封禁而直接放弃回退 [[5]](https://github.com/opencontainers/runtime-spec/pull/1087)。升级 `containerd >= 1.6` / `runc >= 1.1`（OCI PR `#1087` 已将兜底返回码改为 `ENOSYS`）即可根治；过渡期挂载补齐 `clone3` 的 `Localhost` profile，严禁切 `Unconfined`。

### 5.3 案例三：Kata 漏配 `PodOverhead` 叠合漏开 DAX 引发外层 cgroup 强杀 VMM

- **线上现象**：某评测平台将不可信 Pod 迁至 `RuntimeClass: kata-clh`（`limits.memory = 2,048 MiB`），加载 `820 MiB` 样本库时频繁报 `OOMKilled` 与 `dial vsock: connection reset`，但容器内业务峰值 `RSS` 仅 **`1,150 MiB`**。
- **根因与修复**：宿主机 `dmesg` 显示被杀者为 `cloud-hypervisor` VMM 进程！一是 `RuntimeClass` 漏配 `PodOverhead`，父级 cgroup 上限锁在 `2,048 MiB`，而 VMM、`virtiofsd` 与 Guest 内核已占 `180 MiB` 底噪；二是 `virtio_fs_cache_size = 0` 漏开 DAX，客户机分配的 `820 MiB` Guest Page Cache 在宿主机视角计入 VMM 不可回收匿名页，令父级 cgroup 冲至 $`1,150 + 820 + 180 = 2,150\text{ MiB} > 2,048\text{ MiB}`$ 触发强杀。补齐 `overhead.podFixed.memory: "256Mi"` 并开启 `1,024 MiB` DAX 窗口后，父级峰值回落至 `1,480 MiB`，故障归零。

## 第 6 章 · Runbook：多租户容器加固、RuntimeClass 沙箱选型与故障排障清单

- [ ] **1. 审计容器 `41` 项 Capabilities 掩码**：容器内执行 `capsh --print` 或宿主机执行 `grep -E '^Cap(Eff|Bnd)' /proc/<pid>/status` 配合 `capsh --decode=<hex>`；**阈值**：禁现 `000001ffffffffff` 全开掩码及 `cap_sys_admin`（非 `root` 容器应为全 `0`）；**动作**：配置 `capabilities.drop: ["ALL"]`，仅按需补单项 `NET_BIND_SERVICE`。
- [ ] **2. 核验 `seccomp-bpf` 与 `NoNewPrivs` 状态**：执行 `grep -E '^(NoNewPrivs|Seccomp|Seccomp_filters):' /proc/<pid>/status`；**阈值**：必须满足 `NoNewPrivs: 1`、`Seccomp: 2` 且 `Seccomp_filters >= 1`；**动作**：开启 `kubelet` `SeccompDefault` 并声明 `seccompProfile.type: RuntimeDefault`。
- [ ] **3. 排查 `seccomp` 错返 `EPERM` 引发的崩溃**：执行 `ausearch -m SECCOMP -ts recent` 或 `strace -f -e trace=clone3,faccessat2 -p <pid>`；**阈值**：命中高号段调用（如 `435`、`439`）返回 `-1 EPERM`；**动作**：升级 `containerd >= 1.6` / `runc >= 1.1` 确保默认返回 `ENOSYS`（`38`），临时挂载 `Localhost` 白名单。
- [ ] **4. 巡检集群特权与宿主名字空间共享 Pod**：执行 `kubectl get pods -A -o json | jq '[.items[] | select(.spec.hostPID==true or .spec.containers[].securityContext.privileged==true)] | length'`；**阈值**：业务 Namespace 内计数必须 `= 0`；**动作**：为业务空间绑定 PSA `pod-security.kubernetes.io/enforce=restricted` 标签。
- [ ] **5. 核查宿主机 LSM 启用链与 Landlock 版本**：执行 `cat /sys/kernel/security/lsm` 与 `dmesg | grep -i landlock`；**阈值**：含 `landlock`、`apparmor`/`selinux`、`bpf` 且内核 `>= 5.13`（网络规则需 ABI `>= 4` 即内核 `>= 6.4`）；**动作**：在 GRUB 启动参数补齐 `lsm=...` 列表。
- [ ] **6. 验证 eBPF LSM 逃逸敏感路径同步阻断**：执行 `kubectl get tracingpolicies.cilium.io` 与 `tetra getevents -o compact`；**阈值**：非宿主根空间写 `/proc/sys/kernel/core_pattern` 未阻断事件 `= 0`；**动作**：下发挂载 `security_file_permission` 的 Tetragon `Sigkill` 策略。
- [ ] **7. 确认 gVisor `runsc` 启用 `Systrap` 后端**：检查 `ps -ef | grep runsc-sandbox`；**阈值**：禁用遗留 `--platform=ptrace`（空调用 `12 us`），无 `/dev/kvm` 节点应 `100%` 运行 `systrap`（`350–600 ns`）；**动作**：升级 `runsc` 并在 `config.toml` 设 `platform = "systrap"`。
- [ ] **8. 定界 gVisor 小文件 I/O 退化瓶颈**：执行 `runsc debug --profile-cpu=/tmp/cpu.pprof <cid>`；**阈值**：Gofer `LISAFS` 跨进程开销占比 `> 30%` 或 `50,000` 次冷打开 `> 500 ms`；**动作**：构建临时目录改挂 `emptyDir: { medium: Memory }`，根卷保持 `--file-access=exclusive`。
- [ ] **9. 体检微虚机节点硬件虚拟化就绪度**：执行 `kata-runtime check` 与 `ls -l /dev/kvm /dev/vhost-vsock`；**阈值**：CPU 含 `vmx`/`svm` 标志且设备可读写；**动作**：开启裸金属或云主机嵌套虚拟化并加载 `vhost_vsock` 模块。
- [ ] **10. 核查 Firecracker 底噪、Jailer 与快照熵安全**：执行 `ps -o pid,user,rss -C firecracker` 与 `grep Seccomp /proc/<fc_pid>/status`；**阈值**：非 `root` 运行、`Seccomp: 2`、空载 VMM `< 5 MiB`、快照恢复 `<= 15 ms` 内完成重播熵；**动作**：强制经 `jailer` 拉起并开启 `VMGenID` 设备重播种 `/dev/urandom`。
- [ ] **11. 对齐 `RuntimeClass` `PodOverhead` 与 Kata DAX 窗口**：执行 `kubectl get runtimeclass kata-clh -o yaml` 并比对宿主 `pod<uid>.slice/memory.current` 与容器 `RSS`；**阈值**：`podFixed.memory >= 160Mi`（推荐 `256Mi`），宿主 VMM 匿名页与容器 `RSS` 差值 `< 256 MiB`；**动作**：配置 `virtio_fs_cache_size = 1024` 启用 DAX 或设 `cache = "none"`。
- [ ] **12. 校验 GPU 微虚机 IOMMU 隔离与机密计算状态**：检查 `/sys/kernel/iommu_groups/*/devices` 并在虚机内跑 `nvidia-smi conf-compute -f`；**阈值**：直通 GPU 独占纯净 IOMMU Group，机密模式下 CC 状态为 `ON / Ready`；**动作**：开启宿主机 `iommu=pt` 与 PCIe ACS 隔离，经 CoCo 验证 TDX 与 H100 CC 远程证明。

## 延伸阅读

- 📎 [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：深入 `do_syscall_64` 入口、`futex` 队列与 eBPF 验证器机制。
- 📎 [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：拆解 GPU VFIO 直通依赖的 IOMMU DMA 重映射与分组隔离。
- 📎 [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：补齐 KVM `VM-Exit` 开销及 `virtio-fs` DAX 背后的 EPT 二阶段页表。
- 📎 [SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)：详解 `virtiofsd` 的 `vhost-user` 共享内存环与 VFIO 直通链路。
- 📎 [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：对照共享内核下 User Namespace、`idmapped mounts` 与 `CVE-2019-5736`。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：理解父级 Pod cgroup `memory.max` 如何共同约束容器与 VMM 进程。
- 📎 [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：串联 `containerd` CRI 分发 `runc`、`runsc` 与 `kata-v2` 的调用链。
- 📎 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：剖析 `PodOverhead` 如何参与 Kubelet 驱逐计算与 QoS 保障。
- 📎 [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：衔接多租户 GPU 集群下的 MIG 切分、DRA 调度与硬件自愈。

## 参考文献

[1] Linux man-pages Project. capabilities(7) — Overview of Linux Capabilities (2024) [https://man7.org/linux/man-pages/man7/capabilities.7.html](https://man7.org/linux/man-pages/man7/capabilities.7.html)

[2] Linux Kernel Organization. Seccomp BPF Documentation (2024) [https://docs.kernel.org/userspace-api/seccomp_filter.html](https://docs.kernel.org/userspace-api/seccomp_filter.html)

[3] Moby & Docker Documentation. Seccomp Security Profiles for Docker (2024) [https://docs.docker.com/engine/security/seccomp/](https://docs.docker.com/engine/security/seccomp/)

[4] Google Security Blog. Learnings from kCTF VRP's 42 Linux Kernel Exploits — Disabling io_uring (2023) [https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)

[5] Open Container Initiative. OCI Runtime Spec PR #1087: Default Seccomp Errno ENOSYS (2021) [https://github.com/opencontainers/runtime-spec/pull/1087](https://github.com/opencontainers/runtime-spec/pull/1087)

[6] Mickaël Salaün & Linux Kernel Organization. Landlock: Unprivileged Access Control (2024) [https://docs.kernel.org/userspace-api/landlock.html](https://docs.kernel.org/userspace-api/landlock.html)

[7] Linux Kernel Organization. LSM BPF Programs (eBPF LSM) (2024) [https://docs.kernel.org/bpf/prog_lsm.html](https://docs.kernel.org/bpf/prog_lsm.html)

[8] Cilium Project. Tetragon Runtime Enforcement Documentation (2024) [https://tetragon.io/docs/concepts/enforcement/](https://tetragon.io/docs/concepts/enforcement/)

[9] Google gVisor Project. gVisor Architecture Guide — Sentry, Gofer, and Security Model (2024) [https://gvisor.dev/docs/architecture_guide/architecture/](https://gvisor.dev/docs/architecture_guide/architecture/)

[10] Ethan G. Young et al. The True Cost of Containing: A gVisor Case Study (USENIX HotCloud, 2019) [https://www.usenix.org/conference/hotcloud19/presentation/young](https://www.usenix.org/conference/hotcloud19/presentation/young)

[11] Google gVisor Blog. LISAFS: Linux Sandbox File System (2022) [https://gvisor.dev/blog/2022/05/16/lisafs/](https://gvisor.dev/blog/2022/05/16/lisafs/)

[12] Google gVisor Blog. Systrap: A Next-Generation Syscall Interception Platform for gVisor (2023) [https://gvisor.dev/blog/2023/04/28/systrap-release/](https://gvisor.dev/blog/2023/04/28/systrap-release/)

[13] Alexandru Agache et al. Firecracker: Lightweight Virtualization for Serverless Applications (USENIX NSDI, 2020) [https://www.usenix.org/conference/nsdi20/presentation/agache](https://www.usenix.org/conference/nsdi20/presentation/agache)

[14] Firecracker MicroVM Project. Snapshotting and Randomness Safety for Clones (2024) [https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)

[15] E2B Open Source. E2B Sandboxes — Firecracker MicroVM Infrastructure for AI Agents (2024) [https://github.com/e2b-dev/E2B](https://github.com/e2b-dev/E2B)

[16] Kata Containers Project. Kata Containers 3.x Architecture Overview & runtime-rs (2024) [https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md)

[17] QEMU & Linux virtio-fs Team. virtiofs Shared File System and DAX Window (2024) [https://virtio-fs.gitlab.io/](https://virtio-fs.gitlab.io/)

[18] Cloud Hypervisor Project. Cloud Hypervisor — A Rust VMM for Modern Cloud Workloads (2024) [https://github.com/cloud-hypervisor/cloud-hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor)

[19] Kubernetes Documentation. RuntimeClass and Pod Overhead Scheduling (2024) [https://kubernetes.io/docs/concepts/containers/runtime-class/](https://kubernetes.io/docs/concepts/containers/runtime-class/)

[20] CNCF Confidential Containers Project. Confidential Containers Architecture Overview (2024) [https://confidentialcontainers.org/docs/overview/](https://confidentialcontainers.org/docs/overview/)

[21] NVIDIA Corporation. NVIDIA H100 Tensor Core GPU Confidential Computing Whitepaper (2023) [https://www.nvidia.com/en-us/data-center/solutions/confidential-computing/](https://www.nvidia.com/en-us/data-center/solutions/confidential-computing/)

[22] Max Kellermann. The Dirty Pipe Vulnerability (CVE-2022-0847) (2022) [https://dirtypipe.cm4all.com/](https://dirtypipe.cm4all.com/)

---

上一篇：[SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md) · [目录](./README.md) · 下一篇：[SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)
