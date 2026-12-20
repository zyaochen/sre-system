# SRE-System

我写的一本面向 SRE 的系统工程电子书，用来把从单机操作系统内核、服务器硬件与虚拟化、容器运行时、Kubernetes 混部集群到 AI 基础设施节点的系统知识串成一套可排障、可复算的工程体系。全书贯穿四个核心维度：执行与调度、地址与容量、持久化与吞吐、隔离与保护机制。每篇末尾附一份可直接照做的排障/验收清单；最后两篇是索引卷：SYS-21 汇总全书清单、18 起系统级故障案例库及正文 25 起一手公开案例总索引（9 起公开事故、11 起公开事件/审计报告与 5 份厂商公告），SYS-22 汇总七组系统工程公式与标准库复算脚本。

正文在 [`book/`](book/README.md)，从总览 SYS-00 读起；各篇末尾有上一篇、目录、下一篇的链接。

在线阅读：<https://zyaochen.github.io/sre-system/>，带侧边目录、全文搜索、深浅色切换和公式渲染。它由 `mkdocs.yml` 从 `book/` 生成，推送到 `main` 后自动发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

交互游乐场：<https://zyaochen.github.io/sre-system/playground/>，纯浏览器绘制的手绘风格交互演示，把伪共享 USL 拐点、缓存延迟阶梯、直接回收水位线、CFS 限流停顿、PSI 探针、块设备 Little 定律、NUMA 跨跳、万台宿主机内核原地升级与 kexec 速率（SYS-23）等八个内核行为做成可拖参数、可回放的实验，另有时间剧场当全书结构总览；附通关徽章与单幅图导出。入口与电子书一致：免装依赖、深浅色初始化、分享链接直达具体实验。

## SRE 系列十二书

本书是十二卷 SRE 工程电子书系列的计算与操作系统卷，各卷分工如下：

