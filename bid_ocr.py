#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bid_ocr.py —— 本地 OCR 解析通道（Xiaomi-OCR-0 @ Model-Router :8001）

用于扫描件/图片型 PDF、图片文件的文本解析，全部本地推理，不调用外部模型。
能力：
  - PDF 逐页渲染 -> OCR 整页解析为 Markdown（表格转 Markdown，公式保留 LaTeX）
  - 图片文件直接 OCR
  - 检测 PDF 文本层是否为空，为空才启用 OCR（电子版 PDF 无需 OCR）

用法：
  from bid_ocr import LocalOCR
  ocr = LocalOCR()
  text = ocr.pdf_to_markdown("招标文件.pdf", dpi=200)
  text = ocr.image_to_text("页面.png")

说明：复用 RAG/批量OCR解析.py 的 OTSL->Markdown 转换思路（该脚本已实测稳定）。
"""
import base64
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import pymupdf  # PyMuPDF
from PIL import Image

Image.MAX_IMAGE_PIXELS = None

OCR_API_BASE = os.environ.get("OCR_API_BASE", "http://127.0.0.1:8001/v1").rstrip("/")
OCR_MODEL = os.environ.get("OCR_MODEL", "xiaomi-ocr")
OCR_TIMEOUT = int(os.environ.get("OCR_TIMEOUT", "300"))

# 整页解析提示词（与批量脚本一致：实测表格稳、公式出 LaTeX）
PROMPT_NATIVE = (
    "Extract all information from the main body of the document image and represent it "
    "in markdown format, ignoring headers and footers. Tables should be expressed in OTSL "
    "format, formulas in the document should be represented using LATEX format, and the "
    "parsing should be organized according to the reading order."
)
PROMPT_TEXT = "Extract the text in the image."

# ------------------------------------------------------------------ OTSL 表格转换
OTSL_TOKEN = re.compile(r"<(ched|rhed|fcel|ecel|ucel|lcel|srow|nl)>")
OTSL_CELL_TAGS = {"fcel", "ecel", "ucel", "lcel", "ched", "rhed"}


def _parse_otsl(block):
    tokens, pos = [], 0
    for m in OTSL_TOKEN.finditer(block):
        if m.start() > pos:
            tokens.append(("text", block[pos:m.start()]))
        tokens.append(("tag", m.group(1)))
        pos = m.end()
    if pos < len(block):
        tokens.append(("text", block[pos:]))
    rows, row, cell = [], [], None

    def flush():
        nonlocal cell
        if cell is not None:
            row.append(cell)
            cell = None

    for kind, val in tokens:
        if kind == "tag":
            if val == "nl":
                flush()
                if row:
                    rows.append(row)
                row = []
            elif val in OTSL_CELL_TAGS:
                flush()
                cell = {"kind": val, "buf": ""}
        elif cell is not None:
            cell["buf"] += val
        elif row:
            row[-1]["buf"] += val
    flush()
    if row:
        rows.append(row)
    return rows


def _resolve_merges(rows):
    out, prev = [], None
    for row in rows:
        line = []
        for idx, c in enumerate(row):
            v = c["buf"].strip()
            if c["kind"] == "ucel":
                v = prev[idx] if prev and idx < len(prev) else ""
            line.append(v)
        out.append(line)
        prev = line
    return out


def _render_table(rows):
    if not rows or not any(any(c for c in r) for r in rows):
        return ""
    ncol = max(len(r) for r in rows)
    grid = [r + [""] * (ncol - len(r)) for r in rows]

    def esc(s):
        return s.replace("|", "\\|").replace("\n", "<br>")

    lines = ["| " + " | ".join(esc(c) for c in grid[0]) + " |",
             "|" + "|".join(" --- " for _ in range(ncol)) + "|"]
    lines += ["| " + " | ".join(esc(c) for c in r) + " |" for r in grid[1:]]
    return "\n".join(lines)


def convert_tables(text):
    """把正文里成段的 OTSL 表格转成 Markdown 表格。"""
    if not text:
        return text
    matches = list(OTSL_TOKEN.finditer(text))
    if not matches:
        return text
    blocks, start, prev_end = [], matches[0].start(), matches[0].end()
    for m in matches[1:]:
        if "\n" in text[prev_end:m.start()]:
            blocks.append((start, prev_end))
            start = m.start()
        prev_end = m.end()
    blocks.append((start, prev_end))
    out, last = [], 0
    for s, e in blocks:
        out.append(text[last:s])
        rendered = _render_table(_resolve_merges(_parse_otsl(text[s:e])))
        out.append(rendered if rendered else text[s:e])
        last = e
    out.append(text[last:])
    return "".join(out)


# ------------------------------------------------------------------ OCR 客户端
class LocalOCR:
    def __init__(self, api_base=OCR_API_BASE, model=OCR_MODEL, timeout=OCR_TIMEOUT,
                 retries=3, prompt=None, max_tokens=8192, page_retries=2,
                 fail_ratio=0.5):
        self.api_base = api_base
        self.model = model
        self.timeout = timeout
        self.retries = retries              # 单次 HTTP 调用的重试次数
        self.page_retries = page_retries    # 单页整体重试次数（含 HTTP 重试）
        self.fail_ratio = fail_ratio        # 失败页数占比超过该值则判整体失败
        self.prompt = prompt or PROMPT_NATIVE
        self.max_tokens = max_tokens

    # ---- 底层 HTTP ----
    def _post(self, payload):
        req = urllib.request.Request(
            f"{self.api_base}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def ocr_image_bytes(self, png_bytes):
        """对 PNG 字节做整页解析，返回 Markdown。"""
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," +
                                       base64.b64encode(png_bytes).decode()}},
                {"type": "text", "text": self.prompt},
            ]}],
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        last_err = None
        for attempt in range(self.retries):
            try:
                body = self._post(payload)
                content = body["choices"][0]["message"]["content"] or ""
                finish = body["choices"][0].get("finish_reason", "")
                text = strip_fences(content)
                return convert_tables(text), finish
            except Exception as exc:
                last_err = exc
                time.sleep(min(2 * (attempt + 1), 10))
        raise RuntimeError(f"OCR 调用失败（重试 {self.retries} 次）：{last_err}")

    # ---- PDF ----
    def pdf_text_layer_len(self, path):
        doc = pymupdf.open(path)
        try:
            return sum(len((p.get_text() or "").strip()) for p in doc)
        finally:
            doc.close()

    def _ocr_page_with_retry(self, png_bytes):
        """单页 OCR，失败时在页级重试若干次。返回 (markdown, finish_reason)。"""
        last_err = None
        for attempt in range(1, max(1, self.page_retries) + 1):
            try:
                return self.ocr_image_bytes(png_bytes)
            except Exception as e:
                last_err = e
                if attempt < self.page_retries:
                    wait = min(2 ** (attempt - 1), 20)
                    print(f"    [OCR] 本页第 {attempt} 次失败（{type(e).__name__}），"
                          f"{wait}s 后重试", file=sys.stderr)
                    time.sleep(wait)
        raise RuntimeError(f"单页 OCR 重试 {self.page_retries} 次仍失败：{last_err}")

    def pdf_to_markdown(self, path, dpi=200, max_side=3000):
        """逐页 OCR。返回 (markdown, meta)。

        单页失败不中断整份文档：记录到 meta['failed_pages'] 并写入占位文本；
        当失败页数占比超过 fail_ratio 时判定整体失败并抛错，交由上层处理。
        """
        doc = pymupdf.open(path)
        pages = []
        failed = {}
        try:
            total = doc.page_count
            for i in range(total):
                page_no = i + 1
                try:
                    pix = doc[i].get_pixmap(dpi=dpi)
                    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                    png = _to_png_bytes(img, max_side)
                    md, finish = self._ocr_page_with_retry(png)
                    pages.append({"page": page_no, "text": md,
                                  "truncated": finish == "length"})
                except Exception as e:
                    failed[page_no] = f"{type(e).__name__}: {e}"
                    pages.append({"page": page_no,
                                  "text": f"[OCR 失败（第 {page_no} 页）：{e}]",
                                  "truncated": False})
        finally:
            doc.close()

        body = "\n\n".join(f"<!-- page: {p['page']} -->\n\n{p['text']}" for p in pages)
        ratio = (len(failed) / total) if total else 0.0
        meta = {"pages": total, "failed_pages": sorted(failed),
                "fail_ratio": round(ratio, 3)}
        if failed and (ratio > self.fail_ratio or not any(
                p["page"] not in failed for p in pages)):
            raise RuntimeError(
                f"OCR 失败页数过多：{sorted(failed)}（占比 {ratio:.0%}）")
        return body, meta

    # ---- 图片 ----
    def image_to_text(self, path, max_side=3000):
        img = Image.open(path)
        png = _to_png_bytes(img, max_side)
        md, finish = self._ocr_page_with_retry(png)
        return md, {"truncated": finish == "length"}


def _cap_image(img, max_side):
    w, h = img.size
    if max(w, h) <= max_side:
        return img
    scale = max_side / max(w, h)
    return img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)


def _to_png_bytes(img, max_side=3000):
    buf = io.BytesIO()
    _cap_image(img.convert("RGB"), max_side).save(buf, format="PNG")
    return buf.getvalue()


def strip_fences(text):
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()[1:]
        while lines and lines[-1].strip().startswith("```"):
            lines.pop()
        t = "\n".join(lines).strip()
    return t


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("用法: python bid_ocr.py <pdf或图片路径> [--dpi 200]")
        sys.exit(1)
    path = sys.argv[1]
    dpi = 200
    if "--dpi" in sys.argv:
        dpi = int(sys.argv[sys.argv.index("--dpi") + 1])
    ocr = LocalOCR()
    if path.lower().endswith(".pdf"):
        txt, meta = ocr.pdf_to_markdown(path, dpi=dpi)
    else:
        txt, meta = ocr.image_to_text(path)
    print(txt)
    print(f"\n<!-- OCR meta: {meta} -->", file=sys.stderr)
