# Bid Assistant v0.1.0（学习项目首版）

> 全本地部署的 AI 投标助手 · 面向中小型企业 · 零外部 API

## 这是什么

把「收到招标文件后反复人工核对资质、再决定能不能投」的重复劳动自动化：
上传招标文件 → 自动解析并抽取资格要求 → 对照企业资质台账逐条核查 →
**满足则生成分章标书初稿，不满足则输出《缺失清单》与补证建议**。

所有模型（LLM / OCR / Embedding / Rerank）均本地部署，招标与企业资料不出内网。

## 首个版本包含

- **全流程 Pipeline**：服务自检 → 台账标准化 → 知识库检查 → 解析核查 → 标书生成 → 汇总报告，
  支持断点续跑与**三层有限重试**（服务探测 / 阶段整体 / 步骤内部）。
- **文档解析**：PDF / Word / Markdown / 图片；扫描件自动走本地 OCR（表格转 Markdown）。
- **资质核查**：台账规则匹配为主 + 知识库检索召回兜底；缺失零漏判优先，模糊项标记「需人工复核」。
- **标书生成**：评分项驱动分章撰写，每章先检索取证，强制引用标注 `[证据:文档名]`。
- **确定性自检**：引用可溯源、关键编号未被改写、未生成章节与缺失资质提醒。
- **导出**：Markdown + Word（.docx）+ 生成明细 JSON。
- **隐私隔离**：示例数据全部虚构；真实数据目录已纳入 `.gitignore`；密钥仅走环境变量。
- **文档**：完整教程、部署指南、Pipeline 说明、架构说明、隐私说明、贡献指引。

## 快速试用

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.env .env          # 指向你的本地模型
./scripts/run_demo.sh               # 用虚构示例一键跑通
```

## 重要说明

- 本项目是**学习项目**，处于持续优化阶段，功能与文档会不断演进。
- 生成内容与资质结论**必须经人工复核**后方可用于正式投标，作者不承担投标风险。
- 当前边界：暂不支持多份招标文件批量排队；知识库自动建库/上传尚未纳入 Pipeline。

## 链接

- 教程：[docs/TUTORIAL.md](docs/TUTORIAL.md)
- 部署：[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- Pipeline：[docs/PIPELINE.md](docs/PIPELINE.md)
- 隐私：[docs/PRIVACY.md](docs/PRIVACY.md)
