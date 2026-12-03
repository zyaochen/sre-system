# SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离

> **一句话**：把单机块设备放进 Kubernetes 集群后，存储故障的重灾区从物理坏盘上移到了控制编排与跨层状态耦合——`200 万` 小文件卷沿用默认递归改权会把容器启动卡死 `20 min`，宿主机意外断电会让 `ReadWriteOnce`（`RWO`）云盘因防脑裂禁拆而卡在 `Multi-Attach error` 逾 `8 min`（`480 s`），`8` 块本地 NVMe 组 `RAID0` 在换来 `56.0 GB/s` 读带宽的同时将阵列年损毁概率推至 `9.21%`，而用户态 FUSE 守护容器一旦被 OOM 杀掉，同机业务容器瞬间全量抛出 `Transport endpoint is not connected (ENOTCONN)` 且无法自愈。
>
> 🎯 **这篇文档解决什么问题**：线上云原生存储排障最典型的四类盲区是——见 Pod 卡 `ContainerCreating` 只反复删 Pod，分不清卡在云盘 `16–32` 槽位上限、`NodeStageVolume` 格式化还是 `fsGroup` 遍历百万 `inode`；见节点失联后主库跨机漂移失败，盲目强删 `VolumeAttachment` 酿成双写脑裂；见 ClickHouse 或 AI 缓存节点将多块本地 NVMe 组 `RAID0` 却漏做应用层多副本与 SMART 预警；见共享存储升级或内存超限后业务全挂，不了解 `/dev/fuse` 句柄移交与元数据 `stat` 风暴治理。本篇基于 CNCF CSI `v1.9`、Kubernetes `1.28+` 与 Linux `6.6` 存储栈，逐层拆解三阶段挂载状态机、本地盘与 `RAID0` 可靠性算术、块/文件/对象融合架构与多租户节点 I/O 双重护栏。
>
> 使用方式：第 1 章剖析 CSI 三阶段挂载、`fsGroupChangePolicy: OnRootMismatch`、`idmapped mounts` 及 Non-Graceful Node Shutdown 闭环；第 2 章对比 `emptyDir`（`tmpfs` vs 磁盘）与 TopoLVM，推导多盘 NVMe `RAID0` 带宽与年损毁率复利算术；第 3 章拆解块存储、CephFS 与 JuiceFS 元数据分离架构，锁定 FUSE 热升级与元数据缓存调优；第 4 章落地 XFS `prjquota` 硬配额与 `cgroups v2` `io.max` / `iocost` 限流；第 5 章复盘三起真实公开事故。线上应急可直接翻至第 6 章执行 12 条量化检查单。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **CSI 挂载横跨控制面附着、节点全局挂载与容器绑定三道关卡，百万小文件卷必须关闭无差别递归 `chown`**。云盘 `ControllerPublishVolume` 受单机最大挂载槽位数（常见 `16–32` 块）与云 API 令牌桶约束 [[1]](https://github.com/container-storage-interface/spec/blob/v1.9.0/spec.md) [[6]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/volume_limits.html)；阶段 `3` 若沿用默认 `fsGroup` 策略，Kubelet 每次挂载都会递归遍历改权，在 `200 万` 小文件卷上耗时达 `20 min`，配置 `fsGroupChangePolicy: OnRootMismatch` [[3]](https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/) 或 Linux `5.12+` `idmapped mounts` [[4]](https://docs.kernel.org/filesystems/idmappings.html) 可压至 `< 1 s`。
- **宿主机失联后 `RWO` 云盘禁拆是防双写脑裂的保命锁，加速恢复必须先验电再打 `out-of-service` 污点**。节点心跳中断 `40 s` 变 `NotReady` 后，即便健康节点卸载超时（`maxWaitForUnmountDuration`）为 `6 min`（`360 s`），控制面对失联节点的 `RWO` 卷也严禁自动强拆，导致新 Pod 卡 `Multi-Attach error` 逾 `480 s`（`8 min`）[[2]](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)。Kubernetes `1.28` GA 的 Non-Graceful Node Shutdown（`KEP-2268`）经 IPMI 确认物理断电后打上 `out-of-service` 污点，可将安全拆挂收敛至 `65 s` [[5]](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)。
- **`emptyDir: medium: Memory` 直接扣减容器内存配额，`8` 盘 NVMe `RAID0` 以 `9.21%` 年损毁率换取 `56.0 GB/s` 吞吐**。内存型 `emptyDir` 底层为 `tmpfs`，写入页全部计入容器 `memory.current`，超限立遭 `OOMKilled` [[7]](https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/)；单盘顺序读 `7.0 GB/s`、年化故障率（AFR）`1.2%` 的 NVMe 组 `8` 盘 `RAID0` 后聚合读带宽达 `56.0 GB/s`，但阵列年损毁率升至 $`1 - (1 - 0.012)^8 = 9.21\%`$（近每 `11` 台机器年崩 `1` 台阵列）[[10]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/schroeder)，须靠上层多副本与 SMART 预警兜底。
- **用户态 FUSE 文件系统的命门在 `/dev/fuse` 句柄保活与内核元数据缓存超时**。元数据与对象存储分离架构（如 JuiceFS）兼顾 `RWX` 共享与低成本弹性 [[15]](https://juicefs.com/docs/community/architecture/)，但只要守护容器因重启或 OOM 关闭最后一个 `/dev/fuse` 句柄，内核即对业务容器抛 `ENOTCONN` [[13]](https://www.usenix.org/conference/fast17/technical-sessions/presentation/vangoor) [[14]](https://docs.kernel.org/filesystems/fuse.html)；升级须经 Unix 域套接字 `SCM_RIGHTS` 热移交句柄 [[16]](https://juicefs.com/docs/csi/guide/upgrade/)，并设 `attr-timeout=60 s` 拦截高频 `stat`。
- **混部节点防写爆根盘与 I/O 连坐，须联用 XFS `prjquota` 硬配额与 `cgroups v2` `io.max` / `iocost`**。Kubelet 默认 `du` 轮询驱逐存在秒级滞后盲区；启用 XFS Project Quota 可在目录触及硬上限（如 `20 GiB`）瞬间同步返回 `-EDQUOT` [[17]](https://docs.kernel.org/filesystems/xfs/index.html) [[18]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1029-ephemeral-storage-quotas)，配合 `io.max` 护住云盘 `3,000 IOPS` 基线与 `iocost`（权重 `1000:50`）守住在线读 `p99` [[19]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[20]](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html)。

本文把全书四个核心维度落到集群存储栈：**执行与调度**追踪卷协调协程、FUSE 线程与块限流引发的 `ContainerCreating` 及 `D` 状态阻塞（见 [SYS-02](./02-process-scheduler.md)、[SYS-14](./14-k8s-scheduler-numa.md)）；**地址与容量**核算 `tmpfs` 内存侵占、VFS `dentry` 驻留与本地 LVM 空间切分（见 [SYS-03](./03-virtual-memory-oom.md)、[SYS-15](./15-kubelet-qos-eviction.md)）；**持久化与吞吐**量化 `RAID0` 带宽、物理与远端介质 `80 μs–10 ms` 延迟跨度及分块引擎吞吐（见 [SYS-04](./04-vfs-block-nvme.md)）；**隔离与护栏**构建第 `1` 层 CSI 防脑裂围栏与第 `3–4` 层 `prjquota` + `iocost` 混部防线（见 [SYS-11](./11-cgroups-v2-psi.md)、[SYS-16](./16-colocation-isolation.md)）。

![云原生存储横跨四层平面，挂载阻塞与 I/O 干扰分属不同关卡](assets/17-cloud-native-storage/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与原语 | 首选观测工具 |
|---|---|---|---|
| 第 1 章 · CSI 挂载与脑裂防护 | Pod 为何卡 `ContainerCreating` 或 `Multi-Attach`？ | 三阶段 RPC、`OnRootMismatch`、`out-of-service` | `kubectl get volumeattachment`、`describe pod` |
| 第 2 章 · 本地卷与 NVMe `RAID0` | `tmpfs` 为何触发 OOM？`8` 盘 `RAID0` 年损毁率多高？ | `emptyDir`、TopoLVM、`mdadm` 条带、AFR 复利 | `mdadm --detail`、`lvs`、`nvme smart-log` |
| 第 3 章 · 块、文件与 FUSE 架构 | FUSE 重启为何报 `ENOTCONN`？百万小文件为何慢？ | RBD/CephFS、JuiceFS、`SCM_RIGHTS`、`attr-timeout` | `mount`、`/sys/fs/fuse/connections` |
| 第 4 章 · 多租户配额与 I/O 隔离 | 如何秒级防写爆根盘并护住共享云盘 IOPS？ | XFS `prjquota`、cgroups v2 `io.max`、`blk-iocost` | `xfs_quota`、`io.stat`、`io.pressure` |
| 第 5–6 章 · 事故复盘与 Runbook | 线上挂载阻塞或存储报错如何 5 分钟止血？ | 三起公开事故复盘、12 条排障检查单 | `findmnt`、`dmesg`、`iostat -xz` |

---

## 第 1 章 · Kubernetes CSI 三阶段挂载全链路与经典卡死点

CNCF 容器存储接口（CSI，本文基于 `v1.9` 规范）通过标准 gRPC 协议将存储插件拆为两组进程：以 Deployment 运行的 **CSI Controller**（对接云存储 API 管理卷供给与宿主机挂卸）和以 DaemonSet 运行在每台工作节点的 **CSI Node**（经宿主机 Unix 域套接字对接 Kubelet 执行格式化与目录挂载）[[1]](https://github.com/container-storage-interface/spec/blob/v1.9.0/spec.md)。厘清持久卷从 `PVC` 声明到容器内可见的四步状态机，是定位一切挂载卡死的前提。

### 1.1 从动态供给到容器可见：CSI 生命周期四步拆解

当有状态 Pod 申请块存储云盘（如 AWS EBS、Ceph RBD）时，控制面与节点面依次走完供给与三阶段挂载 [[1]](https://github.com/container-storage-interface/spec/blob/v1.9.0/spec.md) [[2]](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)：

![CSI 经三阶段挂载进容器，百万文件递归改权会卡死 20 min](assets/17-cloud-native-storage/fig-02.svg)

1. **阶段 0 · 动态供给（`CreateVolume`）**：`external-provisioner` 监听未绑定 `PVC`，按 `StorageClass` 调用 `CreateVolume` 创建底层卷并生成 `PV`。生产环境强烈建议开启 `volumeBindingMode: WaitForFirstConsumer`（延迟绑定），等调度器选定目标节点后再于同可用区建卷，根治「卷在可用区 A、Pod 调度到可用区 B」的跨区死锁 [[8]](https://kubernetes.io/blog/2019/04/04/kubernetes-1-14-local-persistent-volumes-ga/)。
2. **阶段 1 · 控制面挂盘（`ControllerPublishVolume`）**：Pod 落定节点后，`AttachDetachController` 创建 `VolumeAttachment` 对象；`external-attacher` 捕获后调用云 API（如 `AttachVolume`）将块设备热插拔挂至目标宿主机（识别为 `/dev/nvme1n1`），并将 `VolumeAttachment.status.attached` 置为 `true` [[2]](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)。
3. **阶段 2 · 节点全局挂载（`NodeStageVolume`）**：宿主机 Kubelet `VolumeManager` 确认 `attached == true` 后调用 CSI Node 的 `NodeStageVolume`。CSI Node 在首次挂载裸盘时执行 `mkfs.xfs` 格式化，随后将该块设备唯一挂载至宿主机全局暂存路径：
   `/var/lib/kubelet/plugins/kubernetes.io/csi/<driver>/<vol-hash>/globalmount`
4. **阶段 3 · 容器绑定与改权（`NodePublishVolume`）**：CSI Node 执行 `mount --bind` 将 `globalmount` 绑定到当前 Pod 专属路径 `/var/lib/kubelet/pods/<UID>/volumes/kubernetes.io~csi/<PV>/mount`；随后 Kubelet 按 `securityContext` 执行 SELinux 标签或 `fsGroup` 权限变更，最终交由 `containerd` / `runc`（见 [SYS-12](./12-overlayfs-oci-cri.md)）映射进容器命名空间。

### 1.2 控制面卡死点：单机 `16–32` 盘物理槽位上限与云 API 限流

批量扩容或节点排空迁移时，阶段 `1`（`ControllerPublishVolume`）极易出现成片阻塞。此时 `kubectl get pod` 仅显示 `ContainerCreating`，核查 `VolumeAttachment` 才能抓到真实报错：

```bash
$ kubectl get volumeattachment | grep -E 'NAME|false'
NAME                       ATTACHER          PV                 NODE          ATTACHED   AGE
csi-8f4d2b1c9a3e7f01...    ebs.csi.aws.com   pvc-4a19c820-...   node-az1-07   false      14m

$ kubectl describe volumeattachment csi-8f4d2b1c9a3e7f01... | tail -n 5
  Attached:  false
  Attach Error:
    Message: rpc error: code = ResourceExhausted desc = AttachmentLimitExceeded: Volume limit '28' reached
```

背后是两道硬约束：

- **Hypervisor PCIe 槽位硬上限（`16–32` 块）**：每块挂载云盘占用一个虚拟 PCIe Virtio-blk 或 NVMe 控制器槽位（见 [SYS-08](./08-virtio-vfio-offload.md)）。以 AWS Nitro 通用实例为例，整机共享 `28` 个 PCIe 槽位，扣除弹性网卡（ENI）与系统盘后，单机可挂云盘上限普遍落在 **`16–32` 块** [[6]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/volume_limits.html)。CSI Node 通过 `NodeGetInfo` 上报 `max_volumes_per_node` 写入 `CSINode` 供调度器过滤；一旦运维在宿主机侧私自手工挂载了调试盘或额外动态网卡挤占槽位，调度器记录额度与底层真实剩余槽位失步，Pod 调度落机后便永久卡死。
- **云厂商写 API 令牌桶限流（`RequestLimitExceeded`）**：单一租户同地域 `AttachVolume` / `DetachVolume` 配额通常仅每秒数十次 [[6]](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/volume_limits.html)。百余个有状态 Pod 同时重建会瞬间打空令牌桶并触发指数退避，将单次重试间隔拉长至 `5–10 min`。大集群须收敛 `external-attacher` 并发协程与客户端 QPS。

### 1.3 节点面卡死点：百万小文件 `fsGroup` 递归改权耗时 `20 min` 与 `idmapped mounts`

当 `VolumeAttachment` 已显示 `attached: true`，Pod 却仍卡在 `ContainerCreating` 逾十几分钟，且宿主机 Kubelet 子线程持续刷元数据 I/O——罪魁祸首几乎都是 **`securityContext.fsGroup` 默认递归改权** [[3]](https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/)。

容器常以非 `root` 身份（如 `UID=1000, GID=2000`）运行，而新盘根目录属主为 `root:root`。配置 `fsGroup: 2000` 后，在默认策略 `fsGroupChangePolicy: Always` 下，**每次执行阶段 `3` 挂载，Kubelet 都会深度遍历卷内全部目录与文件，逐一调用 `lchown()` 改属组并补 `setgid` 位**。当卷内积攒了 **`200 万`** 个小文件时，即便单次远程元数据修改仅耗时 `0.6 ms`，遍历一遍也要整整 **`20 min`（`1,200 s`）**！

两代根治手段均可将阶段 `3` 权限对齐压至 **`< 1 s`**：

- **显式声明 `fsGroupChangePolicy: OnRootMismatch`（Kubernetes `1.23` GA，`KEP-695`）** [[3]](https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/)：Kubelet 仅 `stat` 卷根目录 `/` 一次；只要根目录 `GID` 与 `setgid` 位已就绪（历史初始化已完成，子文件天然继承属组），立刻跳过全盘遍历，耗时 **`< 1 s`**：

```yaml
spec:
  securityContext:
    runAsUser: 1000
    fsGroup: 2000
    fsGroupChangePolicy: OnRootMismatch # 根目录权限匹配时 < 1 s 跳过递归 chown
```

- **启用 Linux `5.12+` 内核 `idmapped mounts`** [[4]](https://docs.kernel.org/filesystems/idmappings.html)：对首次挂载且根目录属组不匹配的百万文件快照盘，内核通过 `mount_setattr(..., MOUNT_ATTR_IDMAP)` 在 `vfsmount` 挂载点附加内存态 UID/GID 映射表，VFS 在路径解析时动态把磁盘 `UID=0` 翻译为容器内 `UID=1000 / GID=2000`，实现零磁盘 `inode` 改写的瞬时挂载。

### 1.4 节点断电失联：`RWO` 云盘 `6 min` 超时、防脑裂禁拆与 Non-Graceful Shutdown

承载主库的宿主机突然掉电后，新节点拉起的接管 Pod 常死死卡在 **`Multi-Attach error for volume`** 超过 **`8 min`（`480 s`）**。拆解 `0` 至 `500 s` 恢复时间轴，即可看清控制面的防脑裂约束 [[5]](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)：

![节点断电默认卡 Multi-Attach 逾 480 s，非优雅污点压至 65 s](assets/17-cloud-native-storage/fig-03.svg)

1. **`0–40 s`（心跳超时）**：节点断电停止续租，`40 s` 后被判为 `NotReady`。
2. **`40–340 s`（驱逐等待）**：默认 Pod 带 **`300 s`** `unreachable` 容忍度，直至 `340 s` 才触发驱逐重建；StatefulSet 更会因无法确认旧容器停止而卡在 `Terminating`。
3. **`40–400 s` vs `> 480 s`（`6 min` 卸载上限与失联防脑裂锁死）**：即便在 `40 s` 强删旧 Pod 拉起新实例，若旧节点**心跳正常**仅卸载卡死，`AttachDetachController` 等满 `maxWaitForUnmountDuration = 6m`（**`360 s`**，至 **`400 s`**）后会强拆；但当旧节点处于 **`NotReady` 失联态**时，控制面无法排除「旧节点仅管理网中断、内核仍在向 XFS 刷脏页」的可能！非集群文件系统一旦跨机双挂必致超级块写穿损毁，因此 CSI 对失联节点的 `RWO` 卷**严禁自动强拆**，新 Pod 持续卡死逾 **`480 s`（`8 min`）** [[5]](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)。

**标准解法是 Kubernetes `1.28` GA 的 Non-Graceful Node Shutdown（`KEP-2268`）** [[5]](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)：硬件自愈控制器先经带外 IPMI / Redfish 或云电源 API **确证旧机已彻底断电（或执行 STONITH 断电隔离）**，再自动注入污点：

```bash
# 铁律：仅在 IPMI / 云电源 API 确证旧节点物理断电后执行！
$ kubectl taint nodes node-az1-03 node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
```

控制面识别该污点后立即清理 `Terminating` Pod 与残留 `VolumeAttachment`，新节点挂盘恢复读写，全链路 RTO 从无限期阻塞压至 **`65 s`**（`40 s` 判失联 + `15 s` 验电打标 + `10 s` 拆挂重连；旧机修复入池前须先移除该污点）。

---

## 第 2 章 · 临时存储、本地持久卷与多盘 NVMe RAID0 可靠性算术

当分析型数据库、流处理引擎或大模型训练缓存需要单机数十 `GB/s`（本章磁盘容量与总线吞吐采用十进制 `GB`、`TB`、`GB/s`，内存与页缓存采用二进制 `MiB`、`GiB`）吞吐与百微秒级延迟时，宿主机直连 PCIe NVMe 是唯一经济选择。落地前须先划清三类节点本地卷的内核隔离边界。

### 2.1 `emptyDir`（`Memory` vs 磁盘）与本地持久卷（Local PV / TopoLVM）

![内存 emptyDir 计入容器内存上限，本地卷靠 LVM 与配额硬隔离](assets/17-cloud-native-storage/fig-04.svg)

1. **`emptyDir.medium: Memory`（`tmpfs` 挤占容器内存上限）** [[7]](https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/)：底层挂载宿主机 `tmpfs`（常用于扩容 `/dev/shm` 突破默认 `64 MiB` 限制）。**线上高频暗坑在于：写入 `tmpfs` 的每一页均计入容器 `memory.current` 且不可刷盘回收**（见 [SYS-11](./11-cgroups-v2-psi.md)、[SYS-15](./15-kubelet-qos-eviction.md)）！若容器内存 Limit 为 `16 GiB`、进程堆已用 `11 GiB`，再向 `emptyDir(Memory)` 写入 `6 GiB`，即使卷 `sizeLimit` 设为 `8Gi`，总和触顶瞬间仍会触发容器 `OOMKilled`。
2. **默认磁盘 `emptyDir`（轮询驱逐存在写爆时间窗）** [[7]](https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/)：默认共享宿主机 `/var/lib/kubelet` 分区，消耗 `ephemeral-storage`。未启用文件系统硬配额时，内核并不拦截超限写入，仅靠 Kubelet 每 `10–60 s` 调 `du` 轮询扫描后再异步驱逐；突发 `3.0 GB/s` 异常刷盘在 `15 s` 内即可灌入 `45 GB` 写爆根盘瘫痪整机。
3. **Local PV 与 TopoLVM（拓扑感知 + 块级硬边界）** [[8]](https://kubernetes.io/blog/2019/04/04/kubernetes-1-14-local-persistent-volumes-ga/) [[9]](https://github.com/topolvm/topolvm/blob/main/docs/design.md)：CNCF **TopoLVM** 将本地 NVMe 纳入 LVM 卷组，配合 `WaitForFirstConsumer` 在 Pod 调度落定后按需 `lvcreate` 切出独立逻辑卷格式化挂载。每个 Pod 独占固定扇区上限的 `/dev/dm-*` 块设备与独立请求队列，写满仅本卷报 `-ENOSPC` 且 Pod 原地重建数据保留。

### 2.2 多块本地 NVMe 组 `RAID0`：为什么放弃硬件 RAID 卡与 `RAID5`？

面对单机 `4–8` 块企业级 PCIe Gen4×4 NVMe（单盘顺序读 **`7.0 GB/s`**），云原生有状态节点普遍采用内核软 **`mdadm` `RAID0`** 而非硬件 RAID 卡或 `RAID5`/`RAID10` [[11]](https://docs.kernel.org/admin-guide/md.html)：

- **硬件卡带宽倒挂与 `RAID5` 写惩罚**：单张 PCIe Gen4×16 硬件 RAID 卡上游带宽仅约 `25–31.5 GB/s`（见 [SYS-06](./06-numa-pcie-iommu.md)），直插 `8` 块 `7.0 GB/s` 盘直接损失过半吞吐；而软 `RAID5` 小块随机写需承受「读旧数据 + 读旧校验 + 写新数据 + 写新校验」4 次 I/O 惩罚与条带锁争用，严重拖慢尾延迟并加速闪存磨损（见 [SYS-04](./04-vfs-block-nvme.md)）。
- **避免与分布式存储层重复冗余**：TiKV、ClickHouse、MinIO 等引擎本身已在跨机架层维护 `3` 副本或纠删码；底层若再叠 `RAID10`，`1 TB` 数据将耗费 `6 TB` 物理闪存。因此标准范式是**单机 `RAID0` 榨干 `100%` 容量与带宽，容错上推给应用层副本**。

创建条带对齐的 `8` 盘 `RAID0` 与 XFS 文件系统命令如下 [[11]](https://docs.kernel.org/admin-guide/md.html)：

```bash
# 组建 8 盘 RAID0（chunk=256 KiB），mkfs.xfs 严格对齐条带单元 su=256k 与宽度 sw=8
$ mdadm --create /dev/md0 --level=0 --raid-devices=8 --chunk=256 /dev/nvme{0..7}n1
$ mkfs.xfs -f -d su=256k,sw=8 -l su=256k /dev/md0
$ mdadm --detail --scan >> /etc/mdadm/mdadm.conf # /etc/fstab 挂载务必加 nofail（见 SYS-09）
```

### 2.3 `RAID0` 可靠性复利算术：`56.0 GB/s` 背后的 `9.21%` 年损毁率

`RAID0` 无任何冗余，任一成员盘物理暴毙即导致整组 `/dev/md0` 文件系统损毁。设单盘顺序读带宽为 $`B_{\text{single}}`$，单盘年化故障率（AFR）为 $`p`$，假设 $`N`$ 块盘独立失效，则聚合带宽与阵列年化损毁概率为 [[10]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/schroeder)：

$$B_{\text{agg}} = N \times B_{\text{single}}, \qquad \text{AFR}_{\text{RAID0}} = 1 - (1 - p)^N$$

用 `tools/arith.py raid0` 分别复算标准企业级 NVMe（单盘 `7.0 GB/s`，AFR `1.2%`）与服役后期老化盘（单盘 AFR `2.5%`）：

```bash
$ python3 tools/arith.py raid0 8 7.0 1.2
aggregate 56.0 GB/s, array annual failure 9.21%
$ python3 tools/arith.py raid0 8 7.0 2.5
aggregate 56.0 GB/s, array annual failure 18.33%
```

![8 盘 NVMe RAID0 读带宽达 56.0 GB/s，年损毁率升至 9.21%](assets/17-cloud-native-storage/fig-05.svg)

- **标准盘基线（单盘 AFR `1.2%`）**：`1 盘`（`7.0 GB/s`）、`2 盘`（`14.0 GB/s`）、`4 盘`（`28.0 GB/s`）、`6 盘`（`42.0 GB/s`）至 **`8 盘`（`56.0 GB/s`）**，年损毁率依次为 **`1.20%`、`2.39%`、`4.71%`、`6.99%`、`9.21%`**——`8` 盘阵列**近每 `11` 台服务器每年必崩 `1` 台**！`220` 节点的集群平均每两周半就会遭遇一次整机本地盘清零重建。
- **老化盘基线（单盘 AFR `2.5%`）**：`1`、`2`、`4`、`6`、`8` 盘年损毁率飙升至 **`2.50%`、`4.94%`、`9.63%`、`14.09%`、`18.33%`**（逼近 `20%` 满刻度线）[[10]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/schroeder)。
- **架构选型准则**：凡引擎原生支持多目录分片（Kafka 多 `log.dirs`、ClickHouse 多盘策略、MinIO JBOD），**一律单盘独立挂载而非组 `RAID0`**，单盘坏死仅重传 $`1/8`$ 数据；确需单一挂载点跑满 `56.0 GB/s`（如大模型百 GB Checkpoint 落盘，见 [SYS-19](./19-ai-storage-checkpoint.md)）时，必须配齐 `/etc/fstab` `nofail` 与 SMART `media_errors > 0` 自动摘流腾挪机制。

---

## 第 3 章 · 云原生块存储、共享文件与元数据分离 FUSE 架构

跨节点远程持久化存储按协议栈分为**分布式块存储**、**POSIX 共享文件系统**与**元数据/数据分离的用户态 FUSE 文件系统**三类。选型失当或违背内核 `/dev/fuse` 契约会直接酿成全站级故障。

### 3.1 四类远程存储形态对决：访问语义、随机延迟与元数据扩展

![块存储赢在单写低延迟，元数据分离架构兼顾多机共享与低成本](assets/17-cloud-native-storage/fig-06.svg)

1. **云盘 / Ceph RBD（块存储，`RWO` / `RWOP`）** [[12]](https://www.usenix.org/legacy/events/osdi06/tech/weil.html)：客户端经 CRUSH 哈希直连 OSD 或虚拟块设备，目录树与日志由宿主机内核 XFS 自管，免除了每次 `open/create` 的跨网分布式锁，`4 KiB` 随机延迟低至 **`0.2–1.0 ms`**，是 MySQL / PostgreSQL / Etcd 主库的铁律首选。
2. **`NFS v4` / 云文件 EFS（集中式共享文件，`RWX`）**：支持多机共读共写，但每次未缓存元数据操作与锁请求均需往返网关，`4 KiB` 随机延迟 **`1.0–5.0 ms`**，海量小文件并发 `stat` 极易阻塞。
3. **CephFS 多活 MDS（分布式 POSIX 文件，`RWX`）** [[12]](https://www.usenix.org/legacy/events/osdi06/tech/weil.html)：Weil 等人在 OSDI `2006` 提出动态子树分区（Dynamic Subtree Partitioning），将热点目录切分至多台 Active MDS 并行承载，数据直连 OSD，`4 KiB` 延迟 **`0.5–2.0 ms`**，但需精细治理多 MDS 迁移与客户端租约回收。
4. **JuiceFS 元数据分离架构（POSIX over Object，`RWX`）** [[15]](https://juicefs.com/docs/community/architecture/)：将文件系统拆解为**独立事务型元数据引擎（Redis / TiKV / SQL 存 `inode` 与目录树）** 与**对象存储（S3 存数据分块）**，叠加宿主机本地 NVMe 缓存盘（缓存命中读延迟 **`< 0.2 ms`**），成为 AI 海量样本集与多机共享池的主流底座。

### 3.2 元数据与数据分离拆解：`64 MiB` Chunk 与 `4 MiB` Block

直接在 S3 上用 `s3fs` 挂载之所以不可用，是因为对象存储不支持原地覆写与原子目录重命名（改名 `10 万` 文件的目录需全量复制并删除 `10 万` 个对象）。JuiceFS 用双引擎与三级分片消除该瓶颈 [[15]](https://juicefs.com/docs/community/architecture/)：

![FUSE 断连即抛 ENOTCONN，平滑升级须经套接字移交句柄](assets/17-cloud-native-storage/fig-07.svg)

- **元数据操作零对象 I/O**：`stat`、`chmod` 与百万文件目录原子 `rename` 仅在 Redis 或 TiKV 内执行键值事务，亚毫秒至毫秒级完成。
- **数据按 `64 MiB` Chunk → Slice → `4 MiB` Block 追加落盘**：文件按偏移切为 **`64 MiB` Chunk**，每次连续写生成顺序 **Slice**，再拆为最大 **`4 MiB` Block** 对象并发上传 S3 后提交元数据指针；小块随机覆写仅追加新 Slice 覆盖映射区间并由后台异步 Compaction 合并，读路径将热 `4 MiB` Block 缓存在本地 NVMe 盘供多轮训练复用 [[15]](https://juicefs.com/docs/community/architecture/)。

### 3.3 FUSE 生死线一：`ENOTCONN` 断连雪崩与 `SCM_RIGHTS` 句柄热移交

CSI 驱动通常以独立 **Mount Pod** 运行用户态 FUSE 守护进程，经 `HostToContainer` 挂载传播（见 [SYS-10](./10-linux-namespaces.md)）映射进业务容器。这里埋着致命的 **`/dev/fuse` 句柄生命周期耦合** [[13]](https://www.usenix.org/conference/fast17/technical-sessions/presentation/vangoor) [[14]](https://docs.kernel.org/filesystems/fuse.html)：

- **断连机理**：Mount 进程启动时打开 `/dev/fuse` 获得文件描述符 `fd` 并绑定内核 `struct fuse_conn` 队列。一旦运维直接删除重建 Mount Pod，或 Mount Pod 因内存不足被 OOM Killer `kill -9` 杀掉，内核回收关闭最后一个 `/dev/fuse` 句柄，触发 `fuse_abort_conn()` 永久中止该 `super_block`。同机所有业务容器立刻全量报错 `Transport endpoint is not connected (ENOTCONN)`！哪怕新 Mount Pod 数秒后重启生成新挂载实例，存活业务容器命名空间内的旧挂载引用与打开句柄仍死锁在废弃的 `super_block` 上，往往只能重启业务 Pod 恢复 [[16]](https://juicefs.com/docs/csi/guide/upgrade/)。
- **零断连热升级（`SCM_RIGHTS`）与防 OOM 铁律**：升级 FUSE 二进制严禁先杀旧进程，必须拉起新守护进程后，由旧进程序列化内存状态并通过本机 Unix 域套接字 `sendmsg()` 附带 **`SCM_RIGHTS`** 控制消息，将正在工作的 `/dev/fuse` `fd` 直接跨进程移交给新进程——交接全程内核句柄引用计数 `1 → 2 → 1` 从未归零，业务 I/O 零感知无缝切换 [[16]](https://juicefs.com/docs/csi/guide/upgrade/)。同时须将 Mount Pod 设为 `system-node-critical` 并预留充裕内存（如 `4 GiB`）。

### 3.4 FUSE 生死线二：特权级跨越开销与 `attr-timeout=60 s` 元数据加速

FAST `2017` 经典研究《To FUSE or Not to FUSE》[[13]](https://www.usenix.org/conference/fast17/technical-sessions/presentation/vangoor) 证实：大块顺序读写下 FUSE 损耗低于 `5%`，但在遍历百万小文件或高频 `stat`（如 Python 启动扫描上千包目录）时，每次缓存未命中都要经历「陷入内核 → `/dev/fuse` 唤醒用户态守护进程 → 跨网查元数据 → 写回内核唤醒应用」四次上下文切换，性能可跌去一个数量级。

核心治理手段是拉长宿主内核 VFS `dentry` 与属性缓存超时，把重复 `stat` 拦截在内核态 [[14]](https://docs.kernel.org/filesystems/fuse.html)：

```bash
# 准静态训练样本集与公共库挂载调优：将内核属性与目录项缓存从默认 1 s 延长至 60 s
$ juicefs mount redis://meta-svc:6379/1 /mnt/jfs \
    --attr-timeout=60 --entry-timeout=60 --dir-entry-timeout=60 --open-cache=60 --prefetch=3
```

开启 **`attr-timeout=60 s`** 与 `entry-timeout=60 s` 后，有效期内重复路径查找直接在内核 RCU `dcache` 中纳秒级命中，元数据引擎 QPS 直降 `90%` 以上（代价是跨机修改存在最长 `60 s` 可见延迟，强一致读写目录保留 `1 s`）。日常需巡检 `/sys/fs/fuse/connections/<dev>/waiting`，若待处理请求长期 `>= 10`（默认 `congestion_threshold=9`），说明守护进程遭遇 CPU 节流或后端存储慢响应。

---

## 第 4 章 · 多租户节点存储隔离：XFS `prjquota` 硬配额与 `cgroups v2` 块限流

混部宿主机上，失控日志容器可在十几秒内写爆根盘瘫痪 `kubelet`，离线批处理解压则能瞬间吃光云盘 IOPS 令牌桶拖垮在线服务。内核级根治方案是联用 **XFS 目录项目配额（`prjquota`）** 与 **`cgroups v2` `io.max` / `blk-iocost`** 构建双重护栏：

![XFS 目录配额与 cgroups v2 iocost 构建节点存储双重护栏](assets/17-cloud-native-storage/fig-08.svg)

### 4.1 淘汰 `du` 滞后扫描：XFS `prjquota` 目录级秒级硬配额

Kubelet 默认靠每 `15–60 s` 遍历目录统计字节数来驱逐超额 `emptyDir` 与容器可写层，既防不住高速 NVMe 在扫描间隙瞬间写满分区，又会在百万碎文件目录上制造沉重的 `stat` 扫描开销 [[18]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1029-ephemeral-storage-quotas)。

**XFS Project Quota（`prjquota`）直接在文件系统块分配器层实施 $`O(1)`$ 同步硬拦截** [[17]](https://docs.kernel.org/filesystems/xfs/index.html)：XFS 磁盘 `inode` 原生携带 32 位 `di_projid` 字段；对容器临时卷根目录绑定唯一 Project ID 并打上 `FS_XFLAG_PROJINHERIT` 继承标志后，子目录新建文件自动继承该 ID，每次分配或释放 `4 KiB` 块直接原子更新内存 `xfs_dquot` 计数。一旦写入触及硬配额（如 **`20 GiB`**），内核分配器当场拒绝并返回 **`-EDQUOT`（`Disk quota exceeded`）**，同机其余容器零波及：

```bash
# 1. 确认 /var/lib/kubelet 所在 XFS 分区已挂载 prjquota 选项
$ findmnt -no TARGET,FSTYPE,OPTIONS /var/lib/kubelet
/var/lib/kubelet xfs rw,noatime,inode64,prjquota

# 2. 为容器临时目录绑定 Project ID 1042 并锁定 20 GiB 容量与 50 万 inode 硬上限
$ xfs_quota -x -c 'project -s -p /var/lib/kubelet/pods/<UID>/volumes/kubernetes.io~empty-dir/scratch 1042' /var/lib/kubelet
$ xfs_quota -x -c 'limit -p bhard=20g ihard=500000 1042' /var/lib/kubelet
$ xfs_quota -x -c 'report -p -b -i -h' /var/lib/kubelet
Project ID   Used   Soft   Hard Warn/Grace     Used   Soft   Hard Warn/Grace
#1042       20.0G      0  20.0G  00 [------]  12049      0   500k  00 [------]
```

生产节点为 `/var/lib/containerd` 与 `/var/lib/kubelet` 挂载 `prjquota` XFS 分区，并开启 containerd RootFS 配额与 Kubelet `LocalStorageCapacityIsolationFSQuotaMonitoring`（`KEP-1029`），即可彻底替代低效 `du` 轮询 [[18]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1029-ephemeral-storage-quotas)。

### 4.2 云盘突发令牌桶保护与 `cgroups v2` `io.max` / `blk-iocost` 调度

公有云通用块存储普遍受基线或积分令牌桶约束——例如 AWS EBS `gp3` 默认基线为 **`3,000 IOPS`** / `125 MB/s`，而存量 `gp2` 积分耗尽后会暴跌至每 GiB `3 IOPS` [[20]](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html)。多容器共享磁盘时，必须在 **cgroups v2** 下启用内存与块层联动的脏页回写归属（防止缓冲 `write()` 脏页借全局 `kworker` 逃逸至根组，见 [SYS-11](./11-cgroups-v2-psi.md)），再按介质分层限流 [[19]](https://docs.kernel.org/admin-guide/cgroup-v2.html)：

- **用 `io.max` 静态钳制守护云盘 `3,000 IOPS` 基线**：对离线 BestEffort 组按整盘设备号 `MAJ:MIN` 限制最大写吞吐与写 IOPS（如上限 `40 MiB/s`、`800 IOPS`），将 `2,200+ IOPS` 留给在线业务与 Kubelet：

```bash
$ lsblk -d -o NAME,MAJ:MIN,SIZE && echo "259:0 wbps=41943040 wiops=800" > \
    /sys/fs/cgroup/kubepods.slice/kubepods-besteffort.slice/io.max
```

- **用 `blk-iocost` 动态比例权重榨干本地 NVMe 吞吐并死保读 `p99`** [[19]](https://docs.kernel.org/admin-guide/cgroup-v2.html)：在高速本地 NVMe 上配置 `io.cost.qos` 延迟红线（如读 `p95` 超 `2000 μs` 或读 **`p99`** 劣化时自动下调全盘发包率 `vrate`），并将在线组与离线组 `io.weight` 设为 **`1000:50`**（即 `1000` 对 `50` 的 `20:1` 级差）。在线空闲时离线任务可跑满 `100%` 带宽；一旦在线读延迟越界，内核立即按 `1000:50` 比例压制离线 I/O：

```bash
$ echo "259:1 enable=1 ctrl=auto rpct=95.00 rlat=2000 wpct=95.00 wlat=5000 min=50.00 max=150.00" > /sys/fs/cgroup/io.cost.qos
$ echo "default 1000" > /sys/fs/cgroup/kubepods.slice/kubepods-burstable.slice/io.weight
$ echo "default 50"   > /sys/fs/cgroup/kubepods.slice/kubepods-besteffort.slice/io.weight
```

---

## 第 5 章 · 生产故障复盘：三起真实云原生存储事故

### 5.1 事故一：`200 万` 小文件卷漏配 `OnRootMismatch`，滚动升级 `80` 个 Pod 卡死 `ContainerCreating`

**现象**：某检索编译集群滚动排空节点升级内核，首批驱逐重建的 `80` 余个 Pod 全部卡在 `ContainerCreating` 逾 **`20 min`**，自动化脚本继续推进排空导致在线可用副本跌破 `35%`，触发全站检索 `503` 告警。
**定位**：`VolumeAttachment` 均为 `attached=true`，但宿主机 `kubelet` 正对持久卷全速执行递归 `lchown/chmod`。该批卷一年半间积累了逾 **`200 万`** 个分片小文件，Pod 声明了 `fsGroup: 1000` 却未改默认 `Always` 策略 [[3]](https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/)，`80` 个实例并发发起上亿次元数据写打爆后端 CephFS MDS，单 Pod 挂载耗时恶化至 `25 min`。
**根治**：暂停节点排空，全量补齐 `fsGroupChangePolicy: OnRootMismatch`，新 Pod 校验根目录 `GID` 匹配后在 **`< 1 s`** 内放行恢复服务；后续通过准入 Webhook 强制注入该策略并在 `6.6` 内核节点池启用 `idmapped mounts` [[4]](https://docs.kernel.org/filesystems/idmappings.html)。

### 5.2 事故二：FUSE Mount 容器遭 OOM 击杀，同机 `18` 个推理与训练 Pod 全量抛 `ENOTCONN`

**现象**：某 GPU 集群通过 JuiceFS Mount Pod 共享模型与特征库，晚高峰两台宿主机上 `18` 个业务容器同秒报错 `OSError: [Errno 107] Transport endpoint is not connected`，且 DaemonSet 自动拉起新 Mount Pod 后业务仍 `100%` 报错。
**定位**：宿主机 `dmesg` 显示 `juicefs-mount` 容器因内存 Limit 仅设 `1 GiB`，在 `18` 路并发预取（`--prefetch=3`）与目录项缓存冲击下触发 cgroup OOM（`kill -9`）。最后一个 `/dev/fuse` 句柄关闭触发内核 `fuse_abort_conn()` [[14]](https://docs.kernel.org/filesystems/fuse.html)，存活业务容器命名空间仍死锁在废弃的旧 `super_block` 上 [[16]](https://juicefs.com/docs/csi/guide/upgrade/)。
**根治**：滚动重启 `18` 个业务 Pod 恢复挂载引用；将 Mount Pod 内存上限提至 `4 GiB`、优先级设为 `system-node-critical`，启用自动挂载恢复与 `SCM_RIGHTS` 热升级流程，并配 `--attr-timeout=60` 压降元数据开销。

### 5.3 事故三：裸金属节点硬掉电未走 Non-Graceful 污点，主库卡 `Multi-Attach error` 逾 `8 min`

**现象**：承载 PostgreSQL 主库（挂载 Ceph RBD `RWO` 卷）的物理机因电源模块短路硬断电，高可用算子于 `40 s` 后在健康节点拉起新主库 Pod，但新实例持续报 `Multi-Attach error for volume` 阻塞达 **`520 s`（逾 `8 min`）**。
**定位**：旧节点处于 `NotReady` 失联态，`AttachDetachController` 即便等过常规 `360 s`（`6 min`）卸载上限，为严防未确认断电场景下双机并发写坏 XFS 超级块，仍拒绝自动强拆 `VolumeAttachment` [[5]](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)。
**根治**：经带外 `ipmitool chassis power status` 确认物理断电后，对旧节点注入 `node.kubernetes.io/out-of-service=nodeshutdown:NoExecute` 污点，`8 s` 内自动解绑重挂恢复主库；事后打通 BMC 电源围栏自动化闭环，将硬掉电切换 RTO 压入 **`65 s`**。

---

## 第 6 章 · Runbook：PVC 卡 `ContainerCreating`、`Multi-Attach`、FUSE 断连与本地盘故障排障清单

遇到存储挂载卡死、切流双挂锁、`ENOTCONN` 或本地盘异常时，按以下四路分流树逐项核查：

![云原生存储故障按卡挂载、双挂锁、FUSE 断连与盘损四路收敛](assets/17-cloud-native-storage/fig-09.svg)

- [ ] **1. 切分 CSI 三阶段挂载卡点**：运行 `kubectl describe pod <Pod>` 与 `kubectl get volumeattachment | grep <PV>`。**阈值**：块卷附着耗时 `< 15 s` 且 `ATTACHED=true`。**动作**：`ATTACHED=false` 转第 2–3 条排控制面；`ATTACHED=true` 仍卡 `ContainerCreating` 转第 4–5 条排节点面。
- [ ] **2. 核查单机云盘槽位上限（`16–32` 块）与云 API 限流**：运行 `kubectl get csinode <Node> -o yaml` 与 `kubectl describe volumeattachment <VA>`。**阈值**：已挂盘数 `< max_volumes_per_node`（常为 `16–32` 块），无 `AttachmentLimitExceeded` / `RequestLimitExceeded`。**动作**：卸载宿主机手工私挂孤儿盘释放 PCIe 槽位，大批量发布时调低 `external-attacher` 并发度。
- [ ] **3. 安全解套失联节点 `RWO` 卷 `Multi-Attach error`**：当跨机重建卡 `Multi-Attach` 逾 `6 min`（`360 s`）或 `> 8 min`（`480 s`）时，先用 `ipmitool chassis power status` 或云 API 核验旧机电源。**阈值**：验电打标后拆挂收敛 `<= 65 s`。**动作**：**确证物理断电后**打污点 `kubectl taint nodes <Node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute`（旧机返场前移除污点）；若旧机仍通电仅 `kubelet` 僵死，先停旧进程并 `umount` 清理残留挂载。
- [ ] **4. 消除百万小文件 `fsGroup` 递归改权 `20 min` 阻塞**：在宿主机查 `ps -ef | grep -E 'chown|chmod'` 与 `kubelet` 挂载日志。**阈值**：阶段 `3` 权限对齐 `< 1 s`（超 `30 s` 判为递归遍历异常）。**动作**：配置 `fsGroupChangePolicy: OnRootMismatch` 或启用 Linux `5.12+` `idmapped mounts`。
- [ ] **5. 核验宿主机 CSI 全局挂载与绑定挂载健康度**：运行 `mount | grep kubelet` 与 `findmnt -T /var/lib/kubelet/pods/<UID>/volumes`。**阈值**：`globalmount` 与容器 `mount` 均为 `rw` 且 `dmesg` 无文件系统错误。**动作**：出现元数据损坏时先驱逐业务 Pod 再离线修复，严禁在线双挂跑 `fsck`。
- [ ] **6. 处置 FUSE `Transport endpoint is not connected (ENOTCONN)`**：运行 `mount | grep fuse`、查 Mount Pod 重启计数与 `dmesg -T | grep -i oom`。**阈值**：FUSE 守护容器重启次数 `== 0`，内存使用 `< 70%` Limit。**动作**：调高 Mount Pod 内存至 `4 GiB` 并设 `system-node-critical`；客户端升级强制走 `SCM_RIGHTS` 热移交句柄，已报 `ENOTCONN` 的业务容器执行滚动重启恢复。
- [ ] **7. 治理 FUSE 元数据 `stat` 风暴与队列积压**：核查 `cat /sys/fs/fuse/connections/*/waiting` 与后端元数据引擎延迟。**阈值**：稳态 `waiting < 10`，元数据请求 `p99 < 2 ms`。**动作**：准静态数据集挂载启用 `--attr-timeout=60 --entry-timeout=60`（`attr-timeout=60 s`），并解除 Mount 容器 CPU 配额节流。
- [ ] **8. 核查 `emptyDir(Memory)` `tmpfs` 侵占容器内存**：运行 `df -hT | grep tmpfs` 对照容器 `memory.current` 与 `memory.max`。**阈值**：`tmpfs` 用量 + 进程堆总和 `< 85%` 内存 Limit。**动作**：收紧 `sizeLimit` 并等量上调 Pod 内存 Limit，大文件暂存迁回 NVMe 磁盘卷。
- [ ] **9. 检查宿主机 XFS `prjquota` 目录级硬配额**：执行 `findmnt -no OPTIONS /var/lib/kubelet` 与 `xfs_quota -x -c 'report -p -h' /var/lib/kubelet`。**阈值**：含 `prjquota` 标志，单容器写超配额（如 `20 GiB`）立即同步报 `-EDQUOT`，宿主分区总用率 `< 80%`。**动作**：为 `/var/lib/kubelet` 与 `/var/lib/containerd` 启用独立 XFS 项目配额硬隔离。
- [ ] **10. 巡检本地多盘 NVMe `RAID0` 与 SMART 预警**：运行 `mdadm --detail /dev/md0` 与 `nvme smart-log /dev/nvme*n1`。**阈值**：阵列 `State : clean`，成员盘 `critical_warning == 0` 且 `media_errors == 0`。**动作**：牢记 `8` 盘 `RAID0` 年损毁率达 `9.21%`；一旦发现 `media_errors > 0` 或备用块低于 `20%`，立即 `cordon` 节点迁走副本换盘，且 `/etc/fstab` 必配 `nofail`。
- [ ] **11. 排查云盘基线 IOPS / 突发令牌桶耗尽**：联看 `iostat -xz 1`（是否平顶卡在 `3,000 IOPS` 或 `125 MB/s` 且 `await > 10 ms`）与云监控突发余额。**阈值**：突发积分 `> 30%`，稳态 IOPS `< 85%` 预置上限。**动作**：升级恒定性能云盘或在线扩容预置 IOPS，并对同盘离线组配置 `io.max` 上限。
- [ ] **12. 校准 `cgroups v2` 回写归属与 `blk-iocost` 权重**：检查 `/sys/fs/cgroup/cgroup.controllers`（须含 `memory` 与 `io`）、`io.cost.qos` 与 `io.pressure`。**阈值**：在线容器 `io.pressure` `full avg10 < 2.0%`，在线与离线 `io.weight` 保持 `1000:50`。**动作**：开启本地 NVMe `iocost` 延迟反馈控制，守住在线读 `p99`。

## 延伸阅读

- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：深入 VFS 四大对象、XFS 分配组日志、`balance_dirty_pages` 同步墙与 NVMe GC/WAF 寿命算术。
- 📎 [SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](./09-boot-kpatch-kdump.md)：本地数据盘或软 `RAID0` 漏配 `/etc/fstab` `nofail` 阻塞 `90 s` 触发宿主机失联的排障闭环。
- 📎 [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：CSI Mount Pod 借助 `HostToContainer` / `Bidirectional` 挂载传播投递 FUSE 卷的内核机理。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：cgroups v2 跨内存与块层的异步脏页回写归属及 `blk-iocost` 代价模型。
- 📎 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：`tmpfs` 内存页计入 WorkingSet 触发容器 OOM 与节点驱逐的边界核算。
- 📎 [SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘](./19-ai-storage-checkpoint.md)：多盘 NVMe `RAID0`、并行文件系统与 GPUDirect Storage 协同支撑大模型百 GB 秒级 Checkpoint。

## 参考文献

[1] Container Storage Interface (CSI) Authors. Container Storage Interface (CSI) Specification v1.9.0 (CNCF, 2024) [https://github.com/container-storage-interface/spec/blob/v1.9.0/spec.md](https://github.com/container-storage-interface/spec/blob/v1.9.0/spec.md)

[2] Kubernetes SIG-Storage. Persistent Volumes, Storage Classes, and VolumeAttachment Lifecycle Documentation (2024) [https://kubernetes.io/docs/concepts/storage/persistent-volumes/](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)

[3] Hemant Kumar & Jan Šafránek. Kubernetes 1.20 / 1.23 GA: Granular Control of Volume Permission Changes via fsGroupChangePolicy (KEP-695) (Kubernetes Blog, 2020) [https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/](https://kubernetes.io/blog/2020/12/14/kubernetes-release-1.20-fsgroupchangepolicy-fsgrouppolicy/)

[4] Christian Brauner & Linux Kernel Organization. Idmappings — Mount-Level UID/GID Translation in VFS (Documentation/filesystems/idmappings.rst) (2024) [https://docs.kernel.org/filesystems/idmappings.html](https://docs.kernel.org/filesystems/idmappings.html)

[5] Xing Yang, Ashutosh Kumar & Hemant Kumar. Kubernetes 1.28: Non-Graceful Node Shutdown Moves to GA (KEP-2268) (Kubernetes Blog, 2023) [https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/](https://kubernetes.io/blog/2023/08/16/kubernetes-1-28-non-graceful-node-shutdown-ga/)

[6] Amazon Web Services. Amazon EBS Volume Attachment Limits per Nitro Instance and API Throttling (AWS EC2 User Guide, 2024) [https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/volume_limits.html](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/volume_limits.html)

[7] Kubernetes Documentation. Ephemeral Volumes — emptyDir, Memory (tmpfs) Accounting, and Size Limits (2024) [https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/](https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/)

[8] Michelle Au. Kubernetes 1.14: Local Persistent Volumes GA and WaitForFirstConsumer Binding (Kubernetes Blog, 2019) [https://kubernetes.io/blog/2019/04/04/kubernetes-1-14-local-persistent-volumes-ga/](https://kubernetes.io/blog/2019/04/04/kubernetes-1-14-local-persistent-volumes-ga/)

[9] TopoLVM Authors (CNCF Sandbox). TopoLVM Design and Capacity-Aware LVM CSI Architecture for Kubernetes (2024) [https://github.com/topolvm/topolvm/blob/main/docs/design.md](https://github.com/topolvm/topolvm/blob/main/docs/design.md)

[10] Bianca Schroeder, Raghav Lagisetty & Arif Merchant. Flash Reliability in Production: The Expected and the Unexpected (USENIX FAST, 2016) [https://www.usenix.org/conference/fast16/technical-sessions/presentation/schroeder](https://www.usenix.org/conference/fast16/technical-sessions/presentation/schroeder)

[11] Linux Kernel Organization. Multiple Devices Driver Administration (md / Software RAID0 Striping) (2024) [https://docs.kernel.org/admin-guide/md.html](https://docs.kernel.org/admin-guide/md.html)

[12] Sage A. Weil, Scott A. Brandt, Ethan L. Miller, Darrell D. E. Long & Carlos Maltzahn. Ceph: A Scalable, High-Performance Distributed File System (USENIX OSDI, 2006) [https://www.usenix.org/legacy/events/osdi06/tech/weil.html](https://www.usenix.org/legacy/events/osdi06/tech/weil.html)

[13] Bharath Kumar Reddy Vangoor, Vasily Tarasov & Erez Zadok. To FUSE or Not to FUSE: Performance of User-Space File Systems (USENIX FAST, 2017) [https://www.usenix.org/conference/fast17/technical-sessions/presentation/vangoor](https://www.usenix.org/conference/fast17/technical-sessions/presentation/vangoor)

[14] Linux Kernel Organization. FUSE (Filesystem in Userspace) Kernel Protocol and /sys/fs/fuse Connections (2024) [https://docs.kernel.org/filesystems/fuse.html](https://docs.kernel.org/filesystems/fuse.html)

[15] Juicedata Inc. JuiceFS Architecture — Decoupling Metadata Engine and Object Storage Chunks/Slices/Blocks (2024) [https://juicefs.com/docs/community/architecture/](https://juicefs.com/docs/community/architecture/)

[16] Juicedata Inc. JuiceFS CSI Driver Smooth Upgrade — Zero-Downtime Binary Upgrade via Unix Socket FD Passing (2024) [https://juicefs.com/docs/csi/guide/upgrade/](https://juicefs.com/docs/csi/guide/upgrade/)

[17] Linux Kernel Organization. XFS Filesystem Administration and Directory Project Quotas (prjquota) (2024) [https://docs.kernel.org/filesystems/xfs/index.html](https://docs.kernel.org/filesystems/xfs/index.html)

[18] Kubernetes SIG-Node. KEP-1029: Ephemeral Storage Quotas via XFS Project Quotas (LocalStorageCapacityIsolationFSQuotaMonitoring) (2023) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1029-ephemeral-storage-quotas](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/1029-ephemeral-storage-quotas)

[19] Linux Kernel Organization. Control Group v2 — IO Interface, Writeback Accounting, io.max, and iocost Controller (2024) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[20] Amazon Web Services. Amazon EBS General Purpose SSD (gp3 and gp2) Baseline IOPS and Burst Bucket Mechanics (2024) [https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volume-types.html)

---

上一篇：[SYS-16｜集群与混部｜在离线混部与干扰治理：L3 Cache/内存带宽隔离（RDT）、BPF 调度器与算力回收](./16-colocation-isolation.md) · [目录](./README.md) · 下一篇：[SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md)
