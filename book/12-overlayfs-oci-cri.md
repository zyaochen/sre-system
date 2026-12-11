# SYS-12｜容器运行时｜镜像存储与运行时链路：OverlayFS、按需拉取、containerd、runc 与 PLEG

> **一句话**：容器镜像并非虚拟机那样的连续块设备文件，而是一棵以 `SHA-256` 内容寻址组织的压缩归档有向无环图（Merkle DAG），经 `Snapshotter` 解包后靠 Linux OverlayFS 联合挂载拼出根视图；容器运行时也不是驻留后台的厚重监控器，`runc` 仅在数十毫秒内完成 `clone()`、Namespace、cgroups 与 `pivot_root` 便即刻退出，托管业务进程的是每 Pod 独占的 `containerd-shim-runc-v2`——忽视这套解耦机制，线上便会栽进「改 `1 字节` 触发 `2 GiB` 整文件同步拷贝」、「全量拉取 `20 GiB` AI 镜像苦等逾分钟（本文算例约 `78.0 s`）」、「错配 `SystemdCgroup` 引发驱逐风暴」以及「慢盘拖死 CRI 令 PLEG 在 `180 s` 后将节点打入 `NotReady`」的连环故障。
>
> 🎯 **这篇文档解决什么问题**：打通 Namespace 视图隔离（`SYS-10`）与 cgroups v2 资源配额（`SYS-11`）之后，容器落地的最后一公里横跨镜像存储与运行时控制面。生产中，研发常把容器根目录当作本地磁盘直接写日志或改大文件，触发 OverlayFS Copy-up 写放大打爆节点 IOPS；AI 推理弹性扩容时，动辄 `20 GiB` 的 CUDA/PyTorch 镜像将冷启动拖入分钟级泥潭；一旦节点报出经典的 `PLEG is not healthy`，值班人员往往盲目重启 `kubelet`，漏掉了下层 `containerd` 卡在慢盘解压、`XFS` `ftype` 缺失或 CNI 锁争用的病灶。本篇从 OCI 规范与内核 `fs/overlayfs`、`fs/erofs` 源码出发，串起镜像寻址、联合挂载、内核态按需懒加载、CRI 至 `runc` 进程树及 PLEG 排障闭环。
>
> 使用方式：第 1 章剖析 OCI Image Merkle DAG、OverlayFS 四目录挂载、`40` 层冷查找算术与 Copy-up / Whiteout / XFS `ftype=1` 三大杀手；第 2 章拆解 AI 大镜像冷启动瓶颈，对比 eStargz、AWS SOCI 与 Dragonfly Nydus（`EROFS` + `fscache`）按需拉取架构；第 3 章追踪 `CRI -> containerd -> shim-runc-v2 -> runc` 链路，对比 `runc`、`youki` 与 `crun`；第 4 章深入 Kubelet Generic PLEG 与 Evented PLEG 源码及 `NotReady` 定界；第 5 章复盘三起典型故障。线上急救可直接跳至第 6 章执行 `12` 项量化 Runbook。文中公开数据核验于 2026 年 12 月。

## 导读 · 先给结论

