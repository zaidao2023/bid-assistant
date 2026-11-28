# 模型部署与环境搭建

> 本项目是**学习项目**，部署脚本与步骤仍在持续优化。本文给出经过验证的思路与可直接套用的模板，
> 具体参数请按你的硬件与模型版本调整。

> 📚 **更详细的分步教程见 [`docs/deployment/`](deployment/README.md)**：
> 环境准备、LLM / Embedding / Rerank / OCR 部署、多模型路由与资源调度、RAGFlow 知识库部署，
> 并附参数化启动模板 [`examples/deploy/start-vllm.sh`](../examples/deploy/start-vllm.sh)。
> 本文件是其速查版。

投标助手要求**全部模型本地部署**。本文覆盖四类模型角色的部署、聚合路由、知识库搭建与自检。

---

## 1. 需要哪些模型

| 角色 | 作用 | 接口 | 是否必需 |
|------|------|------|---------|
| LLM（对话大模型） | 抽取招标要求、撰写标书 | `/v1/chat/completions` | ✅ 必需 |
| OCR（文档多模态） | 扫描件/图片解析、表格识别 | `/v1/chat/completions`（多模态） | 有扫描件时必需 |
| Embedding（嵌入） | 知识库向量化与检索 | `/v1/embeddings` | 启用检索时必需 |
| Rerank（重排） | 检索结果重排 | `/v1/rerank` 或兼容实现 | 可选（提升检索质量） |
| 知识库服务 | 文档切块、向量+关键词检索 | HTTP API（如 RAGFlow） | 可选 |

> **算力紧张时的合并策略**：LLM 与 OCR 可使用同一个多模态模型；Embedding/Rerank 这类
> 小模型可与主模型分时复用同一张加速卡（用完释放，需要时再加载）。

---

## 2. 部署形态与硬件建议

| 形态 | 适用 | 说明 |
|------|------|------|
| 单机工作站 | 1~3 人 | 一台带 GPU / 昇腾 NPU 的主机即可跑通全流程 |
| 内网服务器 | 多人共用 | 模型与知识库集中部署，客户端调用本地 API |
| 离线内网 | 强隔离 | 完全断网运行 |

**显存/内存经验值**（仅供估算，实际以模型与并发为准）：

- 7B~14B 级对话模型：单卡 16~24 GB 显存可起步，FP16；开启 KV cache 后并发更高。
- 0.5B~1B 级 Embedding/Rerank：通常个位数 GB，可与主模型分时共卡。
- 文档多模态 OCR：视分辨率而定，建议限制单页最长边（默认 3000 px）。

---

## 3. 选择推理框架

常见可选（任一即可，只要暴露 OpenAI 兼容接口）：

| 框架 | 特点 |
|------|------|
| vLLM | 高吞吐、支持多模态与 pooling（embedding/rerank），生产常用 |
| SGLang | 高性能，RadixAttention 适合多轮/长文 |
| Ollama | 上手最简单，适合快速体验 |
| llama.cpp / LMDeploy / MindIE 等 | 特定硬件或轻量场景 |

### 3.1 最简体验（Ollama 示例）

```bash
ollama pull qwen2.5:14b
ollama serve
# 验证
curl http://127.0.0.1:11434/v1/models
```

把 `ROUTER_URL` 指向 `http://127.0.0.1:11434/v1` 即可。

### 3.2 生产常用（vLLM 示例）

```bash
# 对话模型
vllm serve /path/to/Qwen --served-model-name llm \
    --host 0.0.0.0 --port 8000 --tensor-parallel-size 2 --trust-remote-code

# Embedding（pooling 模式）
vllm serve /path/to/Qwen3-Embedding-0.6B --runner pooling \
    --served-model-name embedding --host 0.0.0.0 --port 8002

# Rerank（以 Qwen3-Reranker 为例，需指定分类架构）
vllm serve /path/to/Qwen3-Reranker-0.6B --runner pooling \
    --served-model-name rerank --host 0.0.0.0 --port 8003 \
    --hf_overrides '{"architectures":["Qwen3ForSequenceClassification"]}'
```

### 3.3 昇腾 NPU 参考（MindIE / vLLm-Ascend）

若使用 Atlas 300I DUO / 310P 等昇腾加速卡，可用 vLLM-Ascend 镜像部署，要点：

