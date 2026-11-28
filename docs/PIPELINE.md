# 全流程 Pipeline 使用指南

`pipeline.py` 把**模型服务自检 → 资质台账标准化 → 知识库检查 → 招标文件解析与资质核查 →
标书生成 → 汇总报告**串成一条可复跑、可断点续跑的流程。

> 本项目为**学习项目**，Pipeline 仍在持续优化（阶段划分、失败重试策略、并行化等）。

---

## 1. 快速运行

```bash
cd bid-assistant

# 1) 准备配置（改成你的真实路径；真实数据建议放在仓库之外）
cp pipeline.example.json my_project.json
$EDITOR my_project.json

# 2) 一键跑通
python pipeline.py run --config my_project.json

# 3) 查看状态与产物
python pipeline.py status --config my_project.json
```

产出在工作目录（默认见配置 `workdir`）：

```
<workdir>/
├── pipeline_state.json        各阶段状态（断点续跑依据）
├── PIPELINE_REPORT.md         汇总报告
├── logs/
│   ├── preflight.log
│   ├── ledger.log
│   ├── kb_check.log
│   ├── analyze.log
│   └── generate.log
├── 资质台账.unified.json
├── <招标名>.requirements.json
├── <招标名>.match.json
├── <招标名>.缺失清单.md
├── <招标名>.标书.md / .docx
└── <招标名>.标书.自检报告.md
```

---

## 2. 阶段说明

| 阶段 | 作用 | 失败影响 |
|------|------|---------|
| `preflight` | 探测 LLM/OCR/知识库可达性，校验输入文件存在 | 关键阶段，失败即终止 |
| `ledger` | Excel 台账 → 标准 JSON（可选证据关联） | 关键阶段，失败即终止 |
| `kb_check` | **只读**检查知识库数据集是否可达 | 非致命，仅告警 |
| `analyze` | 解析招标文件 → 抽取要求 → 台账匹配 → 检索召回 → 缺失清单 | 关键阶段，失败即终止 |
| `generate` | 分章生成标书 + 自检 + DOCX 导出 | 非致命（可能因资质未通过被拦截） |
| `report` | 汇总各阶段状态与产物清单 | — |

---

## 3. 配置文件

`pipeline.example.json` 主要字段：

| 字段 | 说明 |
|------|------|
| `project_name` | 项目名，用于报告标题 |
| `workdir` | 工作目录（产物与日志都在此） |
| `tender_file` | 招标文件路径（PDF/DOCX/图片） |
| `ledger_xlsx` | 资质台账 Excel；留空则跳过台账阶段 |
| `sheet_map` | 工作表→分类映射 JSON，可空 |
| `evidence_dir` | 证据/知识库目录，用于关联候选证据，可空 |
| `dataset_ids` | 指定检索的数据集 ID；留空=全部 |
| `stages` | 要执行的阶段列表 |
| `options.*` | 透传给各步骤的开关（`no_llm`/`no_ocr`/`no_ragflow`/`force_generate`/`dpi`/`threshold`） |

---

## 4. 常用操作

```bash
# 只跑部分阶段（例如只重新核查）
python pipeline.py run --config my_project.json --stages analyze report

# 强制重跑已成功阶段
python pipeline.py run --config my_project.json --rerun

# 中断后继续：再次执行同一命令，已成功阶段会自动跳过
python pipeline.py run --config my_project.json
```

---

## 5. 设计取舍

- **子进程编排**：每阶段调用对应脚本，互不耦合，便于单独调试与替换。
- **状态外置**：`pipeline_state.json` 记录阶段结果，支持断点续跑。
- **失败即停**：关键阶段（preflight/ledger/analyze）失败会终止后续，避免用错误输入继续跑。
- **只读优先**：`kb_check` 不做任何写操作，安全无副作用。

---

## 6. 重试机制

为应对模型冷启动/唤醒、网络瞬断等抖动，Pipeline 采用**三层有限重试**，逐层收敛、避免放大：

| 层级 | 位置 | 默认次数 | 说明 |
|------|------|---------|------|
| 服务探测 | `stage_preflight` | 3 | 逐个服务独立探测，适配 Embedding/Rerank 睡眠唤醒 |
| 阶段整体 | `run_pipeline` | 额外 1 次 | 阶段失败后整体重跑（所有可重跑阶段均为覆盖写，幂等） |
| 子步骤 | OCR 页 / LLM 请求 / 标书章 | 额外 2 次 | 页级容错、请求级退避、单章恢复 |

### 配置项

```json
"options": {
  "preflight_retries": 3,     // 服务探测总次数
  "stage_retries": 1,         // 阶段整体额外尝试次数
  "retries": 2,               // 子步骤（LLM/检索/生成）额外尝试次数
  "retry_backoff": 2.0,       // 指数退避基数（秒）
  "retry_max_wait": 60.0,     // 单次退避上限（秒）
  "stage_time_budget": 900.0  // 单阶段时间预算（秒），超限停止重试
}
```

命令行快捷开关：

```bash
python pipeline.py run --config my.json --retries 3   # 每阶段最多 3 次尝试
python pipeline.py run --config my.json --no-retry    # 关闭所有重试
```

### 行为约定

- **指数退避**：第 n 次失败后等待 `min(base * 2^(n-1), max_wait)` 秒。
- **不重试场景**：鉴权类 HTTP 401/403、确定性的输入错误（文件不存在、参数非法）。
- **不静默重试**：每次尝试写入 `logs/<stage>.log`，并在 `pipeline_state.json` 记录
  `attempts` 与 `last_error`，`PIPELINE_REPORT.md` 展示「尝试」列与最近错误。
- **降级优先**：子步骤重试耗尽后仍保持既有降级语义——抽取降级规则、检索跳过召回、
  生成保留失败章节占位（记入 `.生成明细.json` 的 `失败章节` 与自检报告）。
- **OCR 页级容错**：单页失败重试后写入 `[OCR 失败]` 占位并记入 `meta['failed_pages']`；
  当失败页数占比超过阈值（默认 50%）才判整份失败。

---

## 7. 与单步脚本的关系

Pipeline 只是编排层，不改变原有能力；你随时可以单独运行：

```bash
python build_ledger.py   --input ...
python bid_assistant.py  run ...
python bid_generator.py  generate ...
```

因此排查问题时可先单步验证，再回到 Pipeline 复跑整条链路。

---

## 8. 已知边界（持续优化中）

- 重试为**固定次数 + 指数退避**，尚未按错误类型做更细的策略分级；
- 暂未支持多份招标文件批量排队；
- 知识库**自动建库/上传**尚未纳入 Pipeline（当前仅做只读检查），可在
  `docs/DEPLOYMENT.md` 参考手动或用 RAGFlow API 扩展；
- 失败阶段的告警方式目前仅日志与报告，未来可加邮件/Webhook。
