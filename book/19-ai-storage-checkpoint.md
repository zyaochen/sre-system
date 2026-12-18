# SYS-19｜AI 系统｜AI 存储与 Checkpoint 工程：数据供给瓶颈、GPUDirect Storage 与百 GB 秒级落盘

> 千卡至万卡级 AI 集群同时发起权重冷加载、千万碎文件预训练供给、KV Cache 细粒度卸载与 TB 级同步 Checkpoint 写入；四类 I/O 撞上传统 CPU 与内核 Page Cache 路径时，会引发缺页 `D` 状态卡死、元数据锁拥堵或长达 `44.80 s` 的全集群落盘空转。
> 本文围绕 Linux `6.6` 存储栈、GPUDirect Storage（`cuFile`/`nvidia-fs.ko`）、Young-Daly 容错算术与并行文件系统（Lustre 与开源 `3FS`），拆解从内核直通路径到两阶段秒级异步落盘的工程方案。文中公开资料核对于 2026 年 12 月。

## 核心结论

- **AI 四阶段 I/O 的粒度横跨五个数量级，单一通用 NAS 在千卡并发下极易触发瓶颈或故障**。权重冷加载要求单机 `> 20 GB/s` 广播读。预训练供给需把 `1000 万` 级碎文件转为 `2–8 MiB` 顺序流，防止 GPU SM 跌至 `0%` [[4]](https://ieeexplore.ieee.org/document/9005703)。长上下文 KV Cache 卸载强调低时延细粒度随机读写与跨层复用 [[8]](https://www.usenix.org/conference/fast25/presentation/qin)，本地闪存层工程上常以 `16–256 KiB` 粒度、`p99 < 2 ms` 为目标。分布式 Checkpoint 则在数秒内突发倾泻数 TB 纯写流量 [[17]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng) [[21]](https://arxiv.org/abs/2407.21783)。
- **`safetensors` 零拷贝 `mmap` 在本地 NVMe 上秒级就绪，直挂慢速远端网络盘却会诱发主线程缺页 `D` 状态冻结**。`mmap` 仅创建 `vm_area_struct`，访问权重触发主缺页异常（Major Page Fault）同步拉取远端块 [[2]](https://huggingface.co/docs/safetensors/index) [[3]](https://docs.kernel.org/mm/index.html)，还会将 `140 GB`（约 `130.4 GiB`）文件页塞进容器页缓存引发内存回收抖动。
- **GPUDirect Storage（GDS）借 `nvidia-fs.ko` 与 PCIe P2P DMA 消除主存双拷贝，将单机 `8×NVMe` 读吞吐从 `24.0 GB/s` 翻倍至 `56.0 GB/s`**。传统路径横穿 `2` 次主存并吃满 `16–32` 颗 CPU 核；GDS 经 PCIe Switch 向 GPU `BAR1` 窗口发起 `1` 次 DMA 直写，CPU 开销压至 `< 4` 核且零页缓存污染 [[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html)，但强依赖 `iommu=pt`、关闭桥接 ACS 与 `4 KiB` `O_DIRECT` 对齐 [[12]](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html)。
- **`70B` 混合精度单次全量状态达 `1120.0 GB`（`1043.1 GiB`），万卡 `MTBF` 坍缩迫使落盘转向两阶段异步架构**。按 `16 B/param` 核算，同步写 `25 GB/s` 存储需干等 `44.80 s`；单机 `MTBF = 43800 h`（`5 年`）扩至 `1024` 与 `16384` 节点时，集群 `MTBF` 降至 `42.77 h` 与 `2.67 h` [[15]](https://doi.org/10.1016/j.future.2004.11.016) [[21]](https://arxiv.org/abs/2407.21783)。采用「HBM → Host Pinned DRAM 秒级 D2H 快照 + 后台 `O_DIRECT` 异步刷盘」可将停顿压至 `1.80 s`（`< 2 s`）[[1]](https://www.usenix.org/conference/fast21/presentation/mohan) [[18]](https://pytorch.org/docs/stable/distributed.checkpoint.html)，令 `16384` 节点综合算力损耗从 `15.79%` 降至 `2.50%`。
- **高性能 AI 存储（Lustre / `3FS`）遵循「元数据解耦 + 放弃客户端页缓存 + RDMA 直连全闪存」**。`3FS` 借助 `FUSE + USRBIO`、`200–400 Gbps` RDMA 与 CRAQ 链式复制直写 NVMe [[20]](https://github.com/deepseek-ai/3FS)，配合条带均衡规避单存储目标（OST）满盘拖垮全局的木桶效应 [[19]](https://doc.lustre.org/lustre_manual.xhtml)。

本文把全书四个核心维度落到 AI 存储与容错链路：执行与调度追踪主线程在远端 `mmap` 缺页、CPU 解码满载与同步 `torch.save` 中切入 `D` 状态或拖空 GPU SM 的时机（见 [SYS-02](./02-process-scheduler.md)）。地址与容量核算权重页缓存、Pinned Memory 水线及 `16 B/param` 训练态体积（见 [SYS-03](./03-virtual-memory-oom.md)、[SYS-18](./18-ai-node-architecture.md)）。持久化与吞吐打通 `cuFile` P2P DMA、条带化与异步落盘公式（见 [SYS-04](./04-vfs-block-nvme.md)、[SYS-17](./17-cloud-native-storage.md)）。隔离与防护落地元数据限流、ACS/IOMMU 校验、超时隔离与 12 步 Runbook（见 [SYS-20](./20-gpu-cluster-sre.md)）。

![AI 四阶段 I/O 极性迥异，单一通用 NAS 无法兼顾](assets/19-ai-storage-checkpoint/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与硬件原语 | 首选观测工具 |
|---|---|---|---|
| 第 1 章 · 四阶段异构 I/O 画像 | 为什么通用 NAS 一上千卡就卡死或令 SM 跌零？ | `safetensors` `mmap`、WebDataset、DALI、KV 三级卸载 | `nvidia-smi dmon`、`mpstat`、`iostat -xz` |
| 第 2 章 · GPUDirect Storage | `8×NVMe` 为何跑不满？GDS 怎样消除主存双拷贝？ | `cuFile`、`nvidia-fs.ko`、GPU `BAR1`、PCIe P2P DMA | `gdscheck -p`、`gdsio`、`lspci -vvv` |
| 第 3 章 · Checkpoint 与异步落盘 | `70B` 落盘停多久？万卡多久存一次最省算力？ | `16 B/param`、Young-Daly 公式、Pinned DRAM 快照 | `tools/arith.py`、PyTorch DCP 埋点 |
| 第 4 章 · 并行与全闪存 AI 存储 | Lustre 与 `3FS` 如何抗住 TB/s 并发与容量偏斜？ | MDS/OST 分离、条带化、`USRBIO`、CRAQ 链式复制 | `lfs df -h`、`lfs getstripe`、RDMA 计数 |
| 第 5–6 章 · 故障复盘与 Runbook | 如何 5 分钟切分数据断供、GDS 退化与慢盘超时？ | 三起典型故障还原、12 条量化检查单 | `/proc/<pid>/stack`、`biolatency`、`dmesg` |

## 第 1 章 · AI 四阶段异构 I/O 画像：为什么通用 NAS 在万卡面前迅速失稳

传统数据库以平稳读写比例和固定块大小（`4 KiB`–`16 KiB`）持续运行；大规模 AI 训练与长上下文推理则在同一作业生命周期内交替发起「千节点广播大块读」「高并发顺序流读」「微秒级细粒度随机读写」与「全集群同步突发巨量纯写」[[1]](https://www.usenix.org/conference/fast21/presentation/mohan) [[8]](https://www.usenix.org/conference/fast25/presentation/qin)。用同一套带客户端页缓存的通用 NFS/NAS 承接全部四类流量，在百卡迈向千卡时必然触发雪崩。

### 1.1 模型权重与容器冷加载：`safetensors` 零拷贝 `mmap` 与慢盘缺页 `D` 状态陷阱

千卡断点续训或推理集群弹性扩缩容的第一关，是冷加载容器镜像（见 [SYS-12](./12-overlayfs-oci-cri.md)）与数十至数百 GiB 模型权重。以 `70B` 模型为例，纯 `BF16`（`2 B/param`）推理权重即达 `140 GB`（约 `130.4 GiB`，生产分片或整包跨度常为 `2 MiB–140 GB`）；当千台节点在同一秒拉取共享存储上的同一权重目录时，瞬时广播读流量直冲数 TB [[22]](https://github.com/stas00/ml-engineering)。

早期 `torch.load()`（基于 `pickle` 与 ZIP）需先读入内核 Page Cache、再拷贝至用户态解压反序列化后送入显存，峰值主机内存达权重体积的 `2` 倍且受限于单核反序列化。Hugging Face `safetensors` [[2]](https://huggingface.co/docs/safetensors/index) 用紧凑 JSON 头部记录各张量在连续字节缓冲区中的起止偏移（缓冲区紧密排布、不允许空洞），直接经 `mmap()` 映射进虚拟地址空间：

```c
int fd = open("/mnt/models/llama-70b/model-00001-of-00030.safetensors", O_RDONLY);
void *addr = mmap(NULL, file_size, PROT_READ, MAP_SHARED, fd, 0);
// 仅创建内核 vm_area_struct，物理页尚未读入（耗时 < 50 μs）
```

在单机带宽 `> 20 GB/s` 的本地 NVMe 上，`safetensors` `mmap` 可秒级完成加载；但若直接指向高延迟远端 NFS 或 FUSE 对象挂载点，则会踩中两道内核陷阱：

1. **主缺页异常（Major Page Fault）拖死主线程进入 `D` 状态**：`mmap()` 返回时尚无磁盘 I/O。主线程首次读取张量指针时，CPU 触发缺页进入 `handle_mm_fault() -> filemap_fault()` [[3]](https://docs.kernel.org/mm/index.html)，按默认预读窗口（`128 KiB`）向远端存储同步发起小块网络读，并将线程置为 `TASK_UNINTERRUPTIBLE`（`D` 状态）等页锁。千节点惊群拉满存储网关后，单次缺页等待升至数十毫秒，`140 GB`（约 `130.4 GiB`）权重被切碎成上百万次串行往返，Python GIL 与健康探针全部假死。
2. **文件页撑爆容器内存水线**：`mmap` 读入的 `140 GB`（约 `130.4 GiB`）权重悉数计入 cgroups `file` 页，极易触发内核同步 Direct Reclaim（见 [SYS-03](./03-virtual-memory-oom.md)）乃至 Kubelet 驱逐（见 [SYS-15](./15-kubelet-qos-eviction.md)）。远端冷加载应改用 `O_DIRECT` 大块顺序流预热本地 NVMe、P2P 分发树或 GDS `cuFileRead` 直灌显存。

### 1.2 预训练与多模态数据供给：从千万碎文件元数据风暴到 WebDataset 与 DALI 硬件卸载

训练主循环（Data Ingestion）面对的是跨 Epoch 随机打乱（Shuffle）的样本流。多模态数据集动辄包含 `1000 万` 至数十亿张 JPEG 图片或音视频切片 [[4]](https://ieeexplore.ieee.org/document/9005703)。若直接把 `1000 万` 个碎文件散放在共享目录树下逐一 `open() -> stat() -> read() -> close()`，存储带宽未及 `5%` 元数据服务器（MDS）就会先一步瘫痪。由 `python3 tools/arith.py iops 1000000 4 64` 复算，全闪存阵列拼出 `1,000,000` 随机 `4 KiB` IOPS（`QD=64`，均值 `64.0 μs`）时，有效带宽仅 `3906.2 MiB/s`（`4096.0 MB/s`）。而合并为 `4096 KiB`（`4 MiB`）顺序块后，按 `python3 tools/arith.py iops 28000 4096 32` 复算，仅需 `28,000` IOPS（均值 `1142.9 μs`）即可跑出 `112000.0 MiB/s`（`117440.5 MB/s`）吞吐。

![TAR 顺序流叠 GPU 硬解，消除千万碎文件与 CPU 解码瓶颈](assets/19-ai-storage-checkpoint/fig-02.svg)

根治供给断流需双管齐下：

1. **归档容器化（WebDataset / StreamingDataset）**：WebDataset [[4]](https://ieeexplore.ieee.org/document/9005703) 用标准 `TAR` 将数千样本打包为 `1 GB` 分片，底层按 `2–8 MiB` 顺序大块流式预读，元数据请求下降四个数量级。若需精确步级断点续训与随机寻址，则采用带偏移索引表的 MosaicML `StreamingDataset` [[5]](https://docs.mosaicml.com/projects/streaming/en/stable/) 或 Parquet。
2. **解码硬件卸载（NVIDIA DALI）**：`8` 卡 H100 节点每秒需解码增强数万张图像；若全靠 DataLoader 子进程跑 `Pillow`/`OpenCV` CPU 软解，宿主机 `usr` CPU 会顶满 `100%`，`nvidia-smi dmon` 呈现典型的周期性跌至 `0%` 锯齿波。引入 NVIDIA DALI [[6]](https://docs.nvidia.com/deeplearning/dali/user-guide/docs/index.html) 调用 GPU 内置 `nvJPEG` / NVDEC 硬件解码器直接输出显存张量后，GPU SM 利用率可全程稳定在 `> 95%`。

### 1.3 长上下文推理 KV Cache 三层卸载：HBM、Pinned DRAM 与本地 NVMe 直通时延博弈

在线长上下文推理（`32K`–`128K` Token）依赖前缀复用（Prefix Caching）压低首字延迟（TTFT）。以 `70B` 模型（`80` 层、`8` 个 KV 头、维度 `128`、`BF16`）核算，单 Token KV 占用 $`2 \times 80 \times 8 \times 128 \times 2\text{ B} = 320\text{ KiB}`$，单条 `128K` 会话即占 `40.0 GiB`。即便 vLLM `PagedAttention` [[7]](https://dl.acm.org/doi/10.1145/3600006.3613165) 按 `16 Token` 块管理物理页（跨层或单层传输块常落在 `16–256 KiB` 区间），单卡 `80–141 GB` HBM3/HBM3e 也很快溢出。Mooncake [[8]](https://www.usenix.org/conference/fast25/presentation/qin)、LMCache [[9]](https://github.com/LMCache/LMCache) 与 SGLang `HiCache` [[10]](https://github.com/sgl-project/sglang) 由此构建了四级缓存金字塔：

![KV Cache 三级卸载按带宽与容量跨三个数量级分层缓存](assets/19-ai-storage-checkpoint/fig-03.svg)

- **`L1` 显存池（`< 1 μs`）**：单卡 `80–141 GB` HBM3/HBM3e，承载当前活跃 Token 块。其中 H100 为 `80 GB` HBM3（`3.35 TB/s`），H200 为 `141 GB` HBM3e（`4.8 TB/s`）。
- **`L2` 主机锁页内存（`10–50 μs`）**：单机 `1–2 TiB` DDR5，经 PCIe Gen5 x16 以 `cudaMemcpyAsync` 逐层异步换入，用第 $`l`$ 层计算隐藏第 $`l+1`$ 层搬移。按 `python3 tools/arith.py pcie 5 16` 复算，PCIe Gen5 x16 单向 `63.015 GB/s`、双向 `126.031 GB/s`。
- **`L3` 本地全闪存阵列（`0.2–2 ms`）**：单机 `8×NVMe` RAID0 提供 `30–60 TB` 容量与 `56.0 GB/s` 聚合读带宽（`python3 tools/arith.py raid0 8 7.0 1.2`）。硬红线：必须控制读 `p99 < 2 ms`、块粒度 `>= 16 KiB` 且走 `cuFile` GDS 直通；若落入缓冲 I/O 污染 `L2` 内存或撞上 SSD GC 毛刺，加载耗时将反超 GPU 直接重算 Prefill。
- **`L4` 远端 RDMA KV 池（`1–5 ms`）**：Mooncake [[8]](https://www.usenix.org/conference/fast25/presentation/qin) 与 `3FS` [[20]](https://github.com/deepseek-ai/3FS) 经 `200–400 Gbps` RoCE/IB 网卡拉取跨机内存与闪存（无损 RoCE 流控与拥塞治理见 [`SRE-Network` NET-20](https://zyaochen.github.io/sre-network/20-gpu-fabric-sre/)）。

### 1.4 分布式训练周期性 Checkpoint 同步突写：千卡并发把 TB 级状态砸向并行存储

第四阶段分布式 Checkpoint 则是极具破坏力的同步突发纯写风暴（Burst Write）[[1]](https://www.usenix.org/conference/fast21/presentation/mohan) [[17]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)。数千个 Rank 在同一全局步对齐屏障，在数秒内并发创建数千分片并倾泻 `1120.0 GB` 乃至 `10 TB` 状态至 Lustre、GPFS、WEKA、Tectonic 或 `3FS` [[20]](https://github.com/deepseek-ai/3FS) [[21]](https://arxiv.org/abs/2407.21783)。平时写流量近乎 `0`，保存触发时即刻打满带宽；只要任一 OST 逼近 `90%` 满盘降速或 MDS 目录锁排队，最慢的单个 Rank 就会卡住全局集合通信屏障，直至拖垮整场万卡训练。

## 第 2 章 · GPUDirect Storage（GDS）内核机制：绕过页缓存与主存双拷贝的 PCIe P2P 直通

只要数据的最终去向或源头位于 GPU HBM，传统 POSIX `read()`/`write()` 都在强迫数据在主机内存做折返跑。NVIDIA GPUDirect Storage（GDS）[[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html) 在块层/RDMA 文件系统与 GPU 显存控制器之间打通了零主存落点的 PCIe 点对点（P2P）DMA 通道。

### 2.1 传统缓冲 I/O 与 `O_DIRECT` 中转的双拷贝瓶颈：两次 DMA 横穿主存与 CPU 核耗尽

对比未启用 GDS 与启用 GDS 时的硬件搬移路径：

![GPUDirect Storage 消除主存双拷贝，单机读带宽翻倍至 56.0 GB/s](assets/19-ai-storage-checkpoint/fig-04.svg)

- **传统缓冲与中转路径（`2` 次 DMA + `1` 次 CPU `memcpy`）**：调用标准 `read()` 时，NVMe 先发起第 `1` 次 DMA 写进内核 Page Cache，CPU 执行 `copy_to_user()` 拷入用户态缓冲；最后由 GPU DMA 穿过 CPU PCIe Root Complex（见 [SYS-06](./06-numa-pcie-iommu.md)）发起第 `2` 次 DMA 读入 HBM。即便改用手动 `O_DIRECT` + 锁页 Bounce Buffer 省掉 `memcpy`，因标准内核 `get_user_pages()` 不认识 `cudaMalloc` 显存页，数据仍须先落主机 DRAM 再读进 HBM。在单机 `8×NVMe` 阵列算例上（单盘 `7.0 GB/s`、年故障率 `1.2%`），阵列聚合带宽 `56.0 GB/s`、年化故障率 `9.21%`；传统路径受制于主存带宽与根复合体拥塞，吞吐常卡在约 `24.0 GB/s`，并消耗 `16–32` 颗 CPU 核与大量页缓存。
- **GDS P2P 直通路径（`1` 次 PCIe P2P DMA）**：用户态 `libcufile.so` 联合开源驱动 `nvidia-fs.ko` [[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html) [[13]](https://docs.kernel.org/driver-api/pci/p2pdma.html)，让 NVMe 或 RDMA 网卡经同级 PCIe Switch 直接把数据块写进 GPU `BAR1` 物理地址窗口。该路径全程零 Page Cache 污染、不进 CPU Root Complex，宿主机仅耗 `< 4` 颗核下发控制描述符。

### 2.2 `cuFile` 与 `nvidia-fs.ko` 零拷贝解剖：GPU `BAR1` 映射、`pci_p2pdma` 与文件系统回调

标准 `cuFile` 零拷贝直读由四步内核与驱动机制咬合完成 [[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html)：

```c
int fd = open("/mnt/nvme_raid0/model.safetensors", O_RDONLY | O_DIRECT); // 强制 O_DIRECT
CUfileDescr_t descr = { .type = CU_FILE_HANDLE_TYPE_OPAQUE_FD, .handle.fd = fd };
CUfileHandle_t fh;
cuFileHandleRegister(&fh, &descr);
cuFileBufRegister(dev_ptr, buf_size, 0); // 锁定 HBM 页并映射至 GPU BAR1 总线窗口
ssize_t ret = cuFileRead(fh, dev_ptr, buf_size, file_offset, 0); // 1 次 P2P DMA 直达显存
```

1. **锁定 GPU `BAR1` 窗口**：数据中心 GPU（H100/H200，见 [SYS-18](./18-ai-node-architecture.md)）通过 64-bit `BAR1` 在宿主机物理地址空间暴露完整显存窗口；`cuFileBufRegister` 调用 `nvidia_p2p_get_pages()` 钉住 HBM 物理页并获取 PCIe 总线地址。
2. **下发直接 I/O 请求**：`cuFileRead` 经 `ioctl` 进入 `nvidia-fs.ko`，向底层已适配文件系统（如 `XFS`、`ext4`、`Lustre`、`WekaFS`）提交异步 `kiocb`。
3. **替换 DMA 目标地址**：文件系统解析完磁盘 Extent 后，回调 `nvidia-fs` 映射钩子（或内核 `pci_p2pdma` [[13]](https://docs.kernel.org/driver-api/pci/p2pdma.html)），将 NVMe PRP/SGL 描述符的目标地址直接填为 GPU `BAR1` 总线地址。
4. **PCIe Switch 本地转发**：当 NVMe/网卡与目标 GPU 挂在同一颗 PCIe Gen5 Switch（如 Broadcom PEX89104）下时，Memory Write TLP 报文直接在 Switch 内部转发至 GPU 端口，旁路 CPU 与主存。

### 2.3 GDS 落地的四道硬件与内核前提：拓扑、ACS 拦截、IOMMU 直通与 `4 KiB` 对齐

线上最常见的坑是 `libcufile` 静默回退兼容模式（Compatibility Mode）[[12]](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html)：当底层条件不满足时，`cuFile` 不报错，而是悄悄退回 POSIX 主存中转。启用真 P2P 必须同时满足四项前提：

1. **同 PCIe Switch 亲和（`PIX`）**：`nvidia-smi topo -m` 中 NVMe/网卡与 GPU 须为 `PIX`；若跨 CPU Root Complex（`NODE`）或跨 NUMA Socket（`SYS`），x86 根复合体对 P2P 转发严重限速甚至拒收。
2. **关闭 PCIe 桥接器 ACS 重定向**：若 BIOS 默认开启 PCIe Switch 端口 `ACS` 的 `ReqRedir+`（见 [SYS-08](./08-virtio-vfio-offload.md)），P2P TLP 会被强制上送 CPU Root Complex 绕行，甚至触发 `Unsupported Request` 错误。裸金属节点须关闭 ACS 重定向，确认 `ReqRedir-`。
3. **关闭 IOMMU 或配 `iommu=pt` 透传**：开启严格地址转换（`IOMMU: Translated`）会拦截跨设备 BAR 映射，NVIDIA GDS 安装指南首选关闭 IOMMU（`intel_iommu=off` / `amd_iommu=off`），仅在部分已验证平台（如 DGX A100、DGX-2）支持 `iommu=pt`。
4. **`O_DIRECT` 与 `4 KiB` 块对齐**：获得真 P2P 直通性能须按 `4 KiB` 对齐偏移、长度与显存地址，并建议使用 `O_DIRECT`。CUDA 12.2 / GDS 1.7 起虽兼容非 `O_DIRECT` 描述符，但直通收益仍依赖直接 I/O。`ext4` 须显式以 `data=ordered` 挂载，`data=journal` 与 `data=writeback` 均会被拒绝 [[12]](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html)。

### 2.4 `gdscheck -p` 诊断与单机 `8×NVMe` RAID0 吞吐实测：从 `24.0 GB/s` 到 `56.0 GB/s` 满速

节点入池前用 `gdscheck -p` 与 `gdsio` 执行验收 [[12]](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html)：

```bash
# 1. 验收驱动加载、文件系统支持与 IOMMU Pass-through 状态
$ /usr/local/cuda/gds/tools/gdscheck.py -p
 GDS release version: 1.9.1.3   nvidia_fs version: 2.19   libcufile version: 2.12
 NVMe : Supported   NVMeOF : Supported   DDN EXAScaler : Supported   Userspace RDMA : Supported
 NFS  : Unsupported   properties.use_compat_mode : false
 GPU index 0 NVIDIA H100 80GB HBM3 bar:1 bar size (MiB):131072 supports GDS, IOMMU State: Pass-through
 IOMMU: Pass-through   Pci Bar1 Verification : Passed

# 2. 确认 PCIe Switch 下游端口已关闭 ACS 重定向 (ReqRedir-)
$ sudo lspci -vvv | grep -E "^[0-9a-f]{2}:|ACSCtl:" | grep -B1 "ACSCtl:"
16:00.0 PCI bridge: Broadcom / LSI PEX89104 PCIe Gen 5 Switch
        ACSCtl: SrcValid- TransBlk- ReqRedir- CmpltRedir- UpstreamFwd- EgressCtrl- DirectTrans-

# 3. 8×NVMe XFS RAID0 压测命令与预期量级示意（CPU 占用需另用 mpstat/htop 采集）：-x 2 (CPU_GPU) vs -x 0 (GDS 直通)
$ /usr/local/cuda/gds/tools/gdsio -f /mnt/nvme_raid0/testfile -d 0 -w 8 -s 16G -i 1M -x 2 -I 0
IoType: READ XferType: CPU_GPU Threads: 8 Throughput: 22.352 GiB/sec  # 约 24.0 GB/s
$ /usr/local/cuda/gds/tools/gdsio -f /mnt/nvme_raid0/testfile -d 0 -w 8 -s 16G -i 1M -x 0 -I 0
IoType: READ XferType: GPUD Threads: 8 Throughput: 52.154 GiB/sec  # 约 56.0 GB/s
```

按 `8×7.0 GB/s` 阵列算例对比：传统双拷贝路径受主存与 CPU 搬运制约常停在约 `24.0 GB/s`（`22.35 GiB/s`，伴随数十核高 CPU 占用）；切换 GDS P2P 直通后 CPU 开销降至 `< 4` 核，读吞吐可逼近阵列聚合上限 `56.0 GB/s`（`52.15 GiB/s`）。

## 第 3 章 · Checkpoint 容量算术、Young-Daly 最优间隔与两阶段异步秒级落盘

解决读供给后，持久化维度的头号矛盾集中在周期性 Checkpoint 写入。科学设计容错架构必须算清状态字节规模、集群 `MTBF` 坍缩速率与两阶段重叠窗口。

### 3.1 混合精度训练状态拆解：为什么 `70B` 模型单次保存高达 `1120.0 GB` 并阻塞 `44.80 s`

`70B` 模型导出 `BF16` 推理权重仅 `140 GB`，但混合精度 + Adam/AdamW 预训练 [[14]](https://dl.acm.org/doi/10.5555/3433701.3433727) 必须额外保存防下溢的高精度副本与优化器历史动量。单参数开销依次为：`2 B` `BF16` 工作参数 + `2 B` `BF16` 梯度 + `4 B` `FP32` 主权重 + `4 B` `FP32` 一阶动量 $`m_t`$ + `4 B` `FP32` 二阶动量 $`v_t`$ = `16 B/param`。启用 ZeRO-3 / FSDP 跨卡分片后，每张卡显存占用下降，但全集群去重后必须落盘的全局状态总量严格不变 [[14]](https://dl.acm.org/doi/10.5555/3433701.3433727) [[18]](https://pytorch.org/docs/stable/distributed.checkpoint.html)。用 `tools/arith.py ckpt` 复算不同存储写带宽下的同步停顿：

```bash
$ python3 tools/arith.py ckpt 70 16 25
state 1120.0 GB (1043.1 GiB), write stall 44.80 s
$ for bw in 10 56 100 200; do python3 tools/arith.py ckpt 70 16 $bw; done
state 1120.0 GB (1043.1 GiB), write stall 112.00 s
state 1120.0 GB (1043.1 GiB), write stall 20.00 s
state 1120.0 GB (1043.1 GiB), write stall 11.20 s
state 1120.0 GB (1043.1 GiB), write stall 5.60 s
```

$$\text{State}_{\text{total}} = 70 \times 10^9 \times 16\text{ B} = 1120.0\text{ GB} \approx 1043.1\text{ GiB}, \quad T_{\text{sync}} = \frac{1120.0\text{ GB}}{25\text{ GB/s}} = 44.80\text{ s}$$

![70B 混合精度单次全量状态达 1120.0 GB，慢盘同步写阻塞 44.80 s](assets/19-ai-storage-checkpoint/fig-05.svg)

同步直写 `10 GB/s` 拥塞 NAS 会冻结全集群 `112.00 s`（`112.0 s`，远超常见 `30–60 s` 通信探针告警阈值），写 `25 GB/s` 共享存储停顿 `44.80 s`（`44.8 s`）。即便在 `56 GB/s`、`100 GB/s` 与 `200 GB/s` 高速存储上，仍需分别干等 `20.00 s`（`20.0 s`）、`11.20 s`（`11.2 s`）与 `5.60 s`（`5.6 s`）。若扩至 `671B` 模型（`10736.0 GB` / `9998.7 GiB`），就算给足 `200 GB/s` 写带宽，单次同步保存仍需等待 `53.68 s`。

### 3.2 万卡集群 `MTBF` 坍缩定律与 Young-Daly 最优保存间隔推导

能否拉长到每 `12` 小时存一次来摊薄开销？在千卡至万卡级集群上不可行。紧耦合同步训练是典型的串联系统：单机综合硬件与驱动平均无故障时间即便高达乐观的 `5 年`（`43800 h`），扩至 $`N`$ 台节点时集群整体 `MTBF` 也会按 $`\text{MTBF}_{\text{cluster}} = \text{MTBF}_{\text{node}} / N`$ 急剧坍缩 [[15]](https://doi.org/10.1016/j.future.2004.11.016)。代入 John T. Daly（FGCS 2006）给出的 Young-Daly 最优间隔公式 [[15]](https://doi.org/10.1016/j.future.2004.11.016)（设单次保存停顿为 $`C`$）：

$$T_{\text{opt}} = \sqrt{2 \cdot C \cdot \text{MTBF}_{\text{cluster}}}, \qquad W_{\min} \approx \frac{C}{T_{\text{opt}}} + \frac{T_{\text{opt}}}{2 \cdot \text{MTBF}_{\text{cluster}}} = \sqrt{\frac{2 \cdot C}{\text{MTBF}_{\text{cluster}}}}$$

用 `tools/arith.py mtbf` 对比同步保存（含屏障对齐与长尾慢盘端到端开销 $`C = 2.0\text{ min}`$）与异步快照（$`C = 0.05\text{ min}`$，即 `3.0 s`）：

```bash
$ python3 tools/arith.py mtbf 1024 43800 2
cluster MTBF 42.77 h, Young-Daly optimal ckpt every 101.3 min
$ python3 tools/arith.py mtbf 16384 43800 2
cluster MTBF 2.67 h, Young-Daly optimal ckpt every 25.3 min
$ python3 tools/arith.py mtbf 16384 43800 0.05
cluster MTBF 2.67 h, Young-Daly optimal ckpt every 4.0 min
```

![规模扩至 16384 节点时集群 MTBF 跌至 2.67 h，同步写损耗飙至 15.79%](assets/19-ai-storage-checkpoint/fig-06.svg)

| 节点规模 | 集群 `MTBF` | 同步 $`C=2.0\text{ min}`$ 最优间隔 / 综合损耗 | 异步 $`C=0.05\text{ min}`$ 最优间隔 / 综合损耗 |
|---|---|---|---|
| `64` 节点 | `684.38 h` | `405.3 min` / `0.99%` | `64.1 min` / `0.16%` |
| `256` 节点 | `171.09 h` | `202.6 min` / `1.97%` | `32.0 min` / `0.31%` |
| `1024` 节点 | `42.77 h` | `101.3 min` / `3.95%` | `16.0 min` / `0.62%` |
| `4096` 节点 | `10.69 h` | `50.7 min` / `7.90%`（`7.9%`） | `8.0 min` / `1.25%` |
| `16384` 节点 | `2.67 h` | `25.3 min` / `15.79%` | `4.0 min` / `2.50%`（`2.5%`） |

公开大规模训练的故障频率甚至更严峻：Llama 3 `405B` 在最多 `16,384` 张 H100（`2,048` 台 `8` 卡节点）集群上 `54` 天经历 `419` 次意外中断，实测集群 `MTBF` 约 `3.09 h` [[21]](https://arxiv.org/abs/2407.21783)，折合单节点 `MTBF` 约 `6,335 h`，远低于上表 `43800 h` 的乐观假设。表内数据（图纵轴上限 `18%`）证明：在 `16384` 节点下固守同步写，哪怕卡准 `25.3 min` 最优间隔，仍有 `15.79%` 算力蒸发；唯有把同步停顿 $`C`$ 压进 `0.05 min`，每 `4.0 min` 做一次轻量快照，才能把综合损耗压回 `2.50%`。

### 3.3 两阶段异步秒级 Checkpoint：GPU HBM 到 Host Pinned DRAM 快照与后台流式刷盘

CheckFreq [[1]](https://www.usenix.org/conference/fast21/presentation/mohan)、Gemini [[16]](https://dl.acm.org/doi/10.1145/3600006.3613145)、MegaScale [[17]](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng) 与 PyTorch DCP `async_save` [[18]](https://pytorch.org/docs/stable/distributed.checkpoint.html) 均采用两阶段异步快照将远端持久化延迟移出训练主循环（前台仅保留秒级内存拷贝停顿）：

![两阶段异步 Checkpoint 将 44.80 s 落盘隐藏在下一轮训练计算背后](assets/19-ai-storage-checkpoint/fig-07.svg)

观察 `0`–`60 s` 时间轴（刻度 `0`、`10`、`20`、`30`、`40`、`54.8`、`60`）上同步写（前 `2` 行）与异步流水线（后 `3` 行）的差异：

- **第一阶段（D2H 锁页内存快照，`t = 10 s` → `t = 11.8 s`）**：`16` 节点（`128` 卡）跑 `70B` FSDP 时，单机去重状态仅 `70.0 GB`。`8` 卡经 PCIe Gen5 x16 并发执行 `cudaMemcpyAsync` 拷入预留的 `Host Pinned DRAM` 池。受主机内存写带宽、状态整理与流同步制约，示意算例中前台停顿约 `1.80 s`（`1.8 s`，折合有效吞吐约 `38.9 GB/s`），在 `t = 11.8 s` 即放行 GPU 连续跑满 `Step N+1..N+5`（同步写则须等到 `t = 54.8 s` 才结束）。
- **第二阶段（后台持久化与跨机内存互备，`t = 11.8 s` → `t = 56.6 s`）**：独立后台进程以 `O_DIRECT` 流式写向本地 NVMe 或远端存储，花 `44.80 s` 于 `t = 56.6 s` 落盘完毕。Gemini [[16]](https://dl.acm.org/doi/10.1145/3600006.3613145) 还会同步经空闲 RDMA 将快照镜像至相邻伙伴节点（Buddy Node）DRAM，单机故障重调度时直接从伙伴内存秒级拉回，省去远端读盘时间。

使用 PyTorch DCP `async_save` 落地时须遵守四条工程约束 [[18]](https://pytorch.org/docs/stable/distributed.checkpoint.html)：

```python
ckpt_pg = dist.new_group(backend="gloo") # 1. 独立 CPU Gloo 组汇报完成态，严禁混用训练 NCCL 环！
ckpt_future = None
for step, batch in enumerate(loader):
    train_step(model, optimizer, batch)
    if step > 0 and step % ckpt_interval == 0:
        if ckpt_future is not None:
            ckpt_future.result()         # 2. 单槽位背压：防存储降速时两轮快照叠加打爆 Pinned DRAM
        state_dict = {"app": AppState(model, optimizer), "step": step} # 需实现 Stateful 或用 get_state_dict 提取
        ckpt_future = dcp.async_save(
            state_dict,
            checkpoint_id=f"/mnt/pfs/job/step_{step}", # 3. 由外部回调或完成后再做目录原子切换
            process_group=ckpt_pg,
        )
```

此外，若将第一阶段 D2H 拷贝与下一步前反向计算重叠执行，必须在下一步 `optimizer.step()` 原地改写显存前插入 `compute_stream.wait_stream(ckpt_stream)` 事件栅栏，杜绝产出「半新半旧」的静默撕裂快照 [[1]](https://www.usenix.org/conference/fast21/presentation/mohan)。

## 第 4 章 · 并行与全闪存 AI 存储系统运维：Lustre 防护与 DeepSeek `3FS` 设计启示

千卡至万卡集群要求共享存储提供数百 GB/s 至数 TB/s 的并发吞吐。理解 Lustre 与新一代开源 AI 文件系统 `3FS` [[20]](https://github.com/deepseek-ai/3FS) 的架构取舍，是保障存储层稳定的关键。

### 4.1 为什么 AI 训练主动抛弃客户端 Page Cache

在通用微服务中，客户端 Page Cache 能有效加速热点读；但在大模型预训练与 Checkpoint 下，客户端页缓存反而成为负资产：

1. **零时间局部性**：千亿 Token 或亿级多模态样本远超单机内存且每轮全局 Shuffle，单分片消费后数天不再重访；Checkpoint 更是典型的「只写不读」负载（仅故障重启时读一次）。
2. **内存挤占与回写毛刺**：节点的 `1–2 TiB` 主存需优先保障 DataLoader 锁页池、KV Cache `L2` 池及异步快照 `Pinned DRAM` 池（见 [SYS-18](./18-ai-node-architecture.md)）。若客户端缓存数百 GiB 文件页与脏页，既挤压锁页额度，又会触发 `balance_dirty_pages()` 同步回写停顿（见 [SYS-04](./04-vfs-block-nvme.md)）与分布式缓存锁撤销风暴。

现代高性能 AI 存储客户端因此普遍转向无页缓存直通（Cacheless Direct I/O + RDMA）：绕过 Page Cache，直接从用户态锁页缓冲或经 GDS GPU `BAR1` 通过 `200–400 Gbps` RDMA 读写远端全闪存 NVMe 阵列 [[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html) [[20]](https://github.com/deepseek-ai/3FS)。

### 4.2 Lustre 并行文件系统运维约束：MDS 元数据隔离、条带化与单 OST 满盘偏斜

Lustre 将架构拆分为管名字空间的 MDS/MDT 与管数据块的 OSS/OST [[19]](https://doc.lustre.org/lustre_manual.xhtml)，线上运维须死守两条红线：

- **按体积差异化配置条带（Striping）**：默认 `stripe_count=1` 会将 `140 GB` 大文件锁死在单颗 OST 上并制造容量偏斜；反之对几十 KiB 配置文件设全盘条带（`-c -1`）又会放大跨节点锁开销。目录须预设差异化策略 [[19]](https://doc.lustre.org/lustre_manual.xhtml)：

```bash
$ lfs setstripe -S 4M -c -1 /mnt/lustre/checkpoints   # 大文件按 4 MiB 跨全部 OST 打散
$ lfs setstripe -c 1 /mnt/lustre/code_and_logs        # 小文件限制单条带防 RPC 锁放大
$ lfs df -h /mnt/lustre && lfs df -i /mnt/lustre      # 巡检单颗 OST 容量与 inode 偏斜
```

- **严防单颗 OST 水位超 `90%` 引发木桶效应**：当某颗 OST 使用率逼近满盘（如 `> 90%`）时，后端空闲块碎片化加剧、分配效率下降，写延迟明显劣化。千卡保存中只要 `1` 个 Rank 分片落在该慢速 OST 上，全集群都会在屏障前陪等。须配置单 OST `> 85%` 自动降权并触发 `lfs_migrate` 均衡。

### 4.3 DeepSeek `3FS`（Fire-Flyer File System）设计拆解：`USRBIO` 零拷贝与 CRAQ 链式复制

2025 年开源的 DeepSeek `3FS` [[20]](https://github.com/deepseek-ai/3FS) 展示了面向 AI 训练与推理的全闪存架构，在百节点集群上可提供数 TB/s 聚合读吞吐，同时承载 KV Cache 卸载与百 GB 级并行 Checkpoint：

![现代 AI 并行文件系统分离元数据与数据流，靠 RDMA 直写全闪存阵列](assets/19-ai-storage-checkpoint/fig-08.svg)

1. **`FUSE` 控制面 + `USRBIO` 零拷贝数据面**：轻量 `FUSE` 保留标准路径语义；重吞吐热路径走用户态 `USRBIO` 共享内存环（`Ior`）与共享内存缓冲（`Iov`）。FUSE 守护进程预注册 RDMA Memory Region，经 `200–400 Gbps` IB/RoCEv2 直传，绕开内核页缓存与 FUSE 数据拷贝 [[20]](https://github.com/deepseek-ai/3FS)。
2. **无状态元数据层**：目录树与分块布局存入分布式事务 KV（FoundationDB），元数据节点无状态水平扩展以抗住高并发 `open`/`stat`。
3. **分块随机打散 + CRAQ 链式复制**：文件按固定 Chunk 随机打散至全集群 NVMe，消除单大文件偏斜。副本采用 CRAQ（Chain Replication with Apportioned Queries）：写从链首流向链尾强一致提交，保证刚写完的 Checkpoint 立即可见；读可由链上任意干净副本就近并发服务，用满全集群 NVMe 总带宽 [[20]](https://github.com/deepseek-ai/3FS)。

## 第 5 章 · 典型系统级故障复盘：元数据雪崩、慢盘触发 NCCL 超时与 `mmap` 页缓存误驱逐

以下按开源大模型社区与超大规模集群报告描述的机制，复盘三起典型存储级故障 [[19]](https://doc.lustre.org/lustre_manual.xhtml) [[21]](https://arxiv.org/abs/2407.21783) [[22]](https://github.com/stas00/ml-engineering)。

### 5.1 【厂商公告】案例一：Meta AI 存储架构重构实录（`2026`）：多层元数据串行查表拖出数百毫秒尾延致 GPU 停顿

- **现象**：`2026` 年 `7` 月，Meta 工程团队公开了其数百套 EB 级存储集群（底层依托区域多租户纠删码块存储层 Tectonic）在承接大规模 AI 训练与权重/Checkpoint 并发加载时的瓶颈解剖 [[23]](https://engineering.fb.com/2026/07/01/data-infrastructure/metas-ai-storage-blueprint-at-scale/)。在数十万 GPU 同步训练中，每轮同步都受制于最慢卡的数据读取尾延迟（`pMax`）；而当数百乃至更多 GPU 在作业重启瞬间同时拉取热门模型权重与检查点时，旧版 BLOB 存储栈引发了严重元数据热点与 GPU 同步停顿。
- **根因**：面向传统全球 HDD 业务演进而来的旧版 BLOB 栈层层堆叠了多个有状态服务，一次 `getObject("/bucket/path")` 请求到达 API 服务器后，须串行穿越 `namelayer`、`volumeslayer` 与 `containerlayer` 执行多次甚至跨区域元数据查找，才能解析为 `(blockId, offset, size)` 元组，延迟动辄累加至数百毫秒，随后再由 API 服务器充当数据面代理转发字节流，既放大尾延迟又消耗宝贵机房供电预算 [[23]](https://engineering.fb.com/2026/07/01/data-infrastructure/metas-ai-storage-blueprint-at-scale/)。
- **改进措施**：① 基于 `ZippyDB` 合并扁平统一元数据表，将路径解析收敛为单块 `O(1)` 查找；② 拆除数据面代理，在胖客户端 SDK 内直嵌 `Tectonic BlockClient` 直连存储节点流式读取，并将精简后的 BLOB 栈区域化就近部署于每个 AI 区域；③ 复用 GPU 宿主机空闲内存与 `Owl` 子系统构建分布式数据缓存（实测平均命中率 `80%`），配合类 Memcache 分布式 `read-plan` 元数据缓存将热路径元数据延迟压至 `1`–`2 ms`，平滑吸收重启读取洪峰（配合 Lustre/本地缓存的元数据治理规范见 [[19]](https://doc.lustre.org/lustre_manual.xhtml) [[22]](https://github.com/stas00/ml-engineering)）。

### 5.2 【示意】事故二：单颗慢速存储节点阻塞同步 `torch.save`，跨越 `600 s` 触发全集群 `NCCL Timeout`

- **现象**：`1024` 卡训练作业每逢整点无规律崩溃，全员报 `WorkNCCL(OpType=ALLREDUCE) ran out of time after 600000 ms`，彻查 RoCE 交换机丢包与光模块误码均无异常 [[21]](https://arxiv.org/abs/2407.21783) [[22]](https://github.com/stas00/ml-engineering)。
- **根因**：故障均发生在同步 Checkpoint 阶段。少数 Rank 分片落在使用率达 `93%` 且撞上整点批处理写入的慢速 OST 上，写盘加 `fsync` 耗时 `640 s`。其余在 `18 s` 内写完的快节点已跨入下一步 `AllReduce`，等待慢节点超过默认 `600 s` 后触发 `NCCL Watchdog Timeout` 全员退出。
- **改进措施**：① 切换 PyTorch DCP 两阶段异步快照（独立 `gloo` 组汇报状态，不阻塞前台 NCCL）[[18]](https://pytorch.org/docs/stable/distributed.checkpoint.html)；② 开启多 OST 条带打散，清理 `> 90%` 高水位节点并独立埋点落盘耗时。

### 5.3 【示意】事故三：容器内 `safetensors` `mmap` 直读远端 `140 GB` 权重，诱发缺页卡死与内存误驱逐

- **现象**：批量滚动升级 `70B` 推理实例时，大批 Pod 就绪探针连续数分钟超时重启，同机正常实例甚至被 Kubelet 以 `MemoryPressure` 驱逐。
- **根因**：容器通过 FUSE 挂载远端对象网关并用 `safetensors` `mmap` 加载 `140 GB`（约 `130.4 GiB`）权重 [[2]](https://huggingface.co/docs/safetensors/index)。并发冷启动打满网关令主线程卡死在 `filemap_fault()` `D` 状态 [[3]](https://docs.kernel.org/mm/index.html)，同时上百 GiB `active_file` 页缓存叠加 `Pinned Memory` 耗尽节点 `memory.available`，触发 Kubelet 驱逐（见 [SYS-15](./15-kubelet-qos-eviction.md)）。
- **改进措施**：① DaemonSet 预拉权重至本地 NVMe，推理走 GDS `cuFileRead` 零页缓存直灌显存 [[11]](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html)；② 受限环境 `mmap` 拷入显存后立即调 `madvise(..., MADV_DONTNEED)` 释放页缓存，并固化宿主机 `vm.dirty_bytes = 1073741824`（`1.00 GiB`）。

## 第 6 章 · Runbook：AI 训练数据断供、GDS 退化与 Checkpoint 阻塞排障清单

线上遭遇训练吞吐下降、GPU 利用率锯齿波或 Checkpoint 阶段超时崩溃时，按以下决策树与 12 条量化检查单在 5 分钟内收敛根因：

![AI 存储故障按数据断供、GDS 退化、落盘阻塞与驱逐四路排查](assets/19-ai-storage-checkpoint/fig-09.svg)

- [ ] **1. 甄别 GPU SM 空转锯齿与数据供给断流**：执行 `nvidia-smi dmon -s u -d 1` 联看 `mpstat -P ALL 1`。阈值：训练稳态 SM 利用率应平稳 `> 95%`；若周期性跌至 `0%` 且宿主机 `usr%` 逼近 `100%` 为 CPU 软解码瓶颈，若 `iowait% > 15%` 为存储读取阻塞。动作：图像/视频预处理迁入 NVIDIA DALI（`nvJPEG` 硬解），调优 DataLoader `num_workers` 与 `pin_memory=True`。
- [ ] **2. 排查进程不可中断睡眠（`D` 状态）内核调用栈**：执行 `ps -eo pid,stat,comm,wchan:32 | awk '$2 ~ /D/'` 并查看 `/proc/<pid>/stack`。阈值：训练/推理主进程持续处于 `D` 状态时长应 `< 1 s`。动作：若栈顶停在 `filemap_fault` 说明远端 `mmap` 缺页卡死，立即改走本地 NVMe 预热或 `O_DIRECT` 大块顺序读取；若停在 `balance_dirty_pages` 则收紧脏页字节上限。
- [ ] **3. 审计碎文件风暴与共享存储 MDS 延迟**：检查数据集单文件大小与 MDS 监控（或 `lfs getstripe`）。阈值：共享存储元数据 `open`/`stat` 延迟 `p99 < 50 ms`，严禁千卡全 Rank 并发执行 `os.listdir`/`glob`。动作：将千万级碎文件归档为 `1 GB` 分片的 WebDataset `TAR`（按 `2–8 MiB` 顺序流读取）或带离线偏移索引的 `StreamingDataset`/Parquet。
- [ ] **4. 核验 GPUDirect Storage（GDS）驱动与 IOMMU 直通状态**：执行 `/usr/local/cuda/gds/tools/gdscheck.py -p`。阈值：目标存储介质须显示 `Supported`，`properties.use_compat_mode : false`，且 `IOMMU: Pass-through`、`Pci Bar1 Verification : Passed`。动作：若退化为兼容模式或显示 `Translated`，加载 `nvidia-fs` 模块并在内核启动参数补配 `iommu=pt` 重启生效。
- [ ] **5. 检查 PCIe Switch 拓扑亲和与桥接器 ACS 拦截**：执行 `nvidia-smi topo -m` 与 `sudo lspci -vvv | grep -B1 "ACSCtl:"`。阈值：NVMe / 存储 RDMA 网卡与对应 GPU 应处同一颗 PCIe Switch（`PIX`），且桥接端口 `ACSCtl` 中 `ReqRedir-`、`CmpltRedir-` 均为关闭态。动作：在 BIOS 关闭 ACS 或启动时通过 `setpci` 清除 Switch 下游端口 ACS 重定向位。
- [ ] **6. 压测本地 NVMe 阵列 GDS 实际线速**：执行 `gdsio -f /mnt/nvme/test -d 0 -w 8 -s 16G -i 1M -x 0 -I 0` 并联看 `iostat -xz 1`。阈值：`8×NVMe` Gen4/Gen5 阵列 GDS 读吞吐应逼近 `56.0 GB/s`（宿主机 CPU `< 4` 核），单盘 `await < 2.0 ms`。动作：确保文件以 `O_DIRECT` 打开且读写按 `4 KiB` 对齐；若单盘 `await` 异常偏高，核查 `nvme smart-log` 隔离慢盘。
- [ ] **7. 守护 KV Cache `L3` 本地闪存卸载延迟红线**：采集推理引擎（Mooncake / LMCache / HiCache）`L3` 换入延迟直方图。阈值：NVMe 换入块大小 `>= 16 KiB` 且读 `p99 < 2 ms`。动作：增大聚合块粒度并强制走 `cuFile` GDS 直通；若 SSD 写满引发 GC 尾延迟超重算 Prefill 耗时，自动触发熔断降级回直接重算。
- [ ] **8. 巡检并行文件系统条带配置与 OST 容量偏斜**：执行 `lfs df -h`、`lfs df -i` 与 `lfs getstripe <ckpt_dir>`。阈值：任一单颗 OST 容量与 `inode` 使用率均须 `< 90%`（预警线 `85%`），大体积 Checkpoint 目录 `stripe_count` 严禁为 `1`。动作：对 Checkpoint 目录执行 `lfs setstripe -S 4M -c -1` 打散至全盘，对超水位 OST 降权并迁移冷数据。
- [ ] **9. 复算集群 `MTBF` 与 Young-Daly 最优 Checkpoint 周期**：执行 `python3 tools/arith.py ckpt <B> 16 <BW>` 与 `python3 tools/arith.py mtbf <Nodes> 43800 <Cost_min>`。阈值：全集群保存停顿加故障重算综合损耗率 $`W_{\min}`$ 应控制在 `< 5%`。动作：按实时故障率动态校准 `ckpt_interval`；千卡以上集群禁止沿用分钟级同步阻塞保存。
- [ ] **10. 审计两阶段异步 Checkpoint 停顿耗时与内存背压**：检查训练日志中的 `d2h_snapshot_s` 与 `async_persist_s` 指标。阈值：第一阶段 D2H 同步停顿应 `< 2.0 s`（如 `1.80 s`），后台刷盘必须在下一轮保存触发前完成且单槽位背压生效。动作：基于 PyTorch DCP `async_save` 配合独立 CPU `gloo` 通信组与 `compute_stream.wait_stream(ckpt_stream)` 栅栏，杜绝撕裂快照与 `NCCL Watchdog Timeout`（`600 s`）。
- [ ] **11. 校验 Checkpoint 两阶段原子重命名与完整性哨兵**：检查保存目录是否存在残留 `.tmp_step_*` 或缺失 `_METADATA` 的残缺目录。阈值：正式 `step_N` 目录必须 `100%` 具备全 Rank 汇聚校验通过后才由 `Rank 0` 原子 `rename` 生成的完成哨兵。动作：断点续训加载器增加哨兵校验与损坏自动回退上一健康步逻辑。
- [ ] **12. 收敛宿主机脏页硬上限与文件页缓存水位**：核查 `sysctl vm.dirty_bytes` 与容器 `memory.stat` 中的 `file` / `unevictable`。阈值：大内存 AI 节点强制设置 `vm.dirty_bytes = 1073741824`（`1.00 GiB`）、`vm.dirty_background_bytes = 268435456`（`256 MiB`），确保 `Pinned Memory` + 匿名页 + 页缓存留有安全余量。动作：禁用百分比默认水线；权重 `mmap` 拷入显存后立即执行 `madvise(..., MADV_DONTNEED)` 防误驱逐。

## 延伸阅读

- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](./02-process-scheduler.md)：主线程在远端缺页异常与同步刷盘中切入不可中断睡眠（`D` 状态）的内核机理。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](./03-virtual-memory-oom.md)：`mmap` 主缺页链路、文件页回收与锁页内存不可回收水线。
- [SYS-04｜内核｜文件系统与存储 I/O：VFS、脏页回写、io_uring、blk-mq 与 NVMe 尾延迟](./04-vfs-block-nvme.md)：VFS `inode`/`dentry` 锁、大内存脏页墙、`O_DIRECT` 对齐与 NVMe GC 尾延迟。
- [SYS-06｜硬件与虚拟化｜服务器拓扑：多路 NUMA、PCIe 根复合体、IOMMU 与跨跳带宽陷阱](./06-numa-pcie-iommu.md)：PCIe Gen5 带宽核算、Root Complex P2P 瓶颈与 `iommu=pt` 透传原理。
- [SYS-15｜kubelet 资源治理](./15-kubelet-qos-eviction.md) 与 [SYS-17｜云原生存储栈](./17-cloud-native-storage.md)：容器文件页计费诱发 Kubelet 驱逐及本地 `8×NVMe` RAID0 年化故障率权衡。
- [SYS-18｜AI 节点系统解剖](./18-ai-node-architecture.md)、[SYS-20｜异构调度与万卡节点 SRE](./20-gpu-cluster-sre.md) 与 [SYS-22｜系统工程算术速查](./22-system-arithmetic.md)：HGX PCIe Switch 机内拓扑、Pinned Memory 风暴、硬件故障自愈及 `ckpt`/`mtbf` 公式复算。
- [CTL-19｜训练作业控制](https://zyaochen.github.io/sre-control/19-training-job-control/)（SRE-Control）：Young/Daly 最优 Checkpoint 间隔与自动重启预算

## 参考文献

[1] Jayashree Mohan, Amar Phanishayee & Vijay Chidambaram. CheckFreq: Frequent, Fine-Grained DNN Checkpointing (USENIX FAST, 2021) [https://www.usenix.org/conference/fast21/presentation/mohan](https://www.usenix.org/conference/fast21/presentation/mohan)

[2] Hugging Face. Safetensors Documentation — Simple, Safe Way to Store and Zero-Copy mmap Tensors (2024) [https://huggingface.co/docs/safetensors/index](https://huggingface.co/docs/safetensors/index)

[3] Linux Kernel Organization. Memory Management Documentation — Page Fault Handling and Filemap (2024) [https://docs.kernel.org/mm/index.html](https://docs.kernel.org/mm/index.html)

[4] Alex Aizman, Gavin Maltby & Thomas Breuel. High Performance I/O For Large Scale Deep Learning (IEEE Big Data, 2019) [https://ieeexplore.ieee.org/document/9005703](https://ieeexplore.ieee.org/document/9005703)

[5] MosaicML Contributors. StreamingDataset: Deterministic Sharded Dataset Loading for Large-Scale Training (2024) [https://docs.mosaicml.com/projects/streaming/en/stable/](https://docs.mosaicml.com/projects/streaming/en/stable/)

[6] NVIDIA Corporation. NVIDIA Data Loading Library (DALI) User Guide — GPU-Accelerated nvJPEG Decoding (2024) [https://docs.nvidia.com/deeplearning/dali/user-guide/docs/index.html](https://docs.nvidia.com/deeplearning/dali/user-guide/docs/index.html)

[7] Woosuk Kwon, Zhuohan Li, Siyuan Zhuang et al. Efficient Memory Management for Large Language Model Serving with PagedAttention (ACM SOSP, 2023) [https://dl.acm.org/doi/10.1145/3600006.3613165](https://dl.acm.org/doi/10.1145/3600006.3613165)

[8] Ruoyu Qin, Zheming Li, Weiran He et al. Mooncake: Trading More Storage for Less Computation — A KVCache-centric Architecture for Serving LLM Chatbot (USENIX FAST, 2025) [https://www.usenix.org/conference/fast25/presentation/qin](https://www.usenix.org/conference/fast25/presentation/qin)

[9] LMCache Contributors. LMCache: A KV Cache Management Layer for Scalable LLM Inference (GitHub, 2024) [https://github.com/LMCache/LMCache](https://github.com/LMCache/LMCache)

[10] SGLang Contributors. SGLang: A High-Performance Serving Framework for Large Language Models and Multimodal Models (GitHub, 2024) [https://github.com/sgl-project/sglang](https://github.com/sgl-project/sglang)

[11] NVIDIA Corporation. NVIDIA GPUDirect Storage Overview and Design Guide — cuFile and nvidia-fs.ko Architecture (2024) [https://docs.nvidia.com/gpudirect-storage/design-guide/index.html](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html)

[12] NVIDIA Corporation. NVIDIA GPUDirect Storage Troubleshooting and Configuration Guide — gdscheck, IOMMU and PCIe ACS (2024) [https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html)

[13] Linux Kernel Organization. PCI Peer-to-Peer DMA Support (Documentation/driver-api/pci/p2pdma.rst) (2024) [https://docs.kernel.org/driver-api/pci/p2pdma.html](https://docs.kernel.org/driver-api/pci/p2pdma.html)

[14] Samyam Rajbhandari, Jeff Rasley, Olatunji Ruwase & Yuxiong He. ZeRO: Memory Optimizations Toward Training Trillion Parameter Models (IEEE/ACM SC, 2020) [https://dl.acm.org/doi/10.5555/3433701.3433727](https://dl.acm.org/doi/10.5555/3433701.3433727)

[15] John T. Daly. A Higher Order Estimate of the Optimum Checkpoint Interval for Restart Dumps (Future Generation Computer Systems, 2006) [https://doi.org/10.1016/j.future.2004.11.016](https://doi.org/10.1016/j.future.2004.11.016)

[16] Zhuang Wang, Zhen Jia, Shuai Zheng, Zhen Zhang, Xinwei Fu, T. S. Eugene Ng & Yida Wang. GEMINI: Fast Failure Recovery in Distributed Training with In-Memory Checkpoints (ACM SOSP, 2023) [https://dl.acm.org/doi/10.1145/3600006.3613145](https://dl.acm.org/doi/10.1145/3600006.3613145)

[17] Ziheng Jiang, Haibin Lin, Yinmin Zhong, Qi Huang, Yangrui Chen et al. MegaScale: Scaling Large Language Model Training to More Than 10,000 GPUs (USENIX NSDI, 2024) [https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng](https://www.usenix.org/conference/nsdi24/presentation/jiang-ziheng)

[18] PyTorch Contributors. PyTorch Distributed Checkpoint (torch.distributed.checkpoint) & Async Save Documentation (2024) [https://pytorch.org/docs/stable/distributed.checkpoint.html](https://pytorch.org/docs/stable/distributed.checkpoint.html)

[19] OpenSFS & EOFS. Lustre Software Release 2.x Operations Manual — MDS, Striping and OST Administration (2024) [https://doc.lustre.org/lustre_manual.xhtml](https://doc.lustre.org/lustre_manual.xhtml)

[20] DeepSeek-AI. Fire-Flyer File System (3FS): A High-Performance Distributed File System for AI Workloads (GitHub, 2025) [https://github.com/deepseek-ai/3FS](https://github.com/deepseek-ai/3FS)

[21] Aaron Grattafiori, Abhimanyu Dubey, Abhinav Jauhri, Abhinav Pandey et al. The Llama 3 Herd of Models (arXiv:2407.21783, 2024) [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[22] Stas Bekman. Machine Learning Engineering Open Book — Shared Storage Metadata Storms and Distributed Checkpointing (2024) [https://github.com/stas00/ml-engineering](https://github.com/stas00/ml-engineering)

[23] Sidharth Bajaj, Venkatraghavan Srinivasan (Meta Engineering). Meta's AI Storage Blueprint at Scale (Engineering at Meta, July 1, 2026) [https://engineering.fb.com/2026/07/01/data-infrastructure/metas-ai-storage-blueprint-at-scale/](https://engineering.fb.com/2026/07/01/data-infrastructure/metas-ai-storage-blueprint-at-scale/)

---

上一篇：[SYS-18｜AI 系统｜AI 节点系统解剖：HGX/NVL72 机内拓扑、内核驱动、锁页内存风暴与统一内存](./18-ai-node-architecture.md) · [目录](./README.md) · 下一篇：[SYS-20｜AI 系统｜异构调度与万卡节点 SRE：DRA/MIG、DCGM 遥测、Xid/ECC 自愈、降频与静默损坏](./20-gpu-cluster-sre.md)
