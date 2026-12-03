# SRE-System

我写的一本面向 SRE 的系统工程电子书，用来把从单机操作系统内核、服务器硬件与虚拟化、容器运行时、Kubernetes 混部集群到 AI 基础设施节点的系统知识串成一套可排障、可复算的工程体系。全书贯穿四个核心维度：执行与调度、地址与容量、持久化与吞吐、隔离与护栏；与讲可靠性闭环的 [SRE-RunBook](https://zyaochen.github.io/sre-runbook/) 和讲通信网络的 [SRE-Network](https://zyaochen.github.io/sre-network/) 互为补充。每篇末尾附一份可直接照做的排障/验收清单；最后两篇是索引卷：SYS-21 汇总全书清单与 18 起公开系统级故障，SYS-22 汇总七组系统工程公式与标准库复算脚本。

正文在 [`book/`](book/README.md)，从总览 SYS-00 读起；各篇末尾有上一篇、目录、下一篇的链接。

在线阅读：<https://zyaochen.github.io/sre-system/>，带侧边目录、全文搜索、深浅色切换和公式渲染。它由 `mkdocs.yml` 从 `book/` 生成，推送到 `main` 后自动发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | SYS-00 总览：全书五层四维地图、22 篇清单、按线上症状跳读路径 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名编号与标题里的 `SYS-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图 SVG（共 200 张），提交在仓库中，直接可用 |
| `figures/NN-slug/KK.json` | 配图 spec：只写一句判断标题、要素、数字与来源，几何版式由排版引擎生成 |
| `tools/check_book.py` | 全书门禁检查：标题格式、内联引用与参考文献一一对应、配图标题对账、Runbook 清单、篇幅与禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 是否与 spec 一致 |
| `tools/arith.py` | 复算书里的七组系统算术（流水线与 USL 扩展律、排队与 CFS 节流、页表与脏页回写墙、NVMe 写放大与 RAID0、PCIe/NUMA/EPT 与热迁移、Kubelet 驱逐与锁页内存、Checkpoint 与集群 MTBF），仅依赖 Python 标准库 |
| `mkdocs.yml`、`docs-site/` | 在线阅读站配置、构建钩子与锁定依赖，与我的其他书稿仓库共用 |

## 怎么检查

```bash
python3 -m unittest discover -s tools     # check_book 与 arith 单测
python3 -m unittest discover -s docs-site # MkDocs 构建钩子单测
python3 tools/check_book.py --all         # 全部 23 份 Markdown 门禁检查
python3 tools/arith.py cfs 200 100 16     # 复算示例：200ms/100ms CPU 配额跑 16 线程的节流停顿
```

CI 在每次推送与 PR 上运行单测、`check_book.py --all`，并用 `mkdocs build --strict` 构建在线版。

## 限制

- **事实只用公开来源**：处理器与硬件规范（Intel/AMD/ARM、PCI-SIG、NVMe、UEFI、OCI）、SOSP / OSDI / EuroSys / FAST / NSDI 论文、Linux 内核与 Kubernetes 官方文档，以及各家公开的故障复盘，不包含任何特定雇主或私有系统的未公开信息。各篇案例章节多数按公开文档描述的机制构造，场景与数字为示意，章首注明哪些是公开事故。
- **算例为理论模型与示意参数**：可由 `tools/arith.py` 复算，正文已写明前提条件与失效边界，不替代真实硬件压测。
- **Runbook 命令上线前需演练**：不同 Linux 内核版本、文件系统、容器运行时与 GPU 驱动的行为和阈值存在差异，生产变更前请先在实验环境核验。
- **配图排版引擎未随本仓开源**：渲染好的 SVG 已全部提交在 `book/assets/` 下，克隆即可离线阅读。

## 许可

[MIT](LICENSE)。正文引用的标准文档、论文与公开技术报告，版权归原作者所有。
