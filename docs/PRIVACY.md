# 隐私隔离与数据安全

投标助手处理的是**高敏感商业资料**：招标文件、企业资质、证书、业绩、人员信息。
本文说明工具如何做到数据不外泄，以及你在公开/分享前应做的检查。

---

## 1. 默认的隐私设计

| 原则 | 实现 |
|------|------|
| **数据不出网** | 所有模型调用默认指向 `127.0.0.1`，无外部 API |
| **密钥不入库** | API Key 通过环境变量传入，脚本内不写死任何密钥 |
| **真实数据不入库** | `.gitignore` 排除台账、知识库、输出目录 |
| **示例数据虚构** | `examples/` 中公司、编号、证书全部为演示用虚构数据 |
| **最小化输出** | 只生成结论与引用来源，不上传原始文件 |

---

## 2. 网络边界

工具的出站请求只有以下几类，且都应在内网：

| 目标 | 用途 | 是否必需 |
|------|------|---------|
| 本地 LLM 服务（`/v1/chat/completions`） | 抽取、生成 | 是 |
| 本地 OCR 服务 | 扫描件解析 | 有扫描件时 |
| 本地 Embedding / Rerank | 检索 | 启用检索时 |
| RAGFlow API（`RAGFLOW_URL`） | 知识库检索 | 可选 |

> ⚠️ 请确保 `ROUTER_URL`、`OCR_API_BASE`、`RAGFLOW_URL` 均指向内网地址；
> 不要把企业知识库同步到任何公网托管服务。

---

## 3. 仓库隔离规则

`.gitignore` 已包含：

```gitignore
.env
*.env
*台账*.xlsx
*台账*.csv
*台账*.json
RAG/
knowledge_base/
data/
secrets/
credentials*
输出/
output/
```

**推荐做法**：把真实数据放在仓库**之外**的独立目录，通过命令行参数传入，避免误提交。

```bash
# 推荐目录布局（仓库只放代码与示例）
/projects/bid-assistant/        # 代码（可公开）
/data/company/                  # 私有数据（不进 git）
    ├── ledger.xlsx
    ├── knowledge_base/
    └── tenders/
```

运行示例：

```bash
python build_ledger.py --input /data/company/ledger.xlsx \
    --evidence-dir /data/company/knowledge_base \
    --out-prefix /data/company/ledger

python bid_assistant.py run /data/company/tenders/某项目.pdf \
    --ledger /data/company/ledger.unified.json \
    --out /data/company/output
```

---

## 4. 发布前的检查清单

在 `git commit` 之前执行：

```bash
# 1) 确认没有敏感文件被纳入
git status
git add -A --dry-run | sort

# 2) 确认忽略规则生效
git check-ignore -v .env 台账.xlsx RAG/ knowledge_base/ 输出/

# 3) 全仓库关键词扫描（把示例值替换为你自己的真实特征词）
grep -rniE "你的公司名|信用代码|身份证|手机号|@.*\.com|ragflow-[A-Za-z0-9]{16}" \
    --exclude-dir=.venv --exclude-dir=.git .
```

若扫描出结果，**先删除或脱敏，再提交**。

---

## 5. 数据处理的最佳实践

1. **分级存放**：公开代码 / 内部示例 / 真实数据三级分离。
2. **用环境变量管理凭据**：切勿把 API Key 写进脚本或文档。
3. **定期审计**：每次对外发布前重跑检查清单。
4. **模型侧隔离**：本地模型本身也可能缓存上下文；如涉及绝密内容，考虑物理隔离环境。
5. **传输加密**：若知识库与模型跨机部署，使用 HTTPS 或内网专线，并限制访问来源。

---

## 6. 责任声明

本工具仅做辅助分析与文本生成，**不构成法律或合规意见**。
最终投标决策与材料真实性由使用方负责。生成内容必须经人工复核。