- 设置 `ASCEND_RT_VISIBLE_DEVICES` 指定卡号；
- 打开插件：`export VLLM_PLUGINS=ascend`；
- Embedding/Rerank 可开启 **sleep mode**（`/sleep`、`/wake_up`）以分时复用显存，
  部分混合架构模型（如 Mamba/MTP）**不要**启用 sleep mode，否则唤醒会破坏引擎状态；
- 注意 `--max-model-len` 需覆盖知识库最长切片，否则检索时会报超长错误。

> 上述为经验性提示，具体以你所用的昇腾镜像与模型卡为准。

---

## 4. 统一路由层（推荐）

当多个模型分布在不同端口时，建议在前面加一个**统一路由层**，对上层只暴露一套
OpenAI 兼容接口，并按「路径 / 请求体 model 字段」转发到对应后端，同时支持：

- 自动唤醒 sleep 中的小模型；
- `/v1/models` 聚合所有后端，对客户端呈现统一模型列表；
- 故障转移与超时控制。

这样应用侧只需配置一个地址：

```ini
ROUTER_URL=http://127.0.0.1:8010/v1
LLM_MODEL=<你的对话模型名>
OCR_API_BASE=http://127.0.0.1:8010/v1     # 若 router 也代理 OCR
OCR_MODEL=<你的OCR模型名>
```

参考实现可按你的后端数量自行编写（一个小的 HTTP 转发服务即可），本仓库不强制。

---

## 5. 知识库（RAGFlow）部署

知识库用于**检索召回**与**标书证据溯源**，可选但强烈建议。

### 5.1 用 Docker Compose 起 RAGFlow（参考）

```bash
git clone https://github.com/infiniflow/ragflow.git
cd ragflow/docker
docker compose -f docker-compose.yml up -d
```

访问 `http://<主机IP>:9380`，默认账号见其官方文档。

### 5.2 关键配置

1. **把 LLM / Embedding / Rerank 指向本地**：在 RAGFlow 模型配置中填写本地 OpenAI 兼容地址。
2. **Embedding 版本一致性**：建库用的嵌入模型必须与检索时一致；更换后**重建索引**。
3. **按类别建数据集**：如「企业资质」「软著」「专利」「产品资料」「解决方案」。
4. **获取 API Key**：Web → 头像 → API → 复制，填入 `.env` 的 `RAGFLOW_API_KEY`。

### 5.3 不用 RAGFlow 也行

本项目的检索层是可替换的（`bid_assistant.py` 中的 `RAGFlowRetriever`）。
也可加 `--no-ragflow` 只做台账规则匹配（不推荐用于正式投标，证据链会缺失）。

---

## 6. 一键自检

部署完成后运行：

```bash
python scripts/check_services.py
```

期望输出：

```
✔ LLM/Router  http://127.0.0.1:8010/v1                     OK  {...}
✔ OCR         http://127.0.0.1:8001/v1                     OK  {...}
✔ RAGFlow     http://127.0.0.1:9380                        OK  {...}
全部服务可达。
```

若某项不可达，回到对应小节检查端口、模型名与容器日志。

---

## 7. 常见问题

**Q：模型服务起不来 / 显存不够？**
A：降低并发（`--max-num-seqs`）、缩短上下文（`--max-model-len`）、或把非实时的小模型
改为按需唤醒；LLM 与 OCR 分开部署在不同卡上。

**Q：Embedding/Rerank 每次检索都要冷启动很慢？**
A：路由层设置自动唤醒 + 合理的调用超时；或让这两个小模型常驻低频卡。

**Q：RAGFlow 检索结果差？**
A：先确认建库与检索用的是同一个嵌入模型；再确认切块大小与阈值设置合理。

**Q：OCR 对某类扫描件效果差？**
A：提高渲染 DPI（`--dpi 300`）；对低质量原件，关键页仍需人工核对。

---

## 8. 部署清单（Checklist）

- [ ] LLM 服务可访问且模型名正确
- [ ] OCR 服务可访问（有扫描件时）
- [ ] Embedding / Rerank 可访问（启用检索时）
- [ ] 知识库服务可访问，已建库并完成索引
- [ ] `.env` 已配置且**未提交**到仓库
- [ ] `python scripts/check_services.py` 全部通过
- [ ] 用 `examples/` 虚构数据跑通一次全流程