- **OCI 镜像用双层哈希分离「网络压缩态」与「本地解压态」，OverlayFS `40` 层冷负查找在填满 `dcache` 前耗时 `100.0 μs`**。OCI Image Spec `v1.1` 以压缩块 `Digest` 校验网络传输，以解压 tar 流 `DiffID` 递推计算宿主机 `ChainID` 实现跨镜像层复用 [[1]](https://github.com/opencontainers/image-spec) [[12]](https://github.com/containerd/containerd/blob/main/docs/content-flow.md)。当 `lowerdir` 达 `40` 层且未命中 VFS `dcache` 时，按单层冷 `stat` `2.5 μs` 计，一次不存在路径的负查找需穿透全部 `40` 层耗时 `100.0 μs`（热态命中 `dcache` 仅约 `0.1 μs`）[[2]](https://docs.kernel.org/filesystems/overlayfs.html)。
- **修改 `lowerdir` 文件哪怕 `1 字节`（未开 `metacopy=on` 时甚至仅 `chmod`/`touch`），`open(O_WRONLY)` 都会同步阻塞拷完整文件**。内核 `ovl_copy_up()` 先在 `workdir` 建临时文件，把 `lowerdir` 中 `2 GiB` 文件完整拷完刷盘后再原子 `rename` 入 `upperdir` [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。数据库与高频日志必须挂 Volume 绕过 OverlayFS；底层 `XFS` 必须开启 `ftype=1`，否则缺失 `d_type` 将令 Whiteout（字符设备 `0:0`）失效或拒绝挂载 [[3]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)。
- **容器启动平均仅读镜像约 `6.4%` 的数据，Nydus 借 `EROFS + fscache` 内核态懒加载可在示意算例中将 `20 GiB` 镜像冷启动从 `78.0 s` 压至 `3.2 s`**。FAST `2016` *Slacker* 论文证实全量拉取 `94%` 的字节在启动期未被触碰 [[4]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/harter)。相比依赖用户态 FUSE、单次缺页承受 `2 次` 上下文切换的 eStargz [[5]](https://github.com/containerd/stargz-snapshotter) 与 AWS SOCI [[6]](https://github.com/awslabs/soci-snapshotter)，Nydus `RAFS v6` 结合 Linux `5.19+` `EROFS over fscache` 让已缓存页纯内核态直读 Page Cache，跨过在线推理 `5.0 s` 扩容目标线 [[7]](https://nydus.dev/) [[8]](https://docs.kernel.org/6.6/filesystems/erofs.html) [[22]](https://github.com/dragonflyoss/nydus/blob/v2.3.0/docs/nydus-fscache.md)。
- **`runc` 只是创完即退的瞬态工具，每 Pod 驻留的 `containerd-shim-runc-v2` 才是 `containerd` 热升级零杀容器的支点**。自 Kubernetes `1.24` 移除 `dockershim` 后 [[10]](https://kubernetes.io/blog/2022/02/17/dockershim-faq/)，`runc` 按 OCI Runtime Spec `v1.2`（`config.json`）拉起容器后即退出 [[14]](https://github.com/opencontainers/runtime-spec) [[15]](https://github.com/opencontainers/runc)；常驻约 `8~12 MiB` 的 `shim-runc-v2` 以 `subreaper` 身份接管容器父进程、stdio 管道与退出码，保障重启 `containerd` 不影响业务容器 [[13]](https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md)。纯 C 实现的 `crun` 进一步省去了语言运行时开销，在官方 100 次串行 `/bin/true` 基准中总耗时仅 `1.69 s`（较 `runc` 的 `3.34 s` 缩短 `49.4%`）[[16]](https://github.com/containers/crun)。
- **线上绝大多数 `PLEG is not healthy` 根因在下层慢盘 I/O、CNI 锁或驱动脑裂，而非 Kubelet 缺陷**。Generic PLEG 每 `1 s` 调 CRI 轮询沙箱，一旦 `containerd` 因解压、Copy-up 或锁争用停滞超 `180 s`（`3m0s`）即置节点 `NotReady` [[18]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)；Evented PLEG（`KEP-3386`，`v1.26` Alpha、`v1.27` 试升 Beta 后于 `v1.30` 回退 Alpha）通过 CRI 事件流加速状态感知：早期实现曾将兜底 Relist 拉宽至 `300 s`，`v1.37` 起收窄为仅对容器终止事件触发单 Pod 立即 Relist，保留原有全局轮询周期 [[19]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/3386-kubelet-evented-pleg)。此外，`kubelet` 与 `containerd` 必须统一 `SystemdCgroup = true` 以防双轨驱逐风暴 [[20]](https://kubernetes.io/docs/setup/production-environment/container-runtimes/#cgroup-drivers)。

围绕全书四个核心维度：持久化与吞吐剖析 OCI 寻址、OverlayFS Copy-up 写放大、`40` 层查找延迟及 `EROFS + fscache` 数据面；执行与调度拆解 `shim-runc-v2` 托管、`runc`/`youki`/`crun` 启动开销与 PLEG 阻塞链；地址与容量量化跨容器共享 Page Cache、`upperdir`（`nodefs`/`imagefs`）膨胀水线与 `shim` 内存；隔离与护栏建立 `SystemdCgroup` 单一写入者约束、只读根视图与懒加载降级护栏。CNI 网络数据面详见 [`SRE-Network` NET-14](https://zyaochen.github.io/sre-network/14-container-cni/)，内存 `WorkingSet` 驱逐详见 `SYS-15`。

| 章节 | 回答的线上问题 | 核心规范与内核机制 | 首选观测命令 |
|---|---|---|---|
| 第 1 章 · OCI 镜像与 OverlayFS | 改小配置为何卡数秒？`XFS` 节点为何挂载报错？ | OCI `v1.1`、`fs/overlayfs`、Copy-up、`ftype=1` | `ctr snapshots`、`mount -t overlay`、`xfs_info` |
| 第 2 章 · 大镜像按需懒加载 | `20 GiB` AI 镜像如何从分钟级压到秒级就绪？ | eStargz、SOCI、Nydus `RAFS v6`、`EROFS + fscache` | `nydusify`、`ls /sys/fs/erofs/`、`iostat` |
| 第 3 章 · CRI 到 `runc` 全链路 | 重启 `containerd` 为何不杀容器？`crun` 快在哪？ | CRI gRPC、`shim-runc-v2`、`config.json`、`crun` | `crictl info/ps`、`pstree -ps`、`runc state` |
| 第 4 章 · Kubelet PLEG 机制 | `PLEG is not healthy (3m0s)` 究竟卡在哪一层？ | Generic PLEG Relist、Evented PLEG（`KEP-3386`） | `journalctl -u kubelet`、`time crictl ps` |
| 第 5–6 章 · 事故复盘与 Runbook | 磁盘打爆、`cgroup` 脑裂或懒加载 `D` 态如何止血？ | 示意场景三例 + 四路定界树 + `12` 项清单 | `du -sh`、`lsof +L1`、`systemctl status` |

---

## 第 1 章 · OCI Image 规范与 OverlayFS 联合挂载内幕

敲下 `crictl pull` 拉取镜像时，落盘的是一组以加密哈希锁定的不可变数据块（Blobs）。理解这棵内容寻址有向无环图（Merkle DAG）如何映射为内核 OverlayFS 挂载栈，是排查容器存储膨胀与 I/O 毛刺的起点。

### 1.1 内容寻址 Merkle DAG：Manifest、Config、Digest 与 ChainID

OCI Image Format Specification `v1.1` 将镜像拆解为四类不可变对象，任意单比特篡改都会令顶层 `SHA-256` 摘要校验失败 [[1]](https://github.com/opencontainers/image-spec)：

1. **Image Index**：多架构入口，按 `os`/`architecture`（如 `linux/amd64`、`linux/arm64`）路由至对应平台的 Manifest 摘要。
2. **Image Manifest**：单平台清单，包含 `config` 描述符及自底向上排列的 `layers` 数组。其中记录的 `digest` 是层归档经 `gzip` 或 `zstd` 压缩后的 `SHA-256` 哈希，用于网络传输校验与仓库去重。
3. **Image Config**：记录默认 `Env`、`Cmd`、`User` 及核心数组 `rootfs.diff_ids`——按序保存每一层解压还原为原始未压缩 `tar` 流后的 `SHA-256` 哈希（`DiffID`） [[1]](https://github.com/opencontainers/image-spec)。
4. **Layer Blobs（`tar+gzip` / `tar+zstd`）**：文件系统增量归档，含新增修改文件及代表删除的 `.wh.<name>` 标记。

同时维护压缩态 `Digest` 与解压态 `DiffID` 的目的是实现「重压缩无关的本地快照复用」：同一份 `tar` 层无论用 `gzip` 还是 `zstd` 压缩，解压后的 `DiffID` 恒定不变。`containerd` 的 Content Store 按压缩态 `Digest` 存原始包，而 Snapshotter 按 `DiffID` 递推计算每一层叠加后的全局唯一身份 `ChainID` [[1]](https://github.com/opencontainers/image-spec) [[12]](https://github.com/containerd/containerd/blob/main/docs/content-flow.md)：

$$
\text{ChainID}(L_0) = \text{DiffID}(L_0), \qquad \text{ChainID}(L_k) = \text{SHA256}\big(\text{ChainID}(L_{k-1}) \mathbin{\Vert} \text{" "} \mathbin{\Vert} \text{DiffID}(L_k)\big)
$$

递推公式确保只有从基础层 $`L_0`$ 到第 $`k`$ 层前缀链完全一致的镜像，才共享同一个宿主机只读快照目录。这不仅消除了同单层异父层的目录污染，更让同节点上百个共享基础层的容器直接复用同一份内核 Page Cache 干净页 [[12]](https://github.com/containerd/containerd/blob/main/docs/content-flow.md)。

![OCI 镜像以 SHA-256 寻址构建 Merkle DAG，解包后按 ChainID 落盘复用](assets/12-overlayfs-oci-cri/fig-01.svg)

通过 `ctr` 指定 `k8s.io` 命名空间可直接观测只读层（`Committed`）与容器运行期独占可写层（`Active`）的父子链：

```bash
$ ctr -n k8s.io snapshots --snapshotter overlayfs ls | head -n 4
KEY                                   PARENT                                KIND
sha256:3b1a8c... (基础发行版 ChainID)                                        Committed
sha256:9f42d1... (业务依赖层 ChainID)  sha256:3b1a8c...                      Committed
c84d91a2e0...    (运行中容器沙箱 ID)   sha256:9f42d1...                      Active
```

### 1.2 OverlayFS 四目录联合挂载与 `40` 层冷负查找算术

自 Linux `3.18` 并入主线并演进至 Linux `6.6`，OverlayFS 架在宿主机 `XFS`/`ext4` 之上提供联合目录视图 [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。标准挂载参数包含四类目录：

```bash
mount -t overlay overlay \
  -o lowerdir=/snaps/40/fs:/snaps/39/fs:...:/snaps/1/fs,upperdir=/snaps/active/fs,workdir=/snaps/active/work \
  /run/containerd/io.containerd.runtime.v2.task/k8s.io/<cid>/rootfs
```

- **`lowerdir`（只读镜像层栈）**：冒号分隔的有序目录栈，最左侧优先级最高，内核 `OVL_MAX_STACK` 限制最多叠加 `500` 层。
- **`upperdir`（容器独占可写层）**：承接新建文件、Copy-up 修改副本与删除遮罩，随容器销毁一并回收。
- **`workdir`（原子暂存目录）**：必须与 `upperdir` 处于同一底层文件系统挂载点且为空目录，专供 Copy-up 写入临时文件后执行原子 `rename(2)`，防范崩溃残留半成品。
- **`merged`（统一根视图）**：供 `runc` 执行 `pivot_root` 的最终容器根目录，同名文件上层遮蔽下层，同名目录合并去重。

![OverlayFS 四目录联合挂载，40 层冷负查找在填满 dcache 前耗 100.0 μs](assets/12-overlayfs-oci-cri/fig-02.svg)

滥用 `Dockerfile` `RUN` 指令堆出数十层镜像时，最隐蔽的损耗在冷启动负查找（Negative Lookup）。动态链接器 `ld-linux.so` 或 Python `import` 按搜索路径探测大量不存在的候选文件时：热态命中宿主机 VFS `dcache`（含 Negative `dentry`）单次仅需约 `0.1 μs`；但在容器冷启动 `dcache` 填充前（或内存回收冲刷 Slab 后），内核 `ovl_lookup()` 必须自顶向下逐一穿透全部 `lowerdir` 层。用 `tools/arith.py` 复算 `40` 层 `lowerdir`、单层冷 `stat` 平均耗时 `2.5 μs` 时的负查找延迟：

```bash
$ python3 tools/arith.py overlay 40 2.5
cold lookup 100.0 us
```

$$
T_{\text{cold\_neg\_lookup}} = N_{\text{lower}} \times t_{\text{stat}} = 40 \times 2.5\ \mu\text{s} = 100.0\ \mu\text{s}
$$

单次负查找达 `100.0 μs`，意味着 AI 容器启动期若触发 `20,000` 次模块路径负探测，光逐层穿透就要干烧 `2.0 s` 内核态 CPU。生产镜像应合并构建指令，将总层数控制在 `15` 层以内。

### 1.3 三大生产性能杀手：Copy-up 整文件阻塞、Whiteout 遮罩与 XFS `ftype=1`

#### 杀手一：Copy-up 写时整文件同步拷贝陷阱

不同于 ZFS 或 LVM 快照的 `4 KiB` 块级写时拷贝，工作在 VFS 层的 OverlayFS 执行的是整文件粒度拉升（File-level Copy-up） [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。追踪内核 `fs/overlayfs/copy_up.c`：当进程对处于 `lowerdir` 的文件首次以写模式调用 `open(O_WRONLY | O_RDWR)`（或在未开 `metacopy=on` 时调用 `chmod`/`chown`/`touch`）时，内核在 `open()` 系统调用内加 `ovl_inode_lock` 同步挂起业务线程，先在 `workdir` 创建临时文件，在内核态将原文件从头到尾整块拷贝落盘后，再原子 `rename` 至 `upperdir` 并返回文件句柄 `fd`。

![修改 lowerdir 内 2 GiB 文件的 1 字节，open 系统调用同步阻塞整文件拷贝](assets/12-overlayfs-oci-cri/fig-03.svg)

若 `lowerdir` 含一个 `2 GiB` 的本地词表或 SQLite 库，业务仅拟改写其中 `1 字节`（`1 B`）或在启动脚本跑一句 `chown -R`：`upperdir` 会膨胀 `2 GiB` 独立物理副本（`20` 个 Pod 并发启动即占用 `40 GiB` 磁盘）；另一方面在限速 `500 MB/s` 的存储盘上，单次 `open()` 就会同步卡死 `4 s` 以上并塞满磁盘写队列。尽管 Linux `4.19+` 的 `metacopy=on` 可令纯权限修改只建元数据头节点 [[2]](https://docs.kernel.org/filesystems/overlayfs.html)，但只要写入 `1 B` 数据，整文件拉升依旧无法避免。铁律：数据库文件与高频滚动日志必须挂载 Volume 直通底层 `XFS`/`ext4`，走 `4 KiB` 页缓存原地写入绕开 OverlayFS。

#### 杀手二：Whiteout（字符设备 `0:0`）删除遮罩与 `redirect_dir=on`

容器执行 `rm` 删除下层文件时，OverlayFS 会在 `upperdir` 同路径下创建主次设备号皆为 `0`（`0:0`）的字符设备节点（Whiteout）遮蔽下层同名文件；删除重建整个目录则在 `upperdir` 目录写入扩展属性 `trusted.overlay.opaque = "y"` 屏蔽下层旧目录项 [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。针对跨层大目录 `mv` 改名返回 `EXDEV` 引发递归整目录拷贝的痛点，Linux `4.10+` 引入 `redirect_dir=on`，仅在 `upperdir` 新目录记录 `trusted.overlay.redirect` 指向下层原路径并在原位留 Whiteout，将重命名压回 $`O(1)`$ 元数据操作。

#### 杀手三：底层 XFS 缺失 `ftype=1` 支持

OverlayFS 识别目录项与 `0:0` Whiteout 字符设备重度依赖底层 `readdir` 直接返回 `struct dirent->d_type`。`XFS` 必须在 `mkfs.xfs` 格式化时开启 `ftype=1`（现代默认开启 CRC 的 V5 格式已强制启用）才会记录目录项类型 [[3]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)。若误用 `ftype=0` 的存量数据盘承载 `/var/lib/containerd`，内核将报 `overlayfs: upper fs needs to support d_type` 拒绝挂载或引发目录清理残留，且无法在线 `remount` 修复，唯有排空节点后以 `mkfs.xfs -n ftype=1` 重新格式化：

```bash
$ xfs_info /var/lib/containerd | grep ftype
naming   =version 2              bsize=4096   ascii-ci=0, ftype=1
```

---

## 第 2 章 · AI 时代 `20 GiB` 巨型镜像冷启动破局：按需懒加载演进

大模型在线推理镜像普遍打包了全套 CUDA、cuDNN、NCCL 与 PyTorch 算子库，解压体积常达 `20 GiB`。突发流量触发弹性扩容时，数十节点并发拉取解压立刻把容器冷启动拖进分钟级深渊。

### 2.1 `Slacker` 定律（仅 `6%` 有效读取）与全量 `tar.gz` 串行死结

USENIX FAST `2016` 经典论文 *Slacker* 基于 HelloBench 用 `blktrace` 追踪了 `57` 个 Docker Hub 容器镜像的块 I/O，揭示了两条关键规律 [[4]](https://www.usenix.org/conference/fast16/technical-sessions/presentation/harter)：拉取镜像包占容器启动耗时的 `76%`；容器从拉起到就绪平均仅实际读取镜像 `6.4%` 的数据。

受限于传统 `tar+gzip` 无末尾全局索引且 DEFLATE 滑动窗口不支持随机跳转解压，客户端必须等整层下载完毕并从头串行解压才能挂载 `lowerdir`。在 `500 MB/s` 仓库带宽与 NVMe 节点的示意估算下（仅 `20 GiB` 全量传输就需要约 `43 s`），一个 `20 GiB` AI 推理镜像走传统 `tar.gz` 全量拉取加串行解压耗时约 `78.0 s`；即便换用 `zstd:chunked` 并发解压，受全量传输拖累仍约 `46.5 s`，远超在线推理弹性扩容 `5.0 s` 目标线。

![容器启动平均仅读 6% 镜像数据，EROFS 内核态懒加载将 20 GiB 冷启动压至 3.2 s](assets/12-overlayfs-oci-cri/fig-04.svg)

### 2.2 三代按需拉取对比：eStargz、AWS SOCI 与 Dragonfly Nydus（`EROFS + fscache`）

将「全量拉完再跑」反转为「先挂载目录树秒级启动，缺页时按需拉块（Lazy Pulling）」，业界演化出三条技术路线：

- **路线 ① eStargz（兼容型分块 gzip）**：利用多个独立 `gzip` 成员流拼接仍合法的特性，按单文件或大文件分块独立压缩，在归档尾部追加 JSON 目录索引 TOC 并把启动热点 `6%` 文件前置 [[5]](https://github.com/containerd/stargz-snapshotter)。`stargz-snapshotter` 先用 HTTP `Range` 拉取尾部 TOC 在用户态挂载 FUSE 即可拉起容器（同口径 `20 GiB` 镜像示意估算就绪约 `8.6 s`），旧客户端亦可直接当普通 `tar.gz` 拉取。
- **路线 ② AWS SOCI（免转码外置 Span 索引）**：原镜像零改动，旁路扫描压缩流每隔默认 `4 MiB` 提取一次 `zlib` 窗口状态生成独立 SOCI Index 推送至仓库 [[6]](https://github.com/awslabs/soci-snapshotter)。`soci-snapshotter` 挂载 FUSE 后按需拉取目标 `4 MiB` Span 局部解压（同口径 `20 GiB` 镜像示意估算就绪约 `11.4 s`），适合存量镜像库平滑接入。
- **路线 ③ Dragonfly Nydus（`RAFS v6` + 内核态 `EROFS over fscache`）**：① 与 ② 均走用户态 FUSE，每次缺页需跨越 `2 次` 内核/用户态切换与内存拷贝，且 FUSE 守护进程一旦崩溃，容器读盘即刻报 `EIO` 暴毙。CNCF Dragonfly Nydus 在 `RAFS v6` 格式中抛弃了 `tar`，拆分为数 `MiB` 的 `EROFS` 元数据镜像头（Bootstrap）与按 `1 MiB` 定长切分去重的数据块层 [[7]](https://nydus.dev/)。配合 Linux `5.19+` 主线合入的 `EROFS over fscache`（Ondemand Read）机制 [[8]](https://docs.kernel.org/6.6/filesystems/erofs.html) [[9]](https://docs.kernel.org/6.6/filesystems/caching/cachefiles.html) [[22]](https://github.com/dragonflyoss/nydus/blob/v2.3.0/docs/nydus-fscache.md)：容器拉下几 `MiB` Bootstrap 即由内核原生挂载 `EROFS` 启动，冷块缺页经 `/dev/cachefiles` 唤醒用户态 `nydusd` 结合 Dragonfly P2P 机房局域网分发拉取对应 `1 MiB` 块，在同口径 `20 GiB` 镜像示意估算中可将冷启动压至约 `3.2 s`。一旦数据块落入本地 `cachefiles`，后续所有读取 `100%` 走内核态 Page Cache 直通路径，零上下文切换，且支持 `nydusd` 无损热升级。

![三种按需拉取方案对比：Nydus 凭 EROFS + fscache 消除 FUSE 上下文切换](assets/12-overlayfs-oci-cri/fig-05.svg)

### 2.3 按需拉取生产护栏：后台异步预热、热恢复与底座豁免

懒加载把启动前拉取风险延后到了运行期缺页路径。若源站断网或守护进程失联，容器 `mmap` 读冷页将陷入不可中断睡眠（`D` 状态）或报 `EIO`。生产必须配齐三道护栏：
1. **开启受控后台预取（fscache 模式 `prefetch_config.enable = true`，FUSE 模式 `fs_prefetch.enable = true`）**：容器秒级就绪接客后，按设定的带宽上限（如 `150 MB/s`）在后台把剩余块静默拉齐落盘（以 `20 GiB` 剩余 `94%` 计，未压缩直传需约 `2.2` 分钟），消除数小时后远端冷缺页风险 [[7]](https://nydus.dev/)；
2. **守护进程防杀与故障恢复**：为 `nydusd` 配置 `OOMScoreAdjust=-900`、`Restart=always`，并在 `nydus-snapshotter` 中启用 `recover_policy = "failover"` 故障恢复与热升级能力 [[7]](https://nydus.dev/) [[9]](https://docs.kernel.org/6.6/filesystems/caching/cachefiles.html)；
3. **系统底座组件禁用懒加载**：CNI、CSI 与节点监控 `DaemonSet` 必须用全量解压镜像，避免网络故障自愈时因 CNI 自身缺页拉不到镜像而死锁。

---

## 第 3 章 · 从 `dockershim` 退场到 `CRI -> containerd -> shim -> runc` 全链路解剖

自 Kubernetes `1.24` 正式移除 `dockershim` 后 [[10]](https://kubernetes.io/blog/2022/02/17/dockershim-faq/)，`kubelet` 经 `/run/containerd/containerd.sock` 直接调用 CRI 的 `ImageService` 与 `RuntimeService` 两组 gRPC 接口驱动 `containerd` [[11]](https://kubernetes.io/docs/concepts/containers/cri/)。但要读懂宿主机进程树，核心在于回答：为什么宿主机上搜不到常驻的 `runc`，却为每个 Pod 留着一个 `containerd-shim-runc-v2`？

### 3.1 守护进程无关化：为什么 `runc` 创完即退，而 `shim-runc-v2` 常驻？

若让 `containerd` 主守护进程直接做所有业务容器的父进程，一旦执行 `systemctl restart containerd` 升级版本，父进程关闭 stdio 管道读端会令写日志的容器立刻收到 `SIGPIPE` 而退出，且容器退出码（`SIGCHLD`）会丢失。`containerd` Runtime `v2` 用「常驻轻量垫片 `shim` + 瞬态初始化器 `runc`」解开了这一耦合 [[13]](https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md)：

![runc 创完容器即退出，每 Pod 常驻 shim 进程使重启 containerd 零杀容器](assets/12-overlayfs-oci-cri/fig-06.svg)

1. **拉起每 Pod 独占 `shim`**：收到 `RunPodSandbox` 后，`containerd` 挂载好快照并启动独立的 `containerd-shim-runc-v2` 进程（同 Pod 内 Pause 与多业务容器共享同一 `shim`，常驻 RSS 仅约 `8~12 MiB`，以轻量 `ttrpc` 通信）[[13]](https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md)。
2. **`setsid` 脱离与 `subreaper` 声明**：`shim` 建立独立会话脱离 `containerd` 进程组，调用 `prctl(PR_SET_CHILD_SUBREAPER, 1)` 声明接管名下一切孤儿子孙进程，并写出 OCI Bundle 标准文件 `config.json` [[14]](https://github.com/opencontainers/runtime-spec)。
3. **瞬态 `runc` 组装内核边界后即刻退出**：`shim` 调用 `runc create`。因 Go 运行时多线程禁止直接调用 `setns(CLONE_NEWNS)`，`runc` 先借内置纯 C 跳板模块 `nsexec` 在单线程期按配置 `clone()` 出新建 Namespace（或 `setns()` 加入已有沙箱 Namespace）的子进程、绑入 cgroups、执行 `pivot_root(2)` 切根并挂起在 `exec.fifo` 管道上，随后外层 `runc` 进程直接 `exit(0)` 退出 [[15]](https://github.com/opencontainers/runc)。
4. **父进程过继与无损热升级**：因 `shim` 设有 `subreaper`，容器进程自动过继为 `shim-runc-v2` 的直接子进程；`shim` 触发 `runc start` 放行 `execve()` 跑起业务主程序，持续持有容器 stdio FIFO 管道并收割 `SIGCHLD` 留存退出码。此时即便重启 `containerd`，`shim` 与业务容器丝毫无损，新 `containerd` 启动后重连 `/run/containerd/...` 下的 `ttrpc` Socket 即可恢复管控 [[13]](https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md)：

```bash
$ pstree -ps $(pgrep -f containerd-shim-runc-v2 | head -n 1)
systemd(1)───containerd-shim(18420)─┬─pause(18448)
                                    └─python3(18492)───{python3}(18515)
```

### 3.2 OCI `config.json` 契约与低层运行时选型：`runc` vs `youki` vs `crun`

OCI Runtime Spec `v1.2` 将高低层运行时的边界固化为磁盘上的 `rootfs/` 目录与 `config.json` [[14]](https://github.com/opencontainers/runtime-spec)：

```json
{
  "ociVersion": "1.2.0",
  "process": { "user": { "uid": 1000, "gid": 1000 }, "args": ["/usr/bin/python3", "app.py"] },
  "root": { "path": "rootfs", "readonly": true },
  "linux": {
    "cgroupsPath": "kubepods-burstable-pod8f2c.slice:cri-containerd:a91b3e...",
    "resources": { "memory": { "limit": 8589934592 }, "cpu": { "quota": 400000, "period": 100000 } },
    "namespaces": [
      { "type": "pid" }, { "type": "mount" }, { "type": "cgroup" },
      { "type": "network", "path": "/var/run/netns/cni-4d189f..." }
    ]
  }
}
```

未带 `path` 的名字空间由低层运行时 `clone()` 新建；带 `path` 的 `network` 则调用 `setns()` 加入同 Pod 沙箱网络。遵循同一份 `config.json`，生产可按场景通过 `RuntimeClass` 切换三代低层运行时：
- **`runc`（Go + C `nsexec`）**：OCI 标准参考实现 [[15]](https://github.com/opencontainers/runc)，因 Go 运行时初始化与 C 跳板重执行开销，在 `youki` 官方创建至销毁基准中 `runc 1.1.7` 均值为 `224.6 ms`（`crun` 官方 100 次 `/bin/true` 基准为 `3.34 s`，均约 `33.4 ms`/次）。
- **`youki`（Rust）**：CNCF Sandbox 项目，编译期保障内存安全且零 GC 负担 [[17]](https://github.com/youki-dev/youki)，在官方同口径创建至销毁基准中 `youki 0.3.3` 均值为 `111.5 ms`（约为 `runc` 耗时的一半）。
- **`crun`（纯 C）**：零语言运行时负担，直接调用 `clone3()`、`pivot_root()` 与 eBPF 加载 [[16]](https://github.com/containers/crun)，官方 100 次 `/bin/true` 基准总耗时 `1.69 s`（约 `16.9 ms`/次，较 `runc` 缩短 `49.4%`），`youki` 同口径基准均值为 `47.3 ms`，并可在 `512 KiB` 内存限制下成功拉起容器（`runc` 在 `4 MiB` 限制下失败），是高密与低内存节点的极速首选。

![三代 OCI 低层运行时公开基准对比：crun 纯 C 实现将创建耗时压至 runc 的一半以下](assets/12-overlayfs-oci-cri/fig-07.svg)

---

## 第 4 章 · Kubelet PLEG `NotReady` 经典故障全拆解

节点突然掉线变为 `NotReady`，`kubectl describe node` 报出：

```text
KubeletNotReady: PLEG is not healthy: pleg was last seen active 3m2s ago; threshold is 3m0s
```

盲目执行 `systemctl restart kubelet` 往往不到 `5` 分钟再次复发。拆开 Kubelet `pkg/kubelet/pleg` 源码即可看出：线上绝大多数 PLEG 超时根因在下层存储 I/O、CNI 或内核锁阻塞了 CRI 响应，而非 Kubelet 自身代码缺陷 [[18]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)。

### 4.1 Generic PLEG 源码机制：每 `1 s` 全量轮询与 `180 s`（`3m0s`）红线

为向 `syncLoop` 提供容器启停状态变迁事件，`GenericPLEG` 启动独立后台协程，在 Kubelet 默认实现（`pkg/kubelet/kubelet.go`）中按固定周期 `1 s` 循环执行 `relist()`，硬性健康阈值为 `relistThreshold = 3m0s`（`180 s`）（架构设计见 [[18]](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)）：

```go
const relistThreshold = 3 * time.Minute // 180 s (3m0s) 健康红线
func (g *GenericPLEG) Healthy() (bool, error) {
    elapsed := g.clock.Since(g.getRelistTime())
    if elapsed > relistThreshold {
        return false, fmt.Errorf("pleg was last seen active %v ago; threshold is %v", elapsed, relistThreshold)
    }
    return true, nil
}
```

每次 `relist()` 串行执行四步：① 同步调 CRI `ListPodSandbox` 与 `ListContainers` 拉取全量状态（健康百 Pod 节点耗时 `<50 ms`）；② 与上次缓存 `podRecords` 比对状态差异；③ 对状态变迁的 Pod 逐一调 CRI `PodSandboxStatus` / `ContainerStatus`（`Inspect`）生成生命周期事件；④ 唯有全部 CRI 调用返回后，才在函数末尾刷新 `relistTimestamp` 时间戳。

![Generic PLEG 阻塞超 180 s 即判节点 NotReady，Evented PLEG 靠事件流破局](assets/12-overlayfs-oci-cri/fig-08.svg)

对照上图 `0`～`200` 秒时间轴（刻度 `0`、`30`、`60`、`120`、`180`、`200` 秒）：稳态窗口每 `1 s` 轮询在 `<50 ms` 内完成；一旦 `t = 0 s` 底层拥塞挂住某次 CRI 调用，到 `120 s` 触发单次请求超时（默认 `--runtime-request-timeout=2m0s`）后若后续排队请求继续受阻，累计满 `180 s`（`3m0s`）即令 `Healthy()` 返回 `false` 置节点 `NotReady`，诱发控制面驱逐雪崩。

### 4.2 阻塞 CRI 响应的五大底层真凶与 Evented PLEG（`KEP-3386`）

顺着 `/run/containerd/containerd.sock` 向下定界，卡死 PLEG 的五大真凶依次为：
1. **慢盘 I/O 与大镜像解压饥饿（首位主因）**：并发解压 `20 GiB` 镜像或触发大文件 Copy-up 打满磁盘队列（`%util = 100%`），阻塞 `containerd` 内部 BoltDB（`meta.db`）带 `fsync` 的写事务与全局元数据读写锁；
2. **CNI 插件死锁或 IPAM 超时**：CNI 进程苦等宿主机 `/run/xtables.lock` 锁或远端 IPAM 超时，耗尽沙箱操作协程；
3. **VFS `namespace_sem` 与 `mountinfo` 挂载风暴**：错误 `MS_SHARED` 传播衍生数万条挂载项（见 `SYS-10`），令挂载与解析全面排队；
4. **僵尸满池或 `D` 态进程锁死 `runc state`**：容器卡在损坏挂载点持 `inode` 锁进入 `D` 态，连带挂死 `shim` 派生的状态探测；
5. **高密轮询 CPU 税**：单机数百容器下每 `1 s` 全量序列化列表持续空耗 CPU。

为此，Kubernetes 提出了 Evented PLEG（`KEP-3386`，需 `containerd 1.7+` 提供 `GetContainerEvents` gRPC 流）[[19]](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/3386-kubelet-evented-pleg)：该特性在 `v1.26` 引入 Alpha、`v1.27` 试升 Beta（默认关闭）时曾将兜底 `relist()` 周期放宽至 `300 s`，但 `v1.30` 因静态 Pod 故障回退至 Alpha；`v1.37` 起设计进一步收窄，仅在收到容器终止事件时请求对受影响 Pod 立即 `relist`，不再拉宽全局轮询周期，也不再承诺降低稳态轮询 CPU。但须谨记：若慢盘彻底锁死 `containerd` 致使事件流中断且 `300 s` 兜底亦超时，节点仍会报障，存储隔离依然不可或缺。

---

## 第 5 章 · 典型故障复盘：磁盘打爆、`SystemdCgroup` 脑裂与懒加载挂死

### 5.1 【示意】容器在 `upperdir` 狂写未轮转日志叠加大文件 Copy-up，打爆磁盘诱发 PLEG 雪崩

- **现象**：晚高峰 `14` 台节点先后报 `DiskPressure` 与 `PLEG is not healthy (threshold is 3m0s)` 掉入 `NotReady`。
- **根因还原**：新上线服务镜像含 `2 GiB` 词表文件，启动脚本执行 `chmod`（节点未开 `metacopy=on`），同机 `8` 个副本同时触发 Copy-up 占用 `16 GiB` 磁盘并打满写带宽；同时框架异常打开未挂卷的 `/app/logs/debug.log`，大量日志直写 `upperdir`，`25` 分钟内将系统盘（`nodefs` 与 `imagefs` 共盘）推至 `85%` 使用率（触发 `imagefs.available<15%` 驱逐；默认 `nodefs.available` 硬阈值为 `<10%`）[[21]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。ImageGC 并发 `unlink` 叠加脏页回写令磁盘 `await` 升至 `420 ms`，实测 `crictl ps` 延迟达 `38 s`（远超 `>2 s` 异常线），满 `180 s` 击穿 PLEG。值班员进容器 `rm` 日志后因进程未关句柄（`deleted` 态），空间分毫未释。
- **止血与治本**：急救时从宿主机定位 `/proc/<pid>/fd/<n>` 执行 `: > /proc/<pid>/fd/<n>` 截断释放或重启 Pod；长期实行系统盘 `nodefs` 与 `/var/lib/containerd`（`imagefs`）双盘物理隔离 [[21]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)，默认开启 `readOnlyRootFilesystem: true`，写目录显式挂带 `sizeLimit` 的 `emptyDir` 并设 `ephemeral-storage` 限额。

### 5.2 【示意】升级 `containerd` 误配 `SystemdCgroup = false`，引发 cgroup 双轨脑裂与驱逐风暴

- **现象**：Ubuntu `22.04`（`systemd` + cgroups v2）节点升级 `containerd` 后爆发无差别驱逐风暴，`kubectl top pod` 显示所有新容器资源占用恒为 `0m / 0Mi`。
- **根因还原**：以 `systemd` 为 `PID 1` 的节点必须遵守 cgroup 单一写入者原则 [[20]](https://kubernetes.io/docs/setup/production-environment/container-runtimes/#cgroup-drivers)。Kubelet 配了 `cgroupDriver: systemd`，但升级脚本用 `containerd config default` 生成的配置默认 `SystemdCgroup = false`。宿主机 `/sys/fs/cgroup` 随即分裂为双轨目录：Kubelet 监控的 `kubepods.slice/...` 空无一物（读出 `0 B`），而 `containerd` 实际把进程塞进了裸 `cgroupfs` 路径吃掉 `60 GiB` 内存。当整机可用内存跌破硬驱逐线时，Kubelet 按全 `0` 统计盲目误杀核心 Pod，且 `systemctl daemon-reload` 会随时重置裸 cgroup 配额。
- **止血与治本**：先 `kubectl cordon && kubectl drain` 排空节点，将 `/etc/containerd/config.toml` 中 `SystemdCgroup = true` 与 Kubelet 对齐后再依次重启 `containerd` 与 `kubelet`，纳入节点准入强校验 [[20]](https://kubernetes.io/docs/setup/production-environment/container-runtimes/#cgroup-drivers)。

### 5.3 【示意】按需懒加载守护进程被杀且未开异步预取，致推理容器读页报 `EIO` 与 `D` 态挂死

- **现象**：`20 GiB` 推理容器借懒加载实现 `3.2 s` 极速扩容，但运行 `12` 小时后偶发小语种请求时，进程集体卡入 `D` 状态或抛 `Input/output error (EIO)` 崩溃，`kill -9` 无法回收。
- **根因还原**：节点未开启后台预取（`prefetch_config.enable = false` / `fs_prefetch.enable = false`），`94%` 冷算子与字库仍留在远端仓库；同时用户态守护进程（FUSE / `nydusd`）被关在仅 `256 MiB` 的狭小 cgroup 中，内存打满后陷入僵死或遭 OOM 击杀且无热恢复。此后旧容器 `dlopen()` 触发冷页缺页：若守护进程已退出并关闭设备，断开的 FUSE 或置 `CACHEFILES_DEAD` 的 `/dev/cachefiles` 会直接返回 `EIO`（代码页缺页则抛 `SIGBUS`）；若守护进程尚未退出而持续无响应，则读请求卡在 `/dev/cachefiles` 按需读队列陷入 `D` 态 [[9]](https://docs.kernel.org/6.6/filesystems/caching/cachefiles.html)。
- **止血与治本**：将 `nydusd` 置于 `system.slice`（设 `OOMScoreAdjust=-900`、`2 GiB` 余量并配 `recover_policy = "failover"`），同时开启 `prefetch_config.enable = true`（FUSE 模式为 `fs_prefetch.enable = true`）让全量镜像块在后台尽快于本地 NVMe 闭环落盘。

![节点磁盘打满、容器卡 D 态与 PLEG NotReady 四路排障定界树](assets/12-overlayfs-oci-cri/fig-09.svg)

---

## 第 6 章 · Runbook：OverlayFS 膨胀、CRI 阻塞与 PLEG NotReady 排障清单

遇到节点报 `PLEG is not healthy`、`DiskPressure` 或容器卡死时，按四路定界树依次执行以下 `12` 项量化检查：

- [ ] **1. 实测 CRI 响应延迟定界阻塞层**：执行 `time crictl ps >/dev/null` 与 `time crictl info >/dev/null`。判据：正常应 `<50 ms`；若 `>2 s` 或超时，严禁盲目重启 `kubelet`，立即排查 `containerd` 磁盘与锁阻塞。
- [ ] **2. 联查双端日志锁定超时 RPC**：执行 `journalctl -u kubelet -u containerd --since "10 minutes ago" | grep -E "PLEG|deadline|timeout|bolt"`。判据：区分卡在 `RunPodSandbox`（查 CNI 与 `xtables.lock`）、`PullImage`（查解压 I/O）或 `PodSandboxStatus`。
- [ ] **3. 核验底层 XFS `ftype=1` 属性**：执行 `xfs_info /var/lib/containerd | grep ftype`。判据：必须为 `ftype=1`；若为 `ftype=0`，立即排空节点并以 `mkfs.xfs -n ftype=1` 重新格式化。
- [ ] **4. 巡检 `nodefs` / `imagefs` 容量与 inode 水位**：执行 `df -h / /var/lib/containerd` 与 `df -i / /var/lib/containerd`。判据：使用率超 `85%` 即触发驱逐与 GC 抖动；强制将 `/var/lib/containerd` 独立分盘挂载。
- [ ] **5. 定位打爆 `upperdir` 的容器与未释放 `deleted` 句柄**：执行 `du -sh /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots/*/fs 2>/dev/null | sort -hr | head -n 5` 反查容器，并跑 `lsof +L1 | grep containerd`。判据：单容器可写层超 `2 GiB` 时截断清理日志并改挂 Volume。
- [ ] **6. 排查慢盘队列饱和与 Copy-up 写放大**：执行 `iostat -xz 1 5` 与 `pidstat -d 1 3`。判据：若 `%util > 90%` 且 `w_await > 50 ms`，定位大镜像解压或 `ovl_copy_up` 进程，开启 `metacopy=on` 并限制并发解压速率。
- [ ] **7. 强校验 `SystemdCgroup` 驱动一致性**：比对 `/var/lib/kubelet/config.yaml` 的 `cgroupDriver` 与 `/etc/containerd/config.toml` 的 `SystemdCgroup`。判据：`systemd` 节点两端必须统一开启 `SystemdCgroup = true`；修正前须先 `cordon + drain` 节点。
- [ ] **8. 审计镜像 `lowerdir` 层数防冷查找退化**：执行 `crictl inspecti <image> | jq '.info.imageSpec.rootfs.diff_ids | length'`。判据：构建层数控制在 `15` 层内，禁止超过 `40` 层（防冷负查找 `100.0 μs` 穿透开销，内核上限 `500` 层）。
- [ ] **9. 巡检孤儿 `shim-runc-v2` 内存与挂载表规模**：执行 `ps -eo pid,rss,cmd | grep containerd-shim-runc-v2` 与 `wc -l /proc/1/mountinfo`。判据：单 `shim` 正常 RSS 约 `8~12 MiB` 且总数匹配存活 Pod 数；`mountinfo` 超 `2000` 行时排查挂载传播泄漏。
- [ ] **10. 守护懒加载守护进程与 `D` 态读页队列**：执行 `systemctl status nydusd` 与 `ps -eo pid,stat,wchan:24,comm | awk '$2~/^D/'`。判据：若卡在 `cachefiles_ondemand_read` 或 FUSE 等待，立即恢复守护进程并核实开启 `prefetch_config.enable = true`（FUSE 模式为 `fs_prefetch.enable = true`）。
- [ ] **11. 加固低层 OCI 运行时版本与 `crun` 提速**：执行 `runc --version`（或 `crun --version`）。判据：强制 `runc >= 1.1.12`（免疫 `CVE-2024-21626`）；高密短命沙箱节点可配置 `crun` 降低容器创建延迟与内存门槛（官方 100 次 `/bin/true` 基准耗时较 `runc` 缩短 `49.4%`）。
- [ ] **12. 评估 Evented PLEG 与只读根视图基线**：确认集群版本与 `EventedPLEG` 特性门控阶段（`v1.30` 起已回退为 Alpha 且默认关闭，生产慎用），并通过准入策略默认要求无状态 Pod 设置 `readOnlyRootFilesystem: true` 与 `ephemeral-storage` 配额。

---

## 延伸阅读

- 📎 [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：深入 VFS `dcache`、Page Cache 共享与脏页回写阻塞机制。
- 📎 [SYS-10｜容器运行时｜Namespace 视图隔离：PID 1 信号与僵尸、Mount 传播风暴与名字空间泄露](./10-linux-namespaces.md)：衔接 `pivot_root` 切根、`MS_SHARED` 传播风暴与 `runc` 句柄安全边界。
- 📎 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md)：剖析 `systemd` 单一写入者原则下的 cgroups v2 切片树与块 I/O 限流。
- 📎 [SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)：看 Kata 与 Firecracker 如何基于 `shim-v2` 协议把低层运行时替换为微虚机沙箱。
- 📎 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](./15-kubelet-qos-eviction.md)：详解 Kubelet `nodefs` / `imagefs` 驱逐判据与内存 `WorkingSet` 水线。
- 📎 [SYS-17｜集群与混部｜云原生存储栈：CSI 挂载生命周期、本地 NVMe RAID0、分布式存储元数据与 I/O 隔离](./17-cloud-native-storage.md)：展开有状态负载挂载 CSI Volume 绕过 OverlayFS 后的完整存储栈。
- 📎 [`SRE-Network` NET-14｜容器网络与 CNI 数据面](https://zyaochen.github.io/sre-network/14-container-cni/)：跨书补齐 `RunPodSandbox` 调用 CNI 配置网卡与路由的完整网络路径。

## 参考文献

[1] Open Container Initiative. OCI Image Format Specification v1.1 (2024) [https://github.com/opencontainers/image-spec](https://github.com/opencontainers/image-spec)

[2] Linux Kernel Organization. Overlay Filesystem Documentation (Documentation/filesystems/overlayfs.rst, Linux 6.6, 2024) [https://docs.kernel.org/filesystems/overlayfs.html](https://docs.kernel.org/filesystems/overlayfs.html)

[3] Linux man-pages Project. mkfs.xfs(8) — Construct an XFS Filesystem (ftype Naming Option) [https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)

[4] Tyler Harter, Brandon Salmon, Rose Liu, Andrea C. Arpaci-Dusseau, and Remzi H. Arpaci-Dusseau. Slacker: Fast Distribution with Lazy Docker Containers (USENIX FAST, 2016) [https://www.usenix.org/conference/fast16/technical-sessions/presentation/harter](https://www.usenix.org/conference/fast16/technical-sessions/presentation/harter)

[5] containerd Authors. Stargz Snapshotter and eStargz Image Format for Lazy Pulling (GitHub, 2024) [https://github.com/containerd/stargz-snapshotter](https://github.com/containerd/stargz-snapshotter)

[6] AWS Open Source. Seekable OCI (SOCI) Snapshotter: Lazy Loading Container Images without Format Conversion (GitHub, 2024) [https://github.com/awslabs/soci-snapshotter](https://github.com/awslabs/soci-snapshotter)

[7] CNCF Dragonfly Project. Nydus Image Service — RAFS v6 Format and On-Demand Container Image Acceleration (2024) [https://nydus.dev/](https://nydus.dev/)

[8] Linux Kernel Organization. EROFS — Enhanced Read-Only File System (Documentation/filesystems/erofs.rst, Linux 6.6) [https://docs.kernel.org/6.6/filesystems/erofs.html](https://docs.kernel.org/6.6/filesystems/erofs.html)

[9] Linux Kernel Organization. Cache on Already Mounted Filesystem — On-demand Read Mode (Documentation/filesystems/caching/cachefiles.rst, Linux 6.6) [https://docs.kernel.org/6.6/filesystems/caching/cachefiles.html](https://docs.kernel.org/6.6/filesystems/caching/cachefiles.html)

[10] Kubernetes Authors. Dockershim Removal FAQ and Runtime Migration in Kubernetes v1.24 (2022) [https://kubernetes.io/blog/2022/02/17/dockershim-faq/](https://kubernetes.io/blog/2022/02/17/dockershim-faq/)

[11] Kubernetes Documentation. Container Runtime Interface (CRI) [https://kubernetes.io/docs/concepts/containers/cri/](https://kubernetes.io/docs/concepts/containers/cri/)

[12] containerd Authors. Content Flow — Content Store and Snapshotter Unpacking Guide (GitHub) [https://github.com/containerd/containerd/blob/main/docs/content-flow.md](https://github.com/containerd/containerd/blob/main/docs/content-flow.md)

[13] containerd Authors. Runtime v2 (containerd-shim-runc-v2) Architecture and Shim API Specification (GitHub, 2024) [https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md](https://github.com/containerd/containerd/blob/main/core/runtime/v2/README.md)

[14] Open Container Initiative. OCI Runtime Specification v1.2 — Bundle and config.json Schema (2024) [https://github.com/opencontainers/runtime-spec](https://github.com/opencontainers/runtime-spec)

[15] Open Container Initiative. runc — CLI Tool for Spawning and Running Containers According to the OCI Specification (GitHub, 2024) [https://github.com/opencontainers/runc](https://github.com/opencontainers/runc)

[16] Giuseppe Scrivano & Containers Organization. crun — A Fast and Low-Memory Footprint OCI Container Runtime Written in C (GitHub, 2024) [https://github.com/containers/crun](https://github.com/containers/crun)

[17] Youki Authors. youki — A Container Runtime Written in Rust Implementing the OCI Runtime Spec (CNCF Sandbox, 2024) [https://github.com/youki-dev/youki](https://github.com/youki-dev/youki)

[18] Dawn Chen & Yu-Ju Hong (Kubernetes SIG-Node). Kubelet: Pod Lifecycle Event Generator (PLEG) Design Proposal (2015) [https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md](https://github.com/kubernetes/design-proposals-archive/blob/main/node/pod-lifecycle-event-generator.md)

[19] Peter Hunt, Harshal Patil & HirazawaUi (Kubernetes SIG-Node). KEP-3386: Kubelet Evented PLEG for Better Performance (2022–2026) [https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/3386-kubelet-evented-pleg](https://github.com/kubernetes/enhancements/tree/master/keps/sig-node/3386-kubelet-evented-pleg)

[20] Kubernetes Documentation. Container Runtimes — Configuring the systemd Cgroup Driver (2024) [https://kubernetes.io/docs/setup/production-environment/container-runtimes/#cgroup-drivers](https://kubernetes.io/docs/setup/production-environment/container-runtimes/#cgroup-drivers)

[21] Kubernetes Documentation. Node-Pressure Eviction — nodefs vs imagefs Thresholds and Ephemeral Storage (2024) [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

[22] CNCF Dragonfly Project. Nydus EROFS fscache User Guide (v2.3.0) [https://github.com/dragonflyoss/nydus/blob/v2.3.0/docs/nydus-fscache.md](https://github.com/dragonflyoss/nydus/blob/v2.3.0/docs/nydus-fscache.md)

---

上一篇：[SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](./11-cgroups-v2-psi.md) · [目录](./README.md) · 下一篇：[SYS-13｜容器运行时｜强隔离与安全沙箱：seccomp/Landlock、gVisor、Kata 与 Firecracker 微虚机](./13-sandbox-microvm.md)
