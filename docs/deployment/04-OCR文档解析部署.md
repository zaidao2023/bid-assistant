# 04 · OCR（文档解析模型）部署

OCR 角色把**扫描件 PDF / 图片**解析为结构化文本，是投标场景的关键入口。

---

## 1. 模型形态

常见选择：

| 类型 | 说明 |
|------|------|
| 通用文档多模态 VLM | 整页解析，输出 Markdown / OTSL 表格 / LaTeX 公式 |
| 传统 OCR 引擎 | 轻量、速度快，但对复杂版面与表格结构支持弱 |

本教程以**文档多模态 VLM** 为例（vLLM 多模态接口）。

---

## 2. 启动

```bash
export VLLM_PLUGINS=ascend                       # 昇腾环境
export ASCEND_RT_VISIBLE_DEVICES=<卡号>

vllm serve <OCR 模型目录> \
  --host 0.0.0.0 --port 8001 \
  --served-model-name <OCR模型ID> \
  --trust-remote-code \
  --max-num-seqs 32 \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.85 \
  --dtype float16 \
  --limit-mm-per-prompt '{"image":4}'
```

要点：

- `--limit-mm-per-prompt` 控制单请求可带图片数，按需设置；
- `--gpu-memory-utilization` 可与主模型错峰时调低；
- 混合线性注意力（如 Mamba 类）模型可能需要额外参数，详见所用模型的部署说明。

---

## 3. 调用示例

多模态模型走 `/v1/chat/completions`，把图片编码为 data URI：

```python
import base64, io, json, urllib.request

def ocr_page(image_path, prompt):
    buf = io.BytesIO()
    with open(image_path, "rb") as f:
        buf.write(f.read())
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    body = {
        "model": "<OCR模型ID>",
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "text", "text": prompt},
        ]}],
        "temperature": 0,
        "max_tokens": 8192,
    }
    req = urllib.request.Request(
        "http://127.0.0.1:8001/v1/chat/completions",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]
```

推荐提示词（实测稳定）：

```
Extract all information from the main body of the document image and represent it
in markdown format, ignoring headers and footers. Tables should be expressed in
OTSL format, formulas in LATEX format, organized by reading order.
```

> **输出格式**：模型对表格固定输出 OTSL（`<ched>/<fcel>/<nl>` 等标记），
> 本项目在 `bid_ocr.py` 中已内置 OTSL→Markdown 转换，可直接复用。

---

## 4. 分辨率与性能

- PDF 渲染 DPI：常规文件 200 够用；小字密集可用 300。
- DPI 越高越慢，且受 `--max-model-len` 约束；建议限制单页最长边（如 3000 px）。
- 并发不是越高越好：实测某 0.8B 模型 8 路并发即跑满算力，16/32 反而因调度竞争变慢。

---

## 5. 客户端接入

```ini
OCR_API_BASE=http://127.0.0.1:8001/v1
OCR_MODEL=<OCR模型ID>
OCR_TIMEOUT=300
OCR_TEXT_THRESHOLD=200      # 文本层低于该字数视为扫描件，自动走 OCR
```

---

## 6. 常见问题

**Q：扫描件解析乱序/漏表格？**
A：优先提高 DPI；检查是否正确传入整页提示词；必要时按页拆分并逐页重试。

**Q：图片超大导致失败？**
A：先缩放到最长边上限再编码；同时确认 `--max-model-len` 足够。

**Q：能否不用 OCR？**
A：电子版 PDF 会直接取文本层；只有扫描件/图片才需要 OCR。
