# 03 · Embedding 与 Rerank 部署

这两个角色服务于**知识库检索**：Embedding 负责召回候选，Rerank 负责精排。

---

## 1. Embedding（文本嵌入）

### 启动

```bash
export VLLM_PLUGINS=ascend                       # 昇腾环境
export ASCEND_RT_VISIBLE_DEVICES=<卡号>

vllm serve <embedding 模型目录> \
  --host 0.0.0.0 --port 8002 \
  --tensor-parallel-size 1 \
  --runner pooling \
  --served-model-name <embedding模型ID> \
  --trust-remote-code \
  --max-num-seqs 32 \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.90 \
  --dtype float16
```

要点：

- **`--runner pooling` 必须设置**：encoder-only 模型需以 pooling 模式运行，
  否则 chat 接口不可用（仅 `/v1/embeddings` 可用）。
- 模型目录通常自带 `1_Pooling/config.json`，vLLM 会据此识别 pooling 配置。
- 0.6B~1B 级模型单卡即可，`--tensor-parallel-size 1`。

### 验证

```bash
curl -s http://127.0.0.1:8002/v1/models

curl -s http://127.0.0.1:8002/v1/embeddings \
  -H "Content-Type: application/json" \
  -d '{"model":"<embedding模型ID>","input":["文本一","文本二"]}'
# 返回向量，维度与模型配置一致（如 1024 维）
```

---

## 2. Rerank（重排序）

### 启动

```bash
export VLLM_PLUGINS=ascend
export ASCEND_RT_VISIBLE_DEVICES=<卡号>

vllm serve <rerank 模型目录> \
  --host 0.0.0.0 --port 8003 \
  --tensor-parallel-size 1 \
  --runner pooling \
  --served-model-name <rerank模型ID> \
  --hf_overrides '{"architectures":["Qwen3ForSequenceClassification"],"classifier_from_token":["no","yes"],"is_original_qwen3_reranker":true}' \
  --trust-remote-code \
  --max-num-seqs 32 \
  --max-model-len 4096 \
  --gpu-memory-utilization 0.90 \
  --dtype float16
```

要点：

- **架构覆盖很关键**：cross-encoder rerank 模型需要 `--runner pooling` +
  `--hf_overrides` 指定分类架构。以 Qwen3-Reranker 为例应使用
  `Qwen3ForSequenceClassification`（其配置是 `Qwen3Config`；若误用带 VL 的架构会报
  “Invalid type of HuggingFace config”）。
- **`--max-model-len` 要覆盖「query + 最长切片」**：检索服务会把切片原文整体发给
  `/v1/rerank`。若按官方示例设成 1024，遇到较长切片会触发
  `maximum context length is 1024 tokens` 的 400 报错。放宽到 4096 更稳妥。

### 验证

```python
import requests

url = "http://127.0.0.1:8003/v1/rerank"
prefix = ('<|im_start|>system\nJudge whether the Document meets the requirements '
          'based on the Query and the Instruct provided. Note that the answer can '
          'only be "yes" or "no".<|im_end|>\n<|im_start|>user\n')
suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
instruction = "Given a web search query, retrieve relevant passages that answer the query"
query = "What is the capital of China?"
documents = [
    f"{prefix}<Instruct>: {instruction}\n<Query>: {query}\n<Document>: The capital of China is Beijing.{suffix}",
    f"{prefix}<Instruct>: {instruction}\n<Query>: {query}\n<Document>: Gravity is a force.{suffix}",
]
r = requests.post(url, json={"query": f"{prefix}<Instruct>: {instruction}\n<Query>: {query}\n",
                            "documents": documents})
print(r.json())
```

相关文档应得到高分（接近 1），无关文档接近 0。

---

## 3. 与知识库的配合

- 建库与检索必须使用**同一个** Embedding；更换后需重建索引。
- Rerank 只影响排序，不改变召回集合；检索质量差时优先排查 Embedding 与切块策略。

---

## 4. 常见问题

**Q：`/v1/embeddings` 返回 404？**
A：确认 `--runner pooling` 已设置，且调用的是 embeddings 接口而不是 chat 接口。

**Q：rerank 报上下文超长？**
A：提高 `--max-model-len`（建议 ≥ 最长切片 + query 的长度）。

**Q：检索结果不稳定？**
A：确认 Embedding/Rerank 版本在多次请求间一致；避免运行中切换模型。
