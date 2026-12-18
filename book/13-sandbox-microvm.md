# SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机

> Namespace 与 cgroups 仅裁剪视图与配额，所有 `runc` 容器仍直通宿主机内核的 `365` 个 `x86_64` 系统调用（Linux `6.6` 最大编号 `453`）与共享页缓存；一旦承载多租户插件、Serverless 函数或 AI Coding Agent 生成的任意代码，共享 Ring 0 内核就会成为单点逃逸隐患。
> 本篇沿「共享内核加固 → 用户态内核拦截 → 极简硬件微虚机 → 机密容器」四层防线，量化钩子损耗、调用转译边界、快照页共享与双份页缓存陷阱。公开数据核对于 2026 年 12 月。

## 核心结论

- **共享内核逃逸集中在边缘系统调用，首道防线须同时收紧 `41` 项 Capabilities 与 `seccomp-bpf` 白名单**。Linux `6.6`（`x86_64`）定义了 `365` 个系统调用（最大编号 `453`），仅 `io_uring` 便在 Google kCTF 复盘的过去一年内占内核漏洞提交的 `60%` [[4]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)。生产容器须剥离全部高危能力（严禁 `--privileged` 或高度重载的 `CAP_SYS_ADMIN`）[[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)，开启默认封禁约 `44` 个高危调用的 `RuntimeDefault` `seccomp-bpf` [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html) [[3]](https://docs.docker.com/engine/security/seccomp/)（BPF JIT 下单次过滤为数十纳秒量级）。对指针解引用盲区，则叠加 Linux `5.13+` Landlock 或 Tetragon eBPF LSM 补齐 [[6]](https://docs.kernel.org/userspace-api/landlock.html) [[8]](https://tetragon.io/docs/concepts/enforcement/)。
- **gVisor（`runsc`）以 Go 用户态内核 Sentry 切掉宿主攻击面，`Systrap` 免除了嵌套虚拟化，但冷小文件打开仍是性能边界**。Sentry 在用户态实现 `270+` 个 Linux 系统调用与 Netstack 协议栈，并借宿主机 `seccomp-bpf` 缩减宿主系统调用面 [[9]](https://gvisor.dev/docs/architecture_guide/intro/)：旧版纯 Gofer 模式禁用 `openat`，`2023` 年起默认启用的 Directfs 则允许受限 `openat` 以绕过 Gofer 往返 [[11]](https://gvisor.dev/blog/2023/06/27/directfs/)。`Systrap` 将 `5 B` `mov` 加 `2 B` `syscall`（共 `7 B`）原地替换为 `jmp *%gs:offset`，在官方 `getpid()` 基准中把延迟从 `ptrace` 的 `15,400 ns` 压至 `1,017 ns` [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)；但在非 Directfs 或共享挂载下走 Gofer 跨进程代理时，密集冷小文件打开仍会比原生容器慢一个量级 [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young)。
- **Firecracker 凭极简设备模型与按需快照克隆，将硬件虚机压进 `< 5 MiB` 底噪与 `< 125 ms` 冷启动**。Rust 编写的 Firecracker 砍掉 BIOS 与传统外设枚举，NSDI `2020` 论文实测单实例 VMM 内存底噪 `< 5 MB`（实测约 `3 MB`，现行规范为 `<= 5 MiB`），冷启动 `< 125 ms` [[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)。AI Coding Agent 沙箱（如 E2B [[15]](https://github.com/e2b-dev/E2B)）结合预热快照 `mmap(MAP_PRIVATE)` 按需映射与熵重播机制 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)，可省去冷引导耗时，并在第 4.2 节 `1,000` 并发沙箱算例中把整机占用压至 `128.98 GiB`，逼平 `runc` 的 `128.97 GiB`。
- **Kata Containers `3.x` 兼容多容器 Pod 与 GPU 直通，但漏开 `virtio-fs` DAX 或漏配 `PodOverhead` 会触发外层 OOM**。漏开 DAX（直映宿主页缓存、绕过客户机页缓存）会使客户机文件缓存退化为宿主不可回收匿名页 [[16]](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md) [[17]](https://virtio-fs.gitlab.io/)（如第 5.3 节示意场景中的 `820 MiB` 翻倍占用）；未在 `RuntimeClass` 中配置 `PodOverhead` 则会让父级 cgroup 提前强杀 VMM [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)。
- **集群应借 `RuntimeClass` 分级混跑，敏感多租户 GPU 负载需演进至 TDX + H100 CC 机密容器**。可信服务跑 `runc`，无 `/dev/kvm` 云主机跑 `gVisor`，瞬时代码沙箱跑 Firecracker 快照，多租户 GPU 推理/微调采用 `Kata 3.x + VFIO` 叠加 Intel TDX / AMD SEV-SNP 与 NVIDIA H100 CC 实现端到端加密 [[20]](https://confidentialcontainers.org/docs/overview/) [[21]](https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/)。

围绕四个核心维度：隔离与防护贯穿四层沙箱与硬件 TEE 边界；执行与调度量化 BPF JIT、`Systrap` 跳板与 `VM-Exit` 时延；地址与容量复算 VMM 底噪、快照 CoW 共享、`virtio-fs` DAX 与 `PodOverhead`；持久化与吞吐拆解 Gofer `LISAFS` 代理与 GPU 机密计算弹跳缓冲区损耗。EPT 与 VFIO 底层机制见 `SYS-07`、`SYS-08`。

![容器直通宿主 365 个系统调用，四层沙箱逐级收敛内核攻击面](assets/13-sandbox-microvm/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与关键组件 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · 共享内核四重加固 | 如何以 `< 1%` 损耗收敛边缘提权攻击面且不误伤业务？ | `41` 项 Capabilities、`seccomp-bpf`、Landlock、eBPF LSM | `capsh --print`、`grep Seccomp /proc/pid/status` |
| 第 2 章 · gVisor 用户态内核 | 无嵌套虚拟化的云主机如何隔离负载？为何编译慢？ | Sentry、Netstack、Directfs/Gofer、`Systrap` `7 B` 补丁 | `runsc --platform=systrap`、`runsc debug` |
| 第 3 章 · Firecracker 与 Kata | 微虚机怎样做到快速快照恢复与零双份页缓存？ | 极简设备模型、快照 `mmap`、`runtime-rs`、`virtio-fs` DAX | `kata-runtime check`、`pmap -x <vmm_pid>` |
| 第 4 章 · 选型对照与机密容器 | `1,000` 个沙箱占多少内存？GPU 如何防宿主窥探？ | `RuntimeClass`、`PodOverhead`、Intel TDX、H100 CC | `kubectl get runtimeclass`、`nvidia-smi conf-compute` |
| 第 5–6 章 · 故障复盘与 Runbook | 遇 Dirty Pipe、`clone3` `EPERM` 或虚机 OOM 如何止血？ | `CVE-2022-0847`、`ENOSYS` 契约、12 项核查清单 | `ausearch -m SECCOMP`、`strace -e clone3` |

## 第 1 章 · 共享内核攻击面与第一层纵深：Capabilities、`seccomp-bpf`、Landlock 与 eBPF LSM

在标准 `runc` 容器内执行 `syscall` 指令，CPU 会在数纳秒内切入宿主机唯一的 Ring 0 内核态。Namespace 仅隔离局部查找表，拦不住内核代码路径自身的内存破坏漏洞。

### 1.1 `365` 个系统调用攻击面与 `41` 项 Linux Capabilities 拆解

Linux `6.6` LTS 的 `arch/x86/entry/syscalls/syscall_64.tbl` 实际定义了 `365` 个 `x86_64`（`common`+`64`）系统调用。最大调用号为 `453`，其中 `335`～`423` 号段共 `89` 个编号留空以对齐 32 位架构，另含 `36` 个 `x32` 条目。常规微服务仅依赖 `40`～`70` 个核心调用，其余约 `300` 个入口指向复杂内核子系统。历年逃逸统计表明，高危提权 CVE 高度集中在边缘调用与新型异步子系统。Google `2023` 年 kCTF 悬赏复盘显示，在过去一年内仅 `io_uring` 一个子系统就占 Linux 内核漏洞利用提交的 `60%`，促使其在 ChromeOS 与 Android 应用中禁用 `io_uring`、在生产服务器禁用，并在 GKE AutoPilot 中评估默认禁用 [[4]](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)。此外，`nf_tables` 状态机漏洞（如 `CVE-2024-1086`）常借 User Namespace 内的 `CAP_NET_ADMIN` 提权，而 `userfaultfd` 则被普遍用于挂起内核缺页路径、人为拉长条件竞争窗口。

收敛攻击面的第一步是拆分 `root` 特权。至 Linux `5.9` 引入 `CAP_CHECKPOINT_RESTORE`（编号 `40`）后，Linux `6.x` 共定义 `41` 项 Capabilities（编号 `0`～`40`），以 `64` 位掩码存于 `task_struct->cred` 的五组集合 [[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)。其中 `CapEff` 是内核 `capable()` 的实际鉴权位，`CapPrm` 为可激活上限池，`CapInh` 与 `CapAmb` 允许 `uid 1000` 非特权进程跨 `execve` 仅保留单项 `CAP_NET_BIND_SERVICE` 绑定低端口。`CapBnd` 为边界封顶集，一旦剥离，即便容器内有 `SUID` 程序也无法重获该能力。

Docker 与 `containerd` 默认仅保留 `14` 项基础能力并剥离 `27` 项。线上最危险的反模式有二：一是开启 `privileged: true`（`--privileged`），将 `41` 位全开（`/proc/<pid>/status` 呈 `000001ffffffffff`）、透传宿主 `/dev` 块设备并关停 `seccomp` 与 AppArmor；二是滥授 `CAP_SYS_ADMIN`。它是内核中最重载的能力位，覆盖大量 `capable()` 特权分支，包括 `mount`、`swapon`、`setns`、`bpf` 与 `perf_event_open`，等同准 `root` 跳板 [[1]](https://man7.org/linux/man-pages/man7/capabilities.7.html)。遵循 Kubernetes Restricted PSS 标准，生产容器应声明 `drop: ["ALL"]` 与 `allowPrivilegeEscalation: false`（置位 `PR_SET_NO_NEW_PRIVS`）。

### 1.2 `seccomp-bpf` 过滤链、封禁 `44+` 个高危调用与 `50 ns` JIT 开销

剥离特权位后，非特权进程仍能触发免特权调用（如 `userfaultfd`、`io_uring_setup`、`keyctl`），需由 `seccomp-bpf`（Linux `3.5+`）在系统调用入口处拦截 [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html)。线程置位 `TIF_SECCOMP` 后，`do_syscall_64()` 在查 `sys_call_table` 前先进入 `__secure_computing()`，向 `task_struct->seccomp.filter` 链表上的 cBPF 程序传入 `64 B` 只读上下文：

```c
/* Linux 6.6: include/uapi/linux/seccomp.h */
struct seccomp_data {
    int   nr;                   /* 系统调用号（x86_64 与 ia32/arm64 编号不同） */
    __u32 arch;                 /* AUDIT_ARCH_X86_64，必验字段以防 int 0x80 错位绕过 */
    __u64 instruction_pointer;  /* 用户态 RIP 指令地址 */
    __u64 args[6];              /* 6 个寄存器数值或指针地址（禁止解引用用户态内存） */
};
```

内核会遍历链表上所有过滤器并取最严动作，优先级依次为 `KILL_PROCESS` > `KILL_THREAD` > `TRAP` > `ERRNO` > `USER_NOTIF` > `TRACE` > `LOG` > `ALLOW`，子进程追加规则无法放宽父进程限制 [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html)。Moby 与 `containerd` 的 `RuntimeDefault` 采用白名单机制，显式放行 `300+` 个常规调用，默认封禁 `44+` 个高危系统调用 [[3]](https://docs.docker.com/engine/security/seccomp/)。核心拦截项分为三类：内核与字节码注入类包括 `kexec_load`、`kexec_file_load`、`init_module`、`finit_module`、`delete_module`、`bpf`；竞争放大与高频漏洞类包括 `userfaultfd`、`io_uring_setup`、`io_uring_enter`、`io_uring_register`、`keyctl`、`add_key`、`request_key`、`perf_event_open`；宿主状态篡改类包括 `mount`、`umount2`、`pivot_root`、`swapon`、`clock_settime`、`acct`、`ioperm`、`iopl`、`open_by_handle_at`。

![seccomp-bpf 在分发前过滤调用，错返 EPERM 会阻断 glibc 降级](assets/13-sandbox-microvm/fig-02.svg)

开启 BPF JIT（`net.core.bpf_jit_enable = 1`）后，单次 `seccomp-bpf` 过滤仅耗时 `30`～`80 ns`（均值约 `50 ns`）。复算高并发网关损耗（示意）：单核每秒执行 `100,000` 次系统调用，每秒过滤开销仅为 $`100,000 \times 50\text{ ns} = 5\text{ ms}`$，仅占单核 CPU 的 `0.5%`。但如上图右侧所示，当新镜像 `glibc` 尝试调用 `clone3`（调用号 `435`）而旧节点白名单未收录时，若默认返回 `EPERM`（错误码 `1`）会直接导致 `pthread_create` 崩溃；需借助 OCI Runtime Spec PR `#1087` 引入的可选字段 `defaultErrnoRet`（未指定时规范默认仍为 `EPERM`）[[5]](https://github.com/opencontainers/runtime-spec/pull/1087) 或单条规则的 `errnoRet`，将 `clone3` 或未知调用返回码设为 `ENOSYS`（错误码 `38`），以触发 `glibc` 平滑降级至 `clone`（调用号 `56`）。Kubernetes `1.27+` 已将 `SeccompDefault` 推至 GA，建议节点级全局启用。

### 1.3 AppArmor / SELinux 与 Linux `5.13+` Landlock 无特权自沙箱

`seccomp` 无法判断打开的具体路径，文件与网络对象级访问控制由 LSM 承担：Ubuntu 默认用 AppArmor `container-default` 禁写 `/proc/sys/` 与 `/sys/firmware/`；RHEL / Fedora CoreOS 用 SELinux `svirt_lxc_net_t` 配合随机 MCS 类别标签（如 `s0:c123,c456`）阻断跨容器文件访问。但二者均依赖宿主机 `root` 预置静态策略。

Linux `5.13` 引入、经 `6.7`（ABI v4 网络 TCP `bind`/`connect` 控制）演进的 Landlock LSM 允许容器内无特权进程（置位 `PR_SET_NO_NEW_PRIVS` 后）在初始化完成后动态自缚手脚，最多叠加 `16` 层规则集 [[6]](https://docs.kernel.org/userspace-api/landlock.html)：

```c
/* Linux 6.7+ Landlock：无特权进程锁定只读库目录与网络端口 */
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

为何 `seccomp-bpf` 不能读取 `openat` 参数里的文件名指针？因为刚进系统调用时字符串仍在用户态内存中，过滤器检查完 `/tmp/ok` 放行后，攻击者的并发线程可在内核执行 `getname_flags()` 前的百纳秒窗口内原地篡改为 `/etc/shadow`。这会形成经典的 TOCTOU（Time-of-Check to Time-of-Use）双重取指竞争 [[2]](https://docs.kernel.org/userspace-api/seccomp_filter.html) [[7]](https://docs.kernel.org/bpf/prog_lsm.html)。

Linux `5.7+` 的 eBPF LSM 将拦截点下沉至参数已拷入内核结构体（`struct file *`、`struct linux_binprm *`）之后的 `200+` 个 `security_*` 钩子上 [[7]](https://docs.kernel.org/bpf/prog_lsm.html)。借助 Cilium Tetragon（或 Aqua Tracee），SRE 可下发 `TracingPolicy` 实时监控非宿主根空间进程。策略既可通过 `spec.lsmhooks` 挂载 eBPF LSM 钩子，也可如下例经 `spec.kprobes` 挂载在 `security_file_permission` 上，一旦触碰 `/proc/sys/kernel/core_pattern` 等逃逸跳板便在内核态投递 `SIGKILL` 同步阻断 [[8]](https://tetragon.io/docs/concepts/enforcement/)：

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

即便配齐上述四层加固，白名单内放行的常规调用（如 `pipe2`、`splice`、`mmap`）一旦出现零日漏洞仍可能危及宿主机。要切断内核共享，必须引入用户态应用内核（gVisor）或轻量级硬件微虚机（Firecracker / Kata）。

## 第 2 章 · 用户态内核拦截路线：Google gVisor（`runsc`）架构与性能边界

gVisor（OCI 运行时 `runsc`）的核心思路是：用具备内存安全与边界检查的 Go 语言在用户态重写一层「应用内核」，当场消化不可信容器的系统调用，避免其直触宿主机 Ring 0 代码 [[9]](https://gvisor.dev/docs/architecture_guide/intro/)。

### 2.1 Sentry 应用内核、Netstack 与 Gofer `LISAFS` 隔离模型

`containerd-shim-runsc-v1` 为每个沙箱拉起两个权限严苛分离的用户态进程 [[9]](https://gvisor.dev/docs/architecture_guide/intro/)：

![gVisor 用 Sentry 拦截系统调用，借 Gofer 隔离宿主文件访问](assets/13-sandbox-microvm/fig-03.svg)

1. **Sentry 与 Netstack**：Sentry 在用户态实现了 `270+` 个 Linux 系统调用，`amd64` 兼容表为 `295/385` 个完整或部分实现，涵盖进程表、虚拟内存管理、信号及纯 Go 编写的用户态 TCP/IP 协议栈 Netstack。应用收发网络包在 Sentry 堆内完成协议解析，宿主机仅见 `AF_PACKET` 原始以太网帧；即便畸形报文触发解析缺陷，也只会引发单沙箱 Go `panic` 退出。同时，Sentry 启动后用宿主机 `seccomp-bpf` 缩减宿主系统调用面 [[9]](https://gvisor.dev/docs/architecture_guide/intro/)。传统纯 Gofer 模式下禁用 `openat` 等文件打开调用，而 `2023` 年起默认启用的 Directfs 模式会在 `O_NOFOLLOW`、无 procfs 与无宿主目录 FD 等约束下放行受限 `openat(2)`，以换取本地文件系统性能 [[11]](https://gvisor.dev/blog/2023/06/27/directfs/)。
2. **Gofer 文件代理、`LISAFS` 与默认 Directfs**：传统 Gofer 模式下，容器访问镜像或卷文件时，Sentry 通过 `AF_UNIX` 经 `LISAFS` 协议向独立 Gofer 代理进程发起请求，再由 Gofer 经 `SCM_RIGHTS` 传回宿主文件描述符。`2023` 年起 `runsc` 默认启用 Directfs [[11]](https://gvisor.dev/blog/2023/06/27/directfs/)：Gofer 仅在独立 mount namespace 中准备挂载点并通过 `SCM_RIGHTS` 传递挂载点 FD，后续常规文件操作由 Sentry 直接调用相对 FD 的 `openat`/`fstatat` 完成。这省去了逐次 Gofer RPC 往返，仅在禁用 Directfs 或特殊挂载路径下仍走 Gofer 代理。

### 2.2 三代平台拦截后端：`ptrace` → `KVM` → `Systrap`（`7 B` 跳转补丁）

未修改的容器二进制执行 `syscall` 时如何被劫持进 Sentry？gVisor 的 Platform 抽象经历了三代演进 [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young) [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)：

![Systrap 用 7 B 跳转补丁省掉陷入开销，getpid 压至 1,017 ns](assets/13-sandbox-microvm/fig-04.svg)

1. **初代 `ptrace` 平台**：借 `PTRACE_SYSEMU` 跟踪线程，单次调用需陷入宿主内核并经历跨进程上下文切换；gVisor 官方 `getpid()` 基准（GCE `n2-standard-4`）测得 `ptrace` 平均耗时 `15,400 ns`（原生 Linux 为 `239 ns`）[[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)。USENIX HotCloud `2019` 论文测得 `ptrace` 下 `gettimeofday` 延迟为 `9.23–51.1 μs`，较原生 `0.22 μs` 退化 `42–232` 倍 [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young)。
2. **二代 `KVM` 平台**：将 Sentry 放入虚机 Guest Ring 0、应用放入 Guest Ring 3，利用环级切入省掉宿主进程切换。HotCloud `2019` 测得仅由 Sentry 处理的 `gettimeofday` 降至 `0.63 μs`，而涉及宿主调用时升至 `5.96 μs` [[10]](https://www.usenix.org/conference/hotcloud19/presentation/young)。但 Sentry 调宿主接口会触发 `VM-Exit`，且强依赖 `/dev/kvm`，无法在默认关闭嵌套虚拟化的普通公有云虚拟机上运行。
3. **三代 `Systrap` 平台（`2023` 年起默认主力）**：不再依赖 `/dev/kvm` [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)。应用首次执行 `x86_64` 常见的 `mov sysno, %eax; syscall`（`5 B` + `2 B` = `7 B`）指令序列时，由 `seccomp` 触发 `1` 次 `SIGSYS` 信号；信号处理函数识别该模式后通知 Sentry 将这 `7 B` 原地热替换为一条 `jmp *%gs:offset` 间接跳转指令（系统调用号编码在 `offset` 中），直跳用户态跳板代码。后续调用在用户态经共享内存交接给 Sentry，省去 `seccomp` 与信号栈开销；官方 `getpid()` 基准将其从 `ptrace` 的 `15,400 ns` 压至未优化时的 `2,376 ns`、热替换优化后的 `1,017 ns`，较 `ptrace` 快约 `15` 倍 [[12]](https://gvisor.dev/blog/2023/04/28/systrap-release/)。

### 2.3 性能边界复算：为何纯计算近原生，而 `50,000` 次冷文件打开慢 `14` 倍？

纯 CPU 计算与大块内存流式读写不经过拦截器，损耗 `< 5%`；但 `npm install`、`go build` 或大型 Python 包冷导入会触发大量首次冷文件元数据请求。复算访问 `50,000` 个（`5 万`个）未缓存小文件的 `openat + fstat + close` 耗时（示意）：

- **原生 `runc`（宿主热页缓存）**：单组约 `2.5 μs`，合计 $`50,000 \times 2.5\text{ }\mu\text{s} = 125\text{ ms}`$。
- **gVisor `runsc` 冷打开（或开启 `--file-access=shared` 共享卷）**：每次未命中 Sentry 缓存均需跨 `AF_UNIX` 经 `LISAFS` 往返 Gofer 调宿主 VFS。单组耗时升至约 `35 μs`（`35 us`），合计 $`50,000 \times 35\text{ }\mu\text{s} = 1,750\text{ ms}`$，比原生慢 `14` 倍。

生产调优原则：将构建与解压目录挂为 `emptyDir: { medium: Memory }`（走 Sentry 内部纯内存 `tmpfs`，零 Gofer RPC）；根镜像保持 `--file-access=exclusive` + `--overlay2=root:self`；若业务强依赖 `io_uring` 或 `100%` 完整内核 ABI，直接选用硬件微虚机。

## 第 3 章 · 轻量级硬件虚拟化沙箱：Firecracker 微虚机与 Kata Containers `3.x`

面对多租户 Serverless 与大模型生成代码执行场景，更强的隔离防线是用硬件虚拟化（VT-x/AMD-V + EPT）将每个租户放入独立 Guest Linux 内核，同时把 VMM 裁剪到容器级体量。

### 3.1 AWS Firecracker：极简设备模型、`< 125 ms` 冷启动与快照克隆

传统 QEMU 累积了超 `140 万`行 C 代码，模拟 BIOS/UEFI、PCI 总线、软驱与显卡等繁杂外设，不仅冷启动需 `1`～`3 s`、单实例底噪 `30`～`130 MiB`，模拟层更曾爆出 Venom（`CVE-2015-3456`）逃逸漏洞。AWS 在 USENIX NSDI `2020` 发布的 Firecracker（支撑 Lambda 与 Fargate）用约 `50,000` 行 Rust 代码重写了专用 KVM VMM [[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)：

1. **零固件直引与极简设备模型**：砍掉 BIOS 与传统外设枚举，直接加载精简 `vmlinux`。NSDI `2020` 论文阶段仅模拟 `4` 类设备，即 `virtio-net`、`virtio-block`、串口与部分 `i8042` 键盘控制器，后续版本增至 `6` 类（新增 `virtio-vsock` 与 `virtio-balloon`），并内建网络与磁盘令牌桶限速器。生产中由伴生 `jailer` 先行完成 `chroot`、独立 Namespace、cgroups 限额、非特权 `uid` 降权与严格的 `seccomp-bpf` 约束，NSDI `2020` 论文阶段白名单为 `24` 个系统调用与 `30` 个 `ioctl` [[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)。
2. **NSDI `2020` 核心实测数据**：单微虚机 VMM 内存底噪 `< 5 MB`（图 7 实测约 `3 MB`，现行规范为 `<= 5 MiB`，单裸金属机可并发数千台），冷启动至应用代码 `< 125 ms`（生产内核与用户态低至 `150 ms`）[[13]](https://www.usenix.org/conference/nsdi20/presentation/agache)。

![Firecracker 冷启动小于 125 ms，快照按需映射省去内核冷引导](assets/13-sandbox-microvm/fig-05.svg)

在 AI Coding Agent 代码沙箱（如 E2B [[15]](https://github.com/e2b-dev/E2B)）中，冷启动后再 `import pandas, numpy` 仍需 `600`～`800 ms`。如上图所示，Firecracker 预热快照克隆先把导完库的待命虚机冻结导出设备状态与内存文件 `mem.bin`；新会话到达时，新 VMM 以 `mmap(..., MAP_PRIVATE)` 按需映射宿主 Page Cache 中的 `mem.bin`（远端存储可配 `userfaultfd` 懒加载），无需重跑内核与解释器冷引导即可按需缺页恢复 vCPU 执行，且多台克隆实例通过宿主机写时复制（CoW）共享只读内存页。实际端到端恢复耗时取决于内存规模与存储后端，以 E2B 文档为例，挂起沙箱恢复约为秒级 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md) [[15]](https://github.com/e2b-dev/E2B)。克隆时须注意熵安全约束：同一快照恢复的虚机初始 CSPRNG 状态完全一致，Firecracker 默认启用 `VMGenID`（ACPI 架构自 Linux `5.18+`、ARM 自 `6.10+` 支持）以在恢复后触发客户机内核重播种 CSPRNG；但文档同时提醒，vCPU 恢复与内核处理通知间存在竞态窗口，且 `VMGenID` 无法自动刷新用户态应用自行维护的随机池，应用侧仍需主动重播种 [[14]](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)。

### 3.2 Kata Containers `3.x`：`runtime-rs` 与 `virtio-fs` DAX 根除双份页缓存

Firecracker 不支持宿主目录共享（`virtio-fs`）与 PCIe/VFIO GPU 直通。对接标准 Kubernetes 多容器 Pod 与异构设备的主力方案是 Kata Containers `3.x`（`1` 个 Pod = `1` 台微虚机）[[16]](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md)。宿主机由 `containerd-shim-kata-v2` 对接 CRI，自 `3.0` 起新增 Rust `runtime-rs` 与内置 Dragonball VMM，亦可切换 Cloud Hypervisor 或 QEMU [[18]](https://github.com/cloud-hypervisor/cloud-hypervisor)，经 `AF_VSOCK` 驱动虚机内的 `kata-agent` 管理业务与 Sidecar 容器。

Kata 将宿主机 OverlayFS 根镜像共享给客户机依赖 `virtio-fs`，此处存在微虚机常见的双份页缓存（Double Page Cache）问题 [[17]](https://virtio-fs.gitlab.io/)：

![Kata 借 virtio-fs DAX 直映宿主页缓存，消除 820 MiB 双份缓存](assets/13-sandbox-microvm/fig-06.svg)

- **漏开 DAX 时的翻倍占用**：当微虚机内 `RSS` 为 `1,150 MiB` 的容器读取 `820 MiB` 依赖库与样本时，宿主 `virtiofsd` 产生 `820 MiB` Host Page Cache；数据拷入虚机后，Guest 内核又分配 `820 MiB` Guest Page Cache。客户机缓存对宿主机而言属于 VMM 进程的不可回收匿名页，无法被宿主内存回收器释放，容易撑爆父级 cgroup。
- **开启 `virtio-fs` DAX 窗口直映**：配置 `virtio_fs_cache_size = 1024`（`1 GiB` DAX 窗口；Kata 默认值为 `0`，即关闭）后，内核 FUSE DAX 经 `FUSE_SETUPMAPPING` 按 `2 MiB` 切片将宿主机 Page Cache 映射进客户机地址空间（`virtiofs` 主页仍将 DAX 标注为实验特性）[[17]](https://virtio-fs.gitlab.io/)。客户机读写文件原地直达宿主单份 `820 MiB` 页缓存，消除客户机重复缓存并支持同节点多台微虚机跨实例共享基础镜像物理页。

## 第 4 章 · 多租户沙箱选型对照、节点容量复算与 GPU 机密容器演进

生产集群无需全量承担虚拟化损耗，标准做法是通过 Kubernetes `RuntimeClass` 按信任等级在同一集群内分级混跑 [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)。

### 4.1 Kubernetes `RuntimeClass` 分流与 `PodOverhead` 外层配额保护

运维在节点 `/etc/containerd/config.toml` 注册多套运行时插件表后，业务 Pod 只需指定 `spec.runtimeClassName` 即可分流。微虚机上线最关键的配置是声明 `overhead.podFixed`（PodOverhead） [[19]](https://kubernetes.io/docs/concepts/containers/runtime-class/)：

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

在 `cgroups v2` 树下，`kubelet` 将业务容器与宿主机 `shim`、VMM、`virtiofsd` 统一放进父级 `pod<uid>.slice`。若漏配 `podFixed`，父级 `memory.max` 严格等于容器 `limits.memory`，业务刚吃满配额就会把外层 VMM 一起拖入宿主 OOM。声明 `256Mi`（`256 MiB`）后，调度器扣减资源与 `kubelet` 设置父级 `memory.max` 时均会自动加上这 `256 MiB` 基础设施余量。

### 4.2 `256 GiB` 节点并发运行 `1,000` 个沙箱的整机内存复算

给定单台宿主机物理内存上限 `256 GiB`，并发运行 `1,000` 个沙箱实例；单实例私有工作集为 `128 MiB`，且均加载一份 `64 MiB` 的公共只读标准库（示意复算）：

1. **`runc + seccomp`**：单实例 `shim` 底噪 `~4 MiB`（取 `4 MiB`），公共库经宿主页缓存全局仅存 `1` 份：
   $$M_{\text{runc}} = 64\text{ MiB} + 1,000 \times (128 + 4)\text{ MiB} = 132,064\text{ MiB} \approx 128.97\text{ GiB}$$
2. **Firecracker 快照克隆（`MAP_PRIVATE` CoW）**：母本含 `16 MiB` 极简内核与 `64 MiB` 公共库（共 `80 MiB` 单份共享），单实例 VMM 底噪 `< 5 MiB`（取 `4 MiB`）加 `128 MiB` 业务脏页：
   $$M_{\text{fc-snap}} = 80\text{ MiB} + 1,000 \times (128 + 4)\text{ MiB} = 132,080\text{ MiB} \approx 128.98\text{ GiB}$$
3. **gVisor `Systrap`**：Sentry + Gofer 底噪约 `~24 MiB`（取 `24 MiB`），只读镜像复用宿主页缓存：
   $$M_{\text{gvisor}} = 64\text{ MiB} + 1,000 \times (128 + 24)\text{ MiB} = 152,064\text{ MiB} \approx 148.50\text{ GiB}\ (148.5\text{ GiB})$$
4. **Kata `3.x`（开启 vs 漏开 DAX）**：单 Pod 微虚机固定底噪约 `~140 MiB`（取 `140 MiB`）。开启 DAX 时总占用为 $`64 + 1,000 \times (128 + 140) = 268,064\text{ MiB} \approx 261.78\text{ GiB}`$，略超 `256 GiB` 上限（同节点安全并发需压至约 `850` 个）；若漏开 DAX，每个虚机额外复制 `64 MiB` Guest Page Cache，总占用升至 $`268,064 + 1,000 \times 64 = 332,064\text{ MiB} \approx 324.28\text{ GiB}`$，直接触发整机 OOM。

![1,000 个并发沙箱下，快照共享内存把整机占用压在 128.98 GiB](assets/13-sandbox-microvm/fig-07.svg)

### 4.3 四类沙箱选型决策对照与 GPU 机密容器（CoCo）演进

综合隔离边界、典型冷启动量级、单实例底噪、密集冷文件打开表现（示意算例）、系统调用兼容性（宿主全集禁约 `44` 个高危调用 vs `270+` 调用）与 GPU 支持，四类方案的冷启动量级分别为 `runc` 数十毫秒、gVisor 百毫秒级、Firecracker 冷启 `< 125 ms` 及快照按需恢复、Kata 数百毫秒，选型对照如下：

![快照微虚机兼顾强隔离与快速恢复，K8s 机密 GPU 容器首选 Kata + CoCo](assets/13-sandbox-microvm/fig-08.svg)

在多租户 AI 推理与微调场景中，`runc` 仅挂载宿主 `/dev/nvidia*` 共享 `nvidia.ko` 驱动；gVisor 虽提供实验性 `nvproxy` 转发部分 CUDA `ioctl`，仍无法隔离内核驱动漏洞或防宿主机 `root` 窥探权重。Kata Containers `3.x` + CNCF Confidential Containers（CoCo）给出了硬件级零信任方案 [[20]](https://confidentialcontainers.org/docs/overview/) [[21]](https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/)：CPU 内存由 Intel TDX 或 AMD SEV-SNP 按虚机密钥实时硬件加密；GPU 通过 IOMMU + VFIO 将开启机密计算模式的 NVIDIA H100（`H100 CC`）直通进 Kata 虚机，经 SPDM 会话与硬件远程证明协商临时会话密钥，跨 PCIe 总线传输的数据与命令经加密弹跳缓冲区（Bounce Buffer）密文搬运 [[21]](https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/)。据 NVIDIA 官方博客披露，受 CPU 侧加解密限制，CPU-GPU 互联带宽约受限于 `4 GB/s`，但 GPU 原始算力与 HBM 显存带宽与非机密模式持平，因此计算常驻显存的大模型推理受跨总线带宽影响较小 [[21]](https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/)。

## 第 5 章 · 安全逃逸与排障复盘

### 5.1 【公开事故】Dirty Pipe（`CVE-2022-0847`）只读文件页缓存覆写与容器逃逸风险

- **现象与影响**：`2022` 年 `3` 月 Max Kellermann 披露了 Linux `5.8`～`5.16.10` 内核漏洞 Dirty Pipe（`CVE-2022-0847`）。该漏洞最初源于 CM4all 生产日志服务器文件损坏，在 `3` 个月内有 `37` 份压缩访问日志被无写权限的 ZIP 服务静默覆写尾部 `8` 字节，作者随后给出可覆写任意可读只读文件（如 `/root/.ssh/authorized_keys`）页缓存的 PoC [[22]](https://dirtypipe.cm4all.com/)。按共享宿主机内核的容器场景推演（示意）：即便 `runc` 容器以非特权 `uid 1000` 运行，并剥离全部 `41` 项 Capabilities、开启 `RuntimeDefault` seccomp、设 `readOnlyRootFilesystem: true`，仍可借该漏洞覆写宿主机共享的只读文件页缓存。例如覆写镜像层内的可读二进制，就会影响同节点共享该文件的进程。

![Dirty Pipe 借残留合并标志绕过只读校验，直接覆写宿主共享页缓存](assets/13-sandbox-microvm/fig-09.svg)

- **根因与防线对比**：进程先写满再读空匿名管道，使 `struct pipe_buffer` 槽位残留 `PIPE_BUF_FLAG_CAN_MERGE`（`0x10`）合并标志；随后调用 `splice()` 将只读文件的 `4 KiB` 宿主机共享 Page Cache 零拷贝挂入该槽位时，内核漏掉了 `buf->flags = 0` 清零 [[22]](https://dirtypipe.cm4all.com/)。紧接着调 `write()` 写管道，内核误判可合并，绕过 VFS 只读校验与 OverlayFS Copy-up 原地改写宿主页缓存。由于 `pipe2`/`splice`/`write` 均属 `seccomp` 必放行的常规调用，共享内核防线被直接穿透；而 gVisor（管道在用户态 Go 内存中实现）与 Firecracker / Kata（独立客户机内核隔离宿主机 `pipe_buffer`）天然免疫。修复需升级宿主内核至 `5.16.11` / `5.15.25` / `5.10.102+`。

### 5.2 【厂商公告】Docker `20.10.10`（`moby#42680`）：旧版 `seccomp` 对 `clone3` 返回 `EPERM` 阻断 `glibc 2.34+` 回退

- **公开事件现场**：`2021` 年 `7` 月 `27` 日，开发者在 `moby/moby#42680` 报告在 Fedora `34` 宿主机运行 `registry.fedoraproject.org/fedora:rawhide`（搭载最新 `glibc 2.34`）容器时，常规进程无法派生线程，例如执行 `curl google.com` 直接报错 `curl: (6) getaddrinfo() thread failed to start` [[23]](https://github.com/moby/moby/issues/42680)。追踪容器内 `curl` 系统调用捕获到核心现场：

```text
clone3({flags=CLONE_VM|CLONE_FS|CLONE_FILES|CLONE_SIGHAND|CLONE_THREAD|...}, 88) = -1 EPERM (Operation not permitted)
```

- **根因与官方修复**：`glibc 2.34+` 创建线程时优先调用 Linux `5.3+` 引入的 `clone3` 系统调用；按向前兼容契约，若旧内核或沙箱不支持该调用并按规返回 `ENOSYS`，`glibc` 会自动无缝降级回退至传统 `clone`。但旧版 Docker 默认 `seccomp` 策略（`20.10.9` 及之前）未覆盖 `clone3` 且默认拒绝动作返回 `EPERM`，`glibc` 将 `EPERM` 视为显式权限封禁而放弃回退，导致基于新版 Fedora / Ubuntu `21.10+` 镜像的容器成批崩溃 [[23]](https://github.com/moby/moby/issues/42680)。`2021` 年 `10` 月 `25` 日发布的 Docker Engine `20.10.10`（合入 `moby/moby#42836`）在默认 `seccomp` 策略中补齐对 `clone3` 的兼容支持（对非特权容器显式返回 `ENOSYS` 以触发回退）[[24]](https://docs.docker.com/engine/release-notes/20.10/)；OCI 规范随后经 PR `#1087` 引入可选字段 `defaultErrnoRet`（未显式配置时默认仍为 `EPERM`）[[5]](https://github.com/opencontainers/runtime-spec/pull/1087)。生产升级基础镜像至 `glibc 2.34+` 前须先核验宿主机 Docker `>= 20.10.10` / `containerd >= 1.6` / `runc >= 1.1`，过渡期使用补齐 `clone3` 的 `Localhost` profile，切勿图省事退回 `Unconfined`。

### 5.3 【示意】Kata 漏配 `PodOverhead` 叠合漏开 DAX 引发外层 cgroup 强杀 VMM

- **线上现象**：某评测平台将不可信 Pod 迁至 `RuntimeClass: kata-clh`（`limits.memory = 2,048 MiB`），加载 `820 MiB` 样本库时频繁报 `OOMKilled` 与 `dial vsock: connection reset`，但容器内业务峰值 `RSS` 仅 `1,150 MiB`。
- **根因与修复**：宿主机 `dmesg` 显示被杀者为 `cloud-hypervisor` VMM 进程。一是 `RuntimeClass` 漏配 `PodOverhead`，父级 cgroup 上限锁在 `2,048 MiB`，而 VMM、`virtiofsd` 与 Guest 内核已占 `180 MiB` 底噪；二是 `virtio_fs_cache_size = 0` 漏开 DAX，客户机分配的 `820 MiB` Guest Page Cache 在宿主机视角计入 VMM 不可回收匿名页，令父级 cgroup 冲至 $`1,150 + 820 + 180 = 2,150\text{ MiB} > 2,048\text{ MiB}`$ 触发强杀。补齐 `overhead.podFixed.memory: "256Mi"` 并开启 `1,024 MiB` DAX 窗口后，父级峰值回落至 `1,480 MiB`，故障归零。

## 第 6 章 · Runbook：多租户容器加固、RuntimeClass 沙箱选型与故障排障清单

- [ ] **1. 审计容器 `41` 项 Capabilities 掩码**：容器内执行 `capsh --print` 或宿主机执行 `grep -E '^Cap(Eff|Bnd)' /proc/<pid>/status` 配合 `capsh --decode=<hex>`；阈值：禁现 `000001ffffffffff` 全开掩码及 `cap_sys_admin`（非 `root` 容器应为全 `0`）；动作：配置 `capabilities.drop: ["ALL"]`，仅按需补单项 `NET_BIND_SERVICE`。
- [ ] **2. 核验 `seccomp-bpf` 与 `NoNewPrivs` 状态**：执行 `grep -E '^(NoNewPrivs|Seccomp|Seccomp_filters):' /proc/<pid>/status`；阈值：必须满足 `NoNewPrivs: 1`、`Seccomp: 2` 且 `Seccomp_filters >= 1`；动作：开启 `kubelet` `SeccompDefault` 并声明 `seccompProfile.type: RuntimeDefault`。
- [ ] **3. 排查 `seccomp` 错返 `EPERM` 引发的崩溃**：执行 `ausearch -m SECCOMP -ts recent` 或 `strace -f -e trace=clone3,faccessat2 -p <pid>`；阈值：命中高号段调用（如 `435`、`439`）返回 `-1 EPERM`；动作：升级 `containerd >= 1.6` / `runc >= 1.1` 确保默认返回 `ENOSYS`（`38`），临时挂载 `Localhost` 白名单。
- [ ] **4. 巡检集群特权与宿主名字空间共享 Pod**：执行 `kubectl get pods -A -o json | jq '[.items[] | select(.spec.hostPID==true or .spec.containers[].securityContext.privileged==true)] | length'`；阈值：业务 Namespace 内计数必须 `= 0`；动作：为业务空间绑定 PSA `pod-security.kubernetes.io/enforce=restricted` 标签。
- [ ] **5. 核查宿主机 LSM 启用链与 Landlock 版本**：执行 `cat /sys/kernel/security/lsm` 与 `dmesg | grep -i landlock`；阈值：含 `landlock`、`apparmor`/`selinux`、`bpf` 且内核 `>= 5.13`（TCP 网络规则需 ABI `>= 4` 即内核 `>= 6.7`）；动作：在 GRUB 启动参数补齐 `lsm=...` 列表。
- [ ] **6. 验证 eBPF LSM 逃逸敏感路径同步阻断**：执行 `kubectl get tracingpolicies.cilium.io` 与 `tetra getevents -o compact`；阈值：非宿主根空间写 `/proc/sys/kernel/core_pattern` 未阻断事件 `= 0`；动作：下发挂载 `security_file_permission` 的 Tetragon `Sigkill` 策略。
- [ ] **7. 确认 gVisor `runsc` 启用 `Systrap` 后端**：检查 `ps -ef | grep runsc-sandbox`；阈值：禁用遗留 `--platform=ptrace`（官方基准 `getpid` `15.4 us`），无 `/dev/kvm` 节点应运行 `systrap`（官方基准优化后 `getpid` 约 `1,017 ns`）；动作：升级 `runsc` 并在 `config.toml` 设 `platform = "systrap"`。
- [ ] **8. 定界 gVisor 小文件 I/O 退化瓶颈**：执行 `runsc debug --profile-cpu=/tmp/cpu.pprof <cid>`；阈值：Gofer `LISAFS` 跨进程开销占比 `> 30%` 或 `50,000` 次冷打开 `> 500 ms`；动作：构建临时目录改挂 `emptyDir: { medium: Memory }`，根卷保持 `--file-access=exclusive`。
- [ ] **9. 体检微虚机节点硬件虚拟化就绪度**：执行 `kata-runtime check` 与 `ls -l /dev/kvm /dev/vhost-vsock`；阈值：CPU 含 `vmx`/`svm` 标志且设备可读写；动作：开启裸金属或云主机嵌套虚拟化并加载 `vhost_vsock` 模块。
- [ ] **10. 核查 Firecracker 底噪、Jailer 与快照熵安全**：执行 `ps -o pid,user,rss -C firecracker` 与 `grep Seccomp /proc/<fc_pid>/status`；阈值：非 `root` 运行、`Seccomp: 2`、空载 VMM `<= 5 MiB`、快照恢复后完成 `VMGenID` 内核重播种与应用侧熵刷新；动作：强制经 `jailer` 拉起并开启 `VMGenID` 设备重播种 `/dev/urandom`。
- [ ] **11. 对齐 `RuntimeClass` `PodOverhead` 与 Kata DAX 窗口**：执行 `kubectl get runtimeclass kata-clh -o yaml` 并比对宿主 `pod<uid>.slice/memory.current` 与容器 `RSS`；阈值：`podFixed.memory >= 160Mi`（推荐 `256Mi`），宿主 VMM 匿名页与容器 `RSS` 差值 `< 256 MiB`；动作：配置 `virtio_fs_cache_size = 1024` 启用 DAX 或设 `cache = "none"`。
- [ ] **12. 校验 GPU 微虚机 IOMMU 隔离与机密计算状态**：检查 `/sys/kernel/iommu_groups/*/devices` 并在虚机内跑 `nvidia-smi conf-compute -f`；阈值：直通 GPU 独占纯净 IOMMU Group，机密模式下 CC 状态为 `ON / Ready`；动作：开启宿主机 `iommu=pt` 与 PCIe ACS 隔离，经 CoCo 验证 TDX 与 H100 CC 远程证明。

## 延伸阅读

- [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](./05-syscall-lock-ebpf.md)：深入 `do_syscall_64` 入口、`futex` 队列与 eBPF 验证器机制。
- [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：拆解 GPU VFIO 直通依赖的 IOMMU DMA 重映射与分组隔离。
- [SYS-07｜硬件与虚拟化｜计算与内存虚拟化：KVM/QEMU、VM-Exit、EPT 双层页表与热迁移收敛](./07-kvm-qemu-memory.md)：补齐 KVM `VM-Exit` 开销及 `virtio-fs` DAX 背后的 EPT 二阶段页表。
- [SYS-08｜硬件与虚拟化｜I/O 虚拟化与裸金属：Virtio、vhost-user、SR-IOV/VFIO 与 DPU 卸载](./08-virtio-vfio-offload.md)：详解 `virtiofsd` 的 `vhost-user` 共享内存环与 VFIO 直通链路。
- [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：对照共享内核下 User Namespace、`idmapped mounts` 与 `CVE-2019-5736`。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流原理、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：理解父级 Pod cgroup `memory.max` 如何共同约束容器与 VMM 进程。
- [SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md)：串联 `containerd` CRI 分发 `runc`、`runsc` 与 `kata-v2` 的调用链。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：剖析 `PodOverhead` 如何参与 Kubelet 驱逐计算与 QoS 保障。
- [SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)：衔接多租户 GPU 集群下的 MIG 切分、DRA 调度与硬件自愈。

## 参考文献

[1] Linux man-pages Project. capabilities(7) — Overview of Linux Capabilities (2024) [https://man7.org/linux/man-pages/man7/capabilities.7.html](https://man7.org/linux/man-pages/man7/capabilities.7.html)

[2] Linux Kernel Organization. Seccomp BPF Documentation (2024) [https://docs.kernel.org/userspace-api/seccomp_filter.html](https://docs.kernel.org/userspace-api/seccomp_filter.html)

[3] Moby & Docker Documentation. Seccomp Security Profiles for Docker (2024) [https://docs.docker.com/engine/security/seccomp/](https://docs.docker.com/engine/security/seccomp/)

[4] Google Online Security Blog. Learnings from kCTF VRP's 42 Linux kernel exploits submissions (2023) [https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html](https://security.googleblog.com/2023/06/learnings-from-kctf-vrps-42-linux.html)

[5] Giuseppe Scrivano (Open Container Initiative). runtime-spec PR #1087: seccomp: allow to override default errno return code (2021) [https://github.com/opencontainers/runtime-spec/pull/1087](https://github.com/opencontainers/runtime-spec/pull/1087)

[6] Mickaël Salaün & Linux Kernel Organization. Landlock: Unprivileged Access Control (2024) [https://docs.kernel.org/userspace-api/landlock.html](https://docs.kernel.org/userspace-api/landlock.html)

[7] Linux Kernel Organization. LSM BPF Programs (eBPF LSM) (2024) [https://docs.kernel.org/bpf/prog_lsm.html](https://docs.kernel.org/bpf/prog_lsm.html)

[8] Cilium Project. Tetragon Runtime Enforcement Documentation (2024) [https://tetragon.io/docs/concepts/enforcement/](https://tetragon.io/docs/concepts/enforcement/)

[9] gVisor Project. Introduction to gVisor security (2024) [https://gvisor.dev/docs/architecture_guide/intro/](https://gvisor.dev/docs/architecture_guide/intro/)

[10] Ethan G. Young et al. The True Cost of Containing: A gVisor Case Study (USENIX HotCloud, 2019) [https://www.usenix.org/conference/hotcloud19/presentation/young](https://www.usenix.org/conference/hotcloud19/presentation/young)

[11] Google gVisor Blog. Faster filesystem access with Directfs (2023) [https://gvisor.dev/blog/2023/06/27/directfs/](https://gvisor.dev/blog/2023/06/27/directfs/)
[12] Konstantin Bogomolov (gVisor Blog). Releasing Systrap - A high-performance gVisor platform (2023) [https://gvisor.dev/blog/2023/04/28/systrap-release/](https://gvisor.dev/blog/2023/04/28/systrap-release/)

[13] Alexandru Agache et al. Firecracker: Lightweight Virtualization for Serverless Applications (USENIX NSDI, 2020) [https://www.usenix.org/conference/nsdi20/presentation/agache](https://www.usenix.org/conference/nsdi20/presentation/agache)

[14] Firecracker MicroVM Project. Entropy for Clones (2024) [https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)

[15] E2B Open Source. E2B Sandboxes — Firecracker MicroVM Infrastructure for AI Agents (2024) [https://github.com/e2b-dev/E2B](https://github.com/e2b-dev/E2B)

[16] Kata Containers Project. Kata Containers Architecture (2024) [https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md](https://github.com/kata-containers/kata-containers/blob/main/docs/design/architecture/README.md)

[17] virtiofs Project. virtiofs - shared file system for virtual machines (2024) [https://virtio-fs.gitlab.io/](https://virtio-fs.gitlab.io/)

[18] Cloud Hypervisor Project. Cloud Hypervisor — A Rust VMM for Modern Cloud Workloads (2024) [https://github.com/cloud-hypervisor/cloud-hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor)

[19] Kubernetes Documentation. Runtime Class (2024) [https://kubernetes.io/docs/concepts/containers/runtime-class/](https://kubernetes.io/docs/concepts/containers/runtime-class/)

[20] CNCF Confidential Containers Project. Confidential Containers Architecture Overview (2024) [https://confidentialcontainers.org/docs/overview/](https://confidentialcontainers.org/docs/overview/)

[21] NVIDIA Technical Blog. Confidential Computing on NVIDIA H100 GPUs for Secure and Trustworthy AI (2023) [https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/](https://developer.nvidia.com/blog/confidential-computing-on-h100-gpus-for-secure-and-trustworthy-ai/)

[22] Max Kellermann. The Dirty Pipe Vulnerability (CVE-2022-0847) (2022) [https://dirtypipe.cm4all.com/](https://dirtypipe.cm4all.com/)

[23] Daniel P. Berrangé et al. seccomp filter breaks latest glibc (in fedora rawhide) by blocking clone3 with EPERM (moby/moby#42680, July 27, 2021) [https://github.com/moby/moby/issues/42680](https://github.com/moby/moby/issues/42680)

[24] Docker Inc. Docker Engine 20.10.10 Release Notes — Add support for clone3 syscall in default seccomp policy (moby/moby#42836, October 25, 2021) [https://docs.docker.com/engine/release-notes/20.10/](https://docs.docker.com/engine/release-notes/20.10/)

---

上一篇：[SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG](./12-overlayfs-oci-cri.md) · [目录](./README.md) · 下一篇：[SYS-14｜集群与混部｜Kubernetes 调度与拓扑对齐：打分流水线、CPU/Topology Manager 与调度吞吐](./14-k8s-scheduler-numa.md)