- [SRE-RunBook](https://zyaochen.github.io/sre-runbook/)（可靠性目标、度量、事故、变更与 Agent 完整链路）
- [SRE-Network](https://zyaochen.github.io/sre-network/)（协议栈、Clos 机房、骨干多活、云原生 eBPF 与万卡 RDMA 网络）
- **[SRE-System](https://zyaochen.github.io/sre-system/)**（本仓：Linux 内核、NUMA/KVM 虚拟化、容器运行时、K8s 混部与 AI 节点系统）
- [SRE-Data](https://zyaochen.github.io/sre-data/)（B+Tree/LSM 引擎、Raft/etcd 共识、数据库多活、缓存/流存储与 AI 数据基础设施）
- [SRE-Security](https://zyaochen.github.io/sre-security/)（PKI/mTLS 证书防雪崩、零信任与 KMS/Vault、内核 eBPF 安全、供应链与 GPU 机密计算）
- [SRE-Observability](https://zyaochen.github.io/sre-observability/)（直方图与 OTel 采集背压、TSDB 高基数治理、列式日志/尾部采样、持续剖析与 FinOps）
- [SRE-Control](https://zyaochen.github.io/sre-control/)（限流、弃载、重试、熔断、自动扩缩、配置推送、渐进发布、功率封顶与全局切流的运行时控制）
- [SRE-Facility](https://zyaochen.github.io/sre-facility/)（供电链、UPS 与柴发、制冷与热余量、物理故障域、硬件故障率与维修完整链路）
- [SRE-AI Infra](https://zyaochen.github.io/sre-ai-infra/)（GPU 算力池化、万卡训练容错与检查点、在线推理显存与投机解码、模型网关与 Agent 运维治理）
- [SRE-Runtime](https://zyaochen.github.io/sre-runtime/)（JVM/Go/Python/Node.js 内存与 GC、进程内并发舱壁、客户端 SDK、消息幂等与在线真实取证）
- [SRE-Platform](https://zyaochen.github.io/sre-platform/)（IaC 状态与漂移、CI/CD 自依赖、GitOps 多集群、压测 FinOps、混沌工程与区域级冷启动）
- [SRE-Edge](https://zyaochen.github.io/sre-edge/)（全球 Anycast/DNS/多 CDN 调度、多级缓存护源、边缘计算与抗 DDoS、移动端弱网/离线韧性与 95 计费 FinOps）

延伸编外体系（4 卷独立手绘插画专著，不写值班 Runbook，与十二卷正传互补互链）：

- [分布式算法演进录](https://zyaochen.github.io/distributed-algorithms/)：1978–2026 分布式共识、复制、事务与形式化验证算法的理论推演、企业魔改与仿真
- [世界级生产事故解剖录](https://zyaochen.github.io/outage-anatomy/)：22 起跨层公开生产大停机的逐分钟全栈解剖、级联分类学与 12 书反查表
- [SRE 架构评审与故障推演](https://zyaochen.github.io/sre-review-drills/)：覆盖全部 12 层的 50 道生产级开放推演题、快速量级估算与三档评估标尺
- [可靠性形式化验证与故障仿真](https://zyaochen.github.io/reliability-verification/)：9 套 CI 实跑 TLA+ 双配置反例与 10 个纯标准库离散事件仿真相变实验
- [生产故障现场取证与排障实录](https://zyaochen.github.io/sre-debugging-labs/)：18 起六大故障域现场破案实录、干扰假线索证伪与确定性取证引擎 `tools/forensics.py`

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | SYS-00 总览：全书五层四维地图、23 篇清单、按线上症状跳读路径 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名编号与标题里的 `SYS-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图 SVG（共 208 张），提交在仓库中，直接可用 |
| `figures/NN-slug/KK.json` | 配图 spec：只写一句判断标题、要素、数字与来源，几何版式由排版引擎生成 |
| `book.json` | 篇号前缀、阶段名与校验机制阈值，由 `tools/check_book.py` 读取；检查脚本、配图构建、站点钩子和 CI 与我的其他书稿仓库共用同一份 |
| `tools/check_book.py` | 全书校验检查：标题格式、内联引用与参考文献一一对应、配图标题对账、Runbook 清单、篇幅与禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 是否与 spec 一致 |
| `tools/arith.py` | 复算书里的七组系统算术（流水线与 USL 扩展律、排队与 CFS 节流、页表与脏页回写墙、NVMe 写放大与 RAID0、PCIe/NUMA/EPT 与热迁移、Kubelet 驱逐与锁页内存、Checkpoint 与集群 MTBF），仅依赖 Python 标准库 |
| `calc/01.py` .. `calc/20.py`、`calc/23.py` | 与 SYS-01 至 SYS-20、SYS-23 逐篇对应的可执行算例脚本（纯 Python 标准库，支持无参文本对账、`--selftest` 断言自检与 `--json` 结构化输出，也可经 `tools/arith.py run all` 批量运行） |
| `mkdocs.yml`、`docs-site/` | 在线阅读站配置、构建钩子与锁定依赖，与我的其他书稿仓库共用 |

## 怎么检查

```bash
python3 -m unittest discover -s tools     # check_book 与 arith 单测
python3 -m unittest discover -s docs-site # MkDocs 构建钩子单测
python3 tools/check_book.py --all         # 全部 23 份 Markdown 门禁检查
python3 tools/arith.py cfs 200 100 16     # 复算示例：200ms/100ms CPU 配额跑 16 线程的节流停顿
for f in calc/[0-9][0-9].py; do python3 "$f" --selftest; done  # 逐章可执行算例对账自检
```

CI 在每次推送与 PR 上运行 `ruff`、单测、`check_book.py --all`，并用 `mkdocs build --strict` 构建在线版。

## 限制

- **事实只用公开来源**：处理器与硬件规范（Intel/AMD/ARM、PCI-SIG、NVMe、UEFI、OCI）、SOSP / OSDI / EuroSys / FAST / NSDI 论文、Linux 内核与 Kubernetes 官方文档，以及各家公开的故障复盘，不包含任何特定雇主或私有系统的未公开信息。所有案例小节标题均按统一口径标注来源类型：`【公开事故】`（运营方一手复盘）、`【公开事故·媒体报道】`（媒体或监管/执法文件）、`【厂商公告】`（厂商安全公告或官方工程实践）、`【公开事件·审计报告】`（独立测试/社区缺陷调查）、`【示意】`（按公开机制构造的推演）。
- **算例为理论模型与示意参数**：可由 `tools/arith.py` 复算，正文已写明前提条件与失效边界，不替代真实硬件压测。
- **Runbook 命令上线前需演练**：不同 Linux 内核版本、文件系统、容器运行时与 GPU 驱动的行为和阈值存在差异，生产变更前请先在实验环境核验。
- **配图排版引擎未随本仓开源**：渲染好的 SVG 已全部提交在 `book/assets/` 下，克隆即可离线阅读。

## 许可

[MIT](LICENSE)。正文引用的标准文档、论文与公开技术报告，版权归原作者所有。
