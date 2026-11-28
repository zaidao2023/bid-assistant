# 02 · LLM（对话大模型）部署

LLM 承担**要求抽取**与**标书生成**，是投标助手的必需角色。

---

## 1. 模型选择建议

| 规模 | 适用 |
|------|------|
| 4B~8B | 资源有限、以结构化抽取为主；长文生成需分章策略 |
| 14B~32B | 质量与成本较均衡，推荐默认选择 |
| 70B+ | 质量最好，但需多卡与高显存 |

提示词与流程工程对效果的影响很大：即使小模型，只要**分章生成 + 检索增强 + 引用约束**，
也能产出可用初稿（本项目即按此设计）。

---

## 2. 启动参数说明（vLLM）

```bash
export VLLM_PLUGINS=ascend                     # 昇腾环境需要；NVIDIA 可忽略
export ASCEND_RT_VISIBLE_DEVICES=<卡号>         # 昇腾：指定使用的 NPU

vllm serve <模型目录> \
  --host 0.0.0.0 --port 8000 \
  --served-model-name <模型ID> \
  --tensor-parallel-size <TP数> \
  --trust-remote-code \
  --max-num-seqs <并发> \
  --max-model-len <最大上下文> \
  --gpu-memory-utilization 0.90 \
  --dtype float16 \
  --enable-auto-tool-choice \        # 需要工具调用时
  --tool-call-parser <解析器名>       # 按模型选择
```

关键参数：

| 参数 | 说明 |
|------|------|
| `--served-model-name` | 对外暴露的模型名，客户端按此填写 |
| `--tensor-parallel-size` | 张量并行卡数，跨卡切分权重 |
| `--max-model-len` | 需 ≥ 你最长输入（含系统提示与证据）；过小会截断 |
| `--max-num-seqs` | 并发上限，显存紧张时调小 |
| `--gpu-memory-utilization` | 预留比例，多模型共卡时调低 |
| `--enable-sleep-mode` | 允许卸载到 CPU/按需唤醒（**部分混合架构模型不可用**，见第 5 章） |

> 若模型使用 Mamba/MTP 等混合架构，**不要开启 sleep mode**：实测休眠/唤醒可能破坏引擎
> KV cache / 状态，触发索引错乱与 EngineDeadError。这类模型保持常驻即可。

---

## 3. 验证

```bash
# 模型列表
curl -s http://127.0.0.1:8000/v1/models

# 对话补全
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<模型ID>",
    "messages": [{"role": "user", "content": "你好"}],
    "max_tokens": 64
  }'
```

若返回正常文本，说明服务可用。

### 关于“思考过程”输出

部分推理型模型会在 `content` 中先输出一段 `Thinking Process:` 再给正文，既占用 token 又干扰下游解析。
两种处理方式：

1. 请求参数关闭思考（如 vLLM 支持时传 `chat_template_kwargs={"enable_thinking": false}`）；
2. 或在应用层剥离（本项目的生成模块采用方式 1）。

---

## 4. 客户端接入

在本项目 `config.example.env` 中：

```ini
ROUTER_URL=http://127.0.0.1:8000/v1
LLM_MODEL=<模型ID>
LLM_TIMEOUT=300
LLM_RETRIES=2
```

---

## 5. 常见问题

**Q：报 `maximum context length`？**
A：提高 `--max-model-len`，或缩短输入；注意抽取任务要把系统提示 + 全文 + 示例都算进去。

**Q：显存不够 / 想和其他模型共卡？**
A：降低 `--gpu-memory-utilization` 与 `--max-num-seqs`；或将 Embedding/Rerank
设为按需唤醒（第 5 章）。

**Q：生成慢？**
A：降低并发、缩短 max-model-len；长文任务改为分章生成，避免单次超长输出。
