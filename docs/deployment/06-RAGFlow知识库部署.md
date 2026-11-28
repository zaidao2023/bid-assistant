# 06 · RAGFlow 知识库部署

知识库为「检索召回」与「标书证据溯源」提供支撑。推荐使用 **RAGFlow**（也可替换为其他
支持向量 + 关键词检索的服务）。

---

## 1. 用 Docker Compose 启动（参考）

```bash
git clone https://github.com/infiniflow/ragflow.git
cd ragflow/docker
docker compose -f docker-compose.yml up -d
docker compose ps          # 确认依赖服务均已起来
```

访问 `http://<主机IP>:9380`，初始管理员账号见其官方文档。

> 生产部署请修改默认数据库/对象存储密码，并限制管理端口暴露范围。

---

## 2. 接入本地模型

在 RAGFlow 中配置以下模型（均指向你的本地 OpenAI 兼容地址）：

| 用途 | 说明 |
|------|------|
| Chat / LLM | 抽取与生成 |
| Embedding | 知识库向量化 |
| Rerank | 检索重排 |

示例（本地路由层地址）：

```ini
LLM   baseURL = http://127.0.0.1:8010/v1     model = <你的LLM模型ID>
EMBED baseURL = http://127.0.0.1:8010/v1     model = <你的embedding模型ID>
RERANK baseURL = http://127.0.0.1:8010/v1    model = <你的rerank模型ID>
```

> **Embedding 版本必须一致**：建库时用哪个 embedding，检索时就必须用同一个。
> 更换模型后**务必重建索引**，否则检索质量会明显下降。

---

## 3. 数据集组织建议

按类别拆分数据集，便于过滤与提高匹配精度：

```
企业资质 / 软件著作权 / 专利 / 产品资料（规格书·白皮书） / 解决方案 / 检测报告 / 其他
```

上传时的注意事项：

- 扫描件确保清晰，必要时提高分辨率；
- 给文档补充有意义的标题（影响切块与命中）；
- 定期清理过期版本，避免同一证书多版本造成召回混乱；
- 保留原始 PDF，解析文本仅用于检索与引用定位。

---

## 4. 获取 API Key

路径：**Web 界面 → 右上角头像 → API → 复制 API Key**（形如 `ragflow-xxxxxxxx`）。

写入本项目配置：

```ini
RAGFLOW_URL=http://127.0.0.1:9380
RAGFLOW_API_KEY=ragflow-xxxxxxxx
```

> API Key 属敏感凭据，**不要提交到仓库**（`.env` 已在 `.gitignore` 中）。

---

## 5. 验证检索

可用 RAGFlow 页面上的「检索测试」，或调用接口验证（数据集 ID 从 `/api/v1/datasets` 获取）：

```python
import json, urllib.request

KEY = "ragflow-xxxxxxxx"
BASE = "http://127.0.0.1:9380"

def datasets():
    req = urllib.request.Request(BASE + "/api/v1/datasets",
                                 headers={"Authorization": f"Bearer {KEY}"})
    return [d["id"] for d in json.loads(urllib.request.urlopen(req).read())["data"]]

body = {
    "question": "ISO9001 质量管理体系认证",
    "dataset_ids": datasets(),
    "page": 1, "page_size": 3,
    "similarity_threshold": 0.2,
    "vector_similarity_weight": 0.3,
    "top_k": 5,
}
req = urllib.request.Request(BASE + "/api/v1/retrieval",
                             data=json.dumps(body).encode(),
                             headers={"Authorization": f"Bearer {KEY}",
                                      "Content-Type": "application/json"})
res = json.loads(urllib.request.urlopen(req).read())
for ch in (res.get("data") or {}).get("chunks", []):
    print(round(ch.get("similarity", 0), 3), ch.get("document_keyword"), ch.get("content", "")[:60])
```

本项目也提供只读自检脚本，可快速确认数据集是否可达：

```bash
python scripts/check_services.py
```

---

## 6. 不使用 RAGFlow 的情况

本项目的检索层是可替换的：`bid_assistant.py` 中的 `RAGFlowRetriever`
封装了全部检索交互，替换实现即可接入其他服务。

也可以临时关闭检索：

```bash
python bid_assistant.py run 招标文件.pdf --no-ragflow
```

但这样会失去证据召回与引用溯源能力，**不建议用于正式投标**。

---

## 7. 常见问题

**Q：检索结果差？**
A：先确认建库与检索的 embedding 一致且已重建索引；再检查切块大小与相似度阈值。

**Q：中文长文档切片不合理？**
A：调整解析参数（切块长度、重叠），并保留表格/章节结构；关键长表单独成块。

**Q：API 调用 401？**
A：检查 API Key 是否正确、是否被复制时带上了多余空格。
