#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bid_assistant.py —— 投标助手最小闭环（全本地）

流程： 招标文件 → ①解析 → ②资格要求抽取(本地 LLM qwen3.5) → ③台账规则匹配
       → ④输出《资质缺失清单》

设计：
  - 解析：纯本地（PDF/DOCX/MD/TXT）。
  - 抽取：调用本地 Model-Router 上的 qwen3.5（:8010），失败或 --no-llm 时
          自动降级为纯规则抽取，保证闭环始终可跑。
  - 匹配：完全确定性规则，基于《资质台账.unified.json》，不调用任何模型。

用法：
  python bid_assistant.py run 招标文件.pdf
  python bid_assistant.py run 招标文件.pdf --no-llm
  python bid_assistant.py run 招标文件.pdf --ledger 资质台账.unified.json --out 投标输出
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
import zipfile

from docx import Document as DocxDocument
from pypdf import PdfReader

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LEDGER = os.path.join(BASE, "资质台账.unified.json")
DEFAULT_OUT = os.path.join(BASE, "投标输出")

ROUTER_URL = os.environ.get("ROUTER_URL", "http://127.0.0.1:8010/v1")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.5")
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "180"))
LLM_RETRIES = int(os.environ.get("LLM_RETRIES", "2"))       # 额外重试次数
LLM_RETRY_BACKOFF = float(os.environ.get("LLM_RETRY_BACKOFF", "2"))  # 退避基数（秒）

# 抽取提示词：要求输出结构化 JSON
EXTRACT_PROMPT = """你是招投标专家。请从下面的招标文件正文中，抽取投标人需要满足的**资格条件/要求**。

要求：
1. 逐条抽取，不要遗漏任何资格、资质、认证、财务、业绩、人员类要求；
2. 忽略纯格式要求（如排版、页数），但保留"废标条款"中涉及资格的表述；
3. 每条给出：type（qualification/finance/performance/personnel/device/credit/format/veto/scoring）、
   name（资质或要求名称，简短）、level（必备/加分/一般）、quantity（数字，没有则 1）、
   raw_text（原文片段）、aliases（同义词列表）、evidence_hint（应提供的证明材料提示）。

只输出 JSON，格式：
{"requirements":[{"id":"R-001","type":"qualification","name":"...","level":"必备","quantity":1,"raw_text":"...","aliases":["..."],"evidence_hint":"..."}]}

招标文件正文：
"""


# ----------------------------------------------------------------------------
# ① 文档解析
# ----------------------------------------------------------------------------
# 文本层低于该字数视为扫描件，启用本地 OCR
OCR_TEXT_THRESHOLD = int(os.environ.get("OCR_TEXT_THRESHOLD", "200"))


def parse_document(path, ocr=None):
    """解析招标文件。电子版走文本层；扫描件/图片走本地 OCR。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".txt"):
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(), {"mode": "text"}
    if ext == ".pdf":
        reader = PdfReader(path)
        parts = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
        text = "\n".join(parts)
        meta = {"mode": "pdftext", "pages": len(reader.pages)}
        if len(text.strip()) < OCR_TEXT_THRESHOLD:
            # 扫描件：走本地 OCR
            if ocr is None:
                try:
                    from bid_ocr import LocalOCR
                    ocr = LocalOCR()
                except Exception as e:
                    text += f"\n\n[警告：PDF 提取文本仅 {len(text.strip())} 字（疑似扫描件），且本地 OCR 初始化失败({e})]"
                    return text, meta
            try:
                md, ocrmeta = ocr.pdf_to_markdown(path)
                md = strip_page_markers(md) + f"\n\n<!-- OCR 解析：{ocrmeta['pages']} 页 -->"
                meta = {"mode": "ocr", "pages": ocrmeta["pages"],
                        "truncated_pages": ocrmeta.get("truncated_pages", [])}
                return md, meta
            except Exception as e:
                text += f"\n\n[警告：本地 OCR 解析失败({e})，请检查 :8001 OCR 服务或改用人工录入]"
                return text, meta
        return text, meta
    if ext == ".docx":
        doc = DocxDocument(path)
        return "\n".join(p.text for p in doc.paragraphs if p.text), {"mode": "docx"}
    if ext == ".doc":
        raise RuntimeError(".doc 旧格式暂不支持，请另存为 .docx")
    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"):
        if ocr is None:
            try:
                from bid_ocr import LocalOCR
                ocr = LocalOCR()
            except Exception as e:
                raise RuntimeError(f"本地 OCR 初始化失败：{e}")
        md, m = ocr.image_to_text(path)
        return md, {"mode": "ocr-image", "truncated": m.get("truncated")}
    raise RuntimeError(f"不支持的文件类型: {ext}")


def strip_page_markers(md):
    """去掉 OCR 输出中的页标记注释，便于下游切块。"""
    return re.sub(r"<!-- page: \d+ -->\s*", "", md or "").strip()


# ----------------------------------------------------------------------------
# ② 要求抽取
# ----------------------------------------------------------------------------
def _post_llm(text):
    body = json.dumps({
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": EXTRACT_PROMPT + text}],
        "temperature": 0,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    last_err = None
    for attempt in range(1, LLM_RETRIES + 2):  # 首次 + 额外重试
        req = urllib.request.Request(
            ROUTER_URL + "/chat/completions", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except Exception as e:
            last_err = e
            if attempt <= LLM_RETRIES:
                wait = min(LLM_RETRY_BACKOFF * (2 ** (attempt - 1)), 30)
                print(f"  [抽取] 本地模型第 {attempt} 次失败（{type(e).__name__}），"
                      f"{wait:.0f}s 后重试", flush=True)
                time.sleep(wait)
    raise RuntimeError(f"本地模型调用失败（已重试 {LLM_RETRIES} 次）：{last_err}")


def _parse_json_block(content):
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```[a-zA-Z]*\n?", "", content)
        content = re.sub(r"\n?```$", "", content)
    start, end = content.find("{"), content.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(content[start:end + 1])
    raise ValueError("未找到 JSON")


def extract_requirements(text, use_llm=True):
    if use_llm:
        try:
            content = _post_llm(text)
            data = _parse_json_block(content)
            reqs = data.get("requirements", [])
            print(f"  [抽取] 本地 LLM 抽取成功，共 {len(reqs)} 条")
            return reqs, "llm"
        except Exception as e:
            print(f"  [抽取] 本地 LLM 调用失败({e})，降级为规则抽取")
    reqs = _rule_extract(text)
    print(f"  [抽取] 规则抽取，共 {len(reqs)} 条")
    return reqs, "rule"


# 规则抽取：按关键词切句，兜底方案
RULE_KEYS = ["资格", "资质", "认证", "证书", "要求", "具备", "须有", "应提供",
             "注册资本", "业绩", "人员", "财务", "信用", "检测", "软著", "专利"]


def _rule_extract(text):
    reqs = []
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.split("\n") if l.strip()]
    idx = 0
    for ln in lines:
        if any(k in ln for k in RULE_KEYS) and len(ln) >= 8:
            idx += 1
            reqs.append({
                "id": f"R-{idx:03d}",
                "type": "qualification",
                "name": ln[:40],
                "level": "必备",
                "quantity": 1,
                "raw_text": ln,
                "aliases": [],
                "evidence_hint": "",
            })
    return reqs


# ----------------------------------------------------------------------------
# RAGFlow 检索（召回层：规则未命中时，用企业知识库补充疑似证据）
# ----------------------------------------------------------------------------
RAGFLOW_URL = os.environ.get("RAGFLOW_URL", "http://127.0.0.1:9380")
RAGFLOW_API_KEY = os.environ.get("RAGFLOW_API_KEY", "")
REVIEW_THRESHOLD = float(os.environ.get("REVIEW_THRESHOLD", "0.35"))
RETRIEVAL_RETRIES = int(os.environ.get("RETRIEVAL_RETRIES", "2"))  # 额外重试次数

# 只有这些类型的要求才做检索召回；财务/业绩/人员类知识库无对应文档，
# 检索只会产生无关低分命中，直接判缺失更准确
RETRIEVAL_TYPES = ("qualification", "credit", None)


class RAGFlowRetriever:
    """封装 RAGFlow /api/v1/retrieval，全部走本地知识库与本地模型。"""

    def __init__(self, base_url=RAGFLOW_URL, api_key=RAGFLOW_API_KEY,
                 dataset_ids=None, timeout=120):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dataset_ids = dataset_ids
        self.timeout = timeout
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def _request(self, method, path, body=None):
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={**self._headers,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def list_datasets(self):
        if self.dataset_ids:
            return list(self.dataset_ids)
        data = self._request("GET", "/api/v1/datasets").get("data") or []
        return [d["id"] for d in data]

    def list_document_names(self):
        """列出所有知识库中的文档名（全局白名单，用于引用校验）。"""
        names = set()
        for did in self.list_datasets():
            try:
                data = self._request("GET", f"/api/v1/datasets/{did}/documents").get("data") or {}
                for doc in data.get("docs") or []:
                    n = doc.get("name")
                    if n:
                        names.add(n)
            except Exception:
                continue
        return names

    def retrieve(self, query, top_k=3, threshold=REVIEW_THRESHOLD):
        """返回 [{'document','similarity','content'}, ...]，仅保留超过阈值的结果。

        失败时有限重试（适配 Embedding/Rerank 冷启动唤醒），仍失败则返回空列表，
        保持「召回层不阻断主流程」的语义。
        """
        if not self.api_key:
            return []
        last_err = None
        for attempt in range(1, RETRIEVAL_RETRIES + 2):
            try:
                ids = self.list_datasets()
                if not ids:
                    return []
                body = {
                    "question": query,
                    "dataset_ids": ids,
                    "page": 1, "page_size": top_k,
                    "similarity_threshold": threshold,
                    "vector_similarity_weight": 0.3,
                    "top_k": top_k,
                    "keyword": False,
                }
                res = self._request("POST", "/api/v1/retrieval", body)
                if res.get("code") != 0:
                    return []
                chunks = (res.get("data") or {}).get("chunks") or []
                out = []
                for ch in chunks:
                    sim = ch.get("similarity") or 0
                    if sim < threshold:
                        continue
                    out.append({
                        "document": ch.get("document_keyword") or ch.get("document_name") or "-",
                        "similarity": round(sim, 3),
                        "content": (ch.get("content") or "").replace("\n", " ")[:120],
                    })
                return out
            except Exception as e:
                last_err = e
                if attempt <= RETRIEVAL_RETRIES:
                    wait = min(2 ** (attempt - 1), 20)
                    print(f"      [检索] 第 {attempt} 次失败（{type(e).__name__}），"
                          f"{wait}s 后重试", flush=True)
                    time.sleep(wait)
        print(f"      [检索] RAGFlow 检索失败（已重试 {RETRIEVAL_RETRIES} 次），"
              f"跳过召回层：{last_err}")
        return []


# ----------------------------------------------------------------------------
# ③ 台账规则匹配
# ----------------------------------------------------------------------------
# 关键词 → (台账分类, 台账名称提示, 匹配类型 name/category)
CERT_RULES = [
    (["iso9001", "质量管理体系", "质量体系", "9001"], "企业资质", "质量管理体系认证证书 ISO9001", "name"),
    (["iso27001", "信息安全管理体系", "信息安全"], "企业资质", "信息安全管理体系认证证书 ISO27001", "name"),
    (["iso20000", "信息技术服务管理体系", "it服务管理"], "企业资质", "信息技术服务管理体系认证证书 ISO20000", "name"),
    (["iso14001", "环境管理体系"], "企业资质", "环境管理体系认证证书 ISO14001", "name"),
    (["iso45001", "职业健康安全"], "企业资质", "职业健康安全管理体系 ISO45001", "name"),
    (["iso"], "企业资质", None, "category"),
    (["高新", "高新技术企业"], "企业资质", None, "category"),
    (["专精特新"], "企业资质", "专精特新中小企业认证", "name"),
    (["创新型中小企业"], "企业资质", "创新型中小企业", "name"),
    (["信用", "aaa", "资信", "信用评价"], "企业资质", "企业信用评价AAA级信用企业", "name"),
    (["软著", "软件著作权", "计算机软件著作权"], "软件著作权", None, "category"),
    (["专利"], "专利", None, "category"),
    (["商标"], "商标", None, "category"),
    (["检测报告", "检测", "检验报告", "型式检验"], "产品检测认证", None, "category"),
    (["ccc", "ce ", "ce认证", "fcc", "rohs", "eyesafe", "海外认证", "光生物安全"], "产品检测认证", None, "category"),
    (["信创", "统信", "麒麟", "超云", "国产化", "兼容性互认", "互认证明"], "信创产品互认", None, "category"),
    (["团体标准", "标准"], "标准", None, "category"),
]

# 知识库台账通常不覆盖的类别，用于解释缺失原因
NON_LEDGER_HINTS = {
    "注册资本": "企业知识库无注册资本台账，需补充营业执照/验资材料",
    "注册资金": "企业知识库无注册资本台账，需补充营业执照/验资材料",
    "独立法人": "企业知识库无主体资格台账，需补充营业执照",
    "营业执照": "企业知识库无主体资格台账，需补充营业执照",
    "成立年限": "企业知识库无成立时间台账，需补充营业执照",
    "财务": "企业知识库无财务/审计类台账，需补充审计报告/财务报表",
    "审计": "企业知识库无财务/审计类台账，需补充审计报告",
    "业绩": "企业知识库无项目业绩台账，需补充合同/验收证明材料",
    "类似项目": "企业知识库无项目业绩台账，需补充合同/验收证明材料",
    "合同": "企业知识库无项目业绩台账，需补充合同/验收证明材料",
    "人员": "企业知识库无人员职称台账，需补充人员证书/社保证明",
    "职称": "企业知识库无人员职称台账，需补充人员证书/社保证明",
    "项目经理": "企业知识库无人员台账，需补充人员证书",
    "设备": "企业知识库无设备台账，需补充设备清单/发票",
}


def _availability(item):
    return item.get("可用性") or "待确认"


def _count_in_category(ledger, category):
    return len([x for x in ledger if x.get("资质分类") == category and _availability(x) == "有效"])


def _match_one(req, ledger):
    name = (req.get("name") or "") + " " + (req.get("raw_text") or "")
    name_l = name.lower()
    hit_rules = []
    for keys, category, hint, mode in CERT_RULES:
        if any(k.lower() in name_l for k in keys):
            hit_rules.append((keys, category, hint, mode))

    if not hit_rules:
        # 判断是否属于台账通常不覆盖的类别
        for hint_key, reason in NON_LEDGER_HINTS.items():
            if hint_key.lower() in name_l:
                return {"status": "missing", "matched_item": None,
                        "reason": reason, "evidence": []}
        return {"status": "missing", "matched_item": None,
                "reason": "未在企业知识库台账中检索到匹配资质，需人工确认或补证",
                "evidence": []}

    required = req.get("quantity") or 1
    try:
        required = int(str(required).strip())
    except (ValueError, TypeError):
        required = 1

    for keys, category, hint, mode in hit_rules:
        if mode == "category":
            available = _count_in_category(ledger, category)
            if available <= 0:
                return {"status": "missing", "matched_item": None,
                        "reason": f"台账中「{category}」类资质为 0 项", "evidence": []}
            items = [x for x in ledger if x.get("资质分类") == category]
            # 优先取名称命中关键词的条目，避免证据列表混入无关同类资质
            pref = [x for x in items
                    if any(k.lower() in (x.get("资质名称") or "").lower() for k in keys)]
            valid = [x for x in (pref or items) if _availability(x) == "有效"]
            if not valid:
                valid = [x for x in items if _availability(x) == "有效"]
            if required > len(valid):
                return {"status": "partial", "matched_item": valid[:required],
                        "reason": f"「{category}」有效资质 {len(valid)} 项，少于要求 {required} 项",
                        "evidence": [x.get("证书编号") for x in valid[:5]]}
            return {"status": "matched", "matched_item": valid[:required],
                    "reason": f"「{category}」有效资质 {len(valid)} 项，满足要求",
                    "evidence": [x.get("证书编号") for x in valid[:5]]}
        # name 模式：精确匹配名称提示
        target = hint.lower()
        for it in ledger:
            if it.get("资质分类") != category:
                continue
            if target in (it.get("资质名称") or "").lower() or \
               (it.get("资质名称") or "").lower() in target:
                if _availability(it) == "有效":
                    return {"status": "matched", "matched_item": it,
                            "reason": f"命中台账「{it['资质名称']}」",
                            "evidence": [it.get("证书编号")]}
                return {"status": "partial", "matched_item": it,
                        "reason": f"命中台账「{it['资质名称']}」但状态为 {it.get('状态')}，不可直接使用",
                        "evidence": [it.get("证书编号")]}
        # 名称未命中，回退到该分类
        valid = [x for x in ledger if x.get("资质分类") == category and _availability(x) == "有效"]
        if valid:
            return {"status": "matched", "matched_item": valid[0],
                    "reason": f"台账「{category}」类存在有效资质（名称未精确对应，需人工复核）",
                    "evidence": [x.get("证书编号") for x in valid[:3]]}
        return {"status": "missing", "matched_item": None,
                "reason": f"台账「{category}」类无有效资质", "evidence": []}

    return {"status": "missing", "matched_item": None,
            "reason": "未匹配到规则", "evidence": []}


def _review_query(req):
    parts = [req.get("name") or ""] + (req.get("aliases") or []) + [req.get("evidence_hint") or ""]
    return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()[:200]


def match_requirements(reqs, ledger, retriever=None):
    results = []
    for req in reqs:
        # 废标条款/评分标准/格式要求不属于资质项，单独提示，不计入缺失
        if (req.get("type") or "") in ("veto", "scoring", "format"):
            m = {"status": "info", "matched_item": None,
                 "reason": "非资质类要求，需人工核对（不参与资质匹配）",
                 "evidence": []}
        else:
            m = _match_one(req, ledger)
            # 规则未命中 → 用 RAGFlow 知识库做召回复核，避免误判缺失
            if m["status"] == "missing" and retriever is not None \
                    and (req.get("type") or "qualification") in RETRIEVAL_TYPES:
                hits = retriever.retrieve(_review_query(req))
                if hits:
                    m = {
                        "status": "review",
                        "matched_item": None,
                        "reason": "规则未命中，但知识库检索到疑似相关证据，需人工复核",
                        "evidence": [f"{h['document']}(相似度{h['similarity']}): {h['content']}"
                                     for h in hits],
                    }
        results.append({
            "requirement_id": req.get("id"),
            "name": req.get("name"),
            "type": req.get("type"),
            "level": req.get("level"),
            "quantity": req.get("quantity"),
            "raw_text": req.get("raw_text"),
            **m,
        })
    return results


# ----------------------------------------------------------------------------
# ④ 输出
# ----------------------------------------------------------------------------
def build_report(results, meta):
    matched = [r for r in results if r["status"] == "matched"]
    partial = [r for r in results if r["status"] == "partial"]
    review = [r for r in results if r["status"] == "review"]
    missing = [r for r in results if r["status"] == "missing"]
    info = [r for r in results if r["status"] == "info"]
    lines = ["# 资质匹配与缺失清单\n",
             f"- 招标要求总数：**{len(results)}**",
             f"- 已满足：**{len(matched)}**",
             f"- 部分满足：**{len(partial)}**",
             f"- 需人工复核：**{len(review)}**",
             f"- 缺失/不满足：**{len(missing)}**",
             f"- 非资质项（另行核对）：**{len(info)}**",
             f"- 抽取方式：{meta.get('extract_mode')} | 台账来源：{meta.get('ledger')} | "
             f"检索召回：{'已启用' if meta.get('ragflow') else '未启用'}\n",
             "## ❌ 缺失 / 不满足项（重点关注）\n"]
    if missing or partial:
        lines += ["| 编号 | 要求 | 等级 | 状态 | 原因 |", "|---|---|---|---|---|"]
        for r in missing + partial:
            lines.append(f"| {r['requirement_id']} | {r['name']} | {r.get('level')} | "
                         f"{r['status']} | {r['reason']} |")
    else:
        lines.append("无缺失项。")
    lines += ["\n## 🟡 需人工复核（规则未命中，但知识库检索到疑似证据）\n",
              "| 编号 | 要求 | 检索证据 |", "|---|---|---|"]
    if review:
        for r in review:
            ev = "<br>".join(r.get("evidence", [])) or "-"
            lines.append(f"| {r['requirement_id']} | {r['name']} | {ev} |")
    else:
        lines.append("无。")
    lines += ["\n## ✅ 已满足项\n", "| 编号 | 要求 | 命中资质 | 证据编号 |", "|---|---|---|---|"]
    for r in matched:
        items = r.get("matched_item") or []
        if isinstance(items, dict):
            items = [items]
        names = "；".join(i.get("资质名称", "") for i in items) or "-"
        ev = "；".join(e for e in r.get("evidence", []) if e) or "-"
        lines.append(f"| {r['requirement_id']} | {r['name']} | {names} | {ev} |")
    lines += ["\n## ⚠️ 部分满足项\n", "| 编号 | 要求 | 说明 |", "|---|---|---|"]
    if partial:
        for r in partial:
            lines.append(f"| {r['requirement_id']} | {r['name']} | {r['reason']} |")
    else:
        lines.append("无。")
    lines += ["\n## ℹ️ 非资质项（废标/评分/格式，需人工核对）\n", "| 编号 | 要求 | 说明 |", "|---|---|---|"]
    if info:
        for r in info:
            lines.append(f"| {r['requirement_id']} | {r['name']} | {r['reason']} |")
    else:
        lines.append("无。")
    return "\n".join(lines)


def _make_ocr(dpi=200):
    """惰性创建本地 OCR 客户端；失败返回 None（解析层会给出警告）。"""
    try:
        from bid_ocr import LocalOCR
        return LocalOCR()
    except Exception as e:
        print(f"  [解析] 本地 OCR 不可用：{e}")
        return None


def run(file_path, ledger_path, out_dir, use_llm, retriever=None, ocr=None):
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(file_path))[0]

    print(f"[1/4] 解析文档：{file_path}")
    text, parse_meta = parse_document(file_path, ocr=ocr)
    mode = parse_meta.get("mode", "?")
    extra = ""
    if parse_meta.get("pages"):
        extra += f"，{parse_meta['pages']} 页"
    if parse_meta.get("truncated_pages"):
        extra += f"，截断页 {parse_meta['truncated_pages']}"
    print(f"      解析完成（{mode}{extra}），文本长度 {len(text)} 字")

    print("[2/4] 抽取资格要求（本地模型）")
    reqs, mode = extract_requirements(text, use_llm=use_llm)

    print("[3/4] 加载台账并规则匹配" + ("（含 RAGFlow 检索召回）" if retriever else ""))
    with open(ledger_path, "r", encoding="utf-8") as f:
        ledger = json.load(f)["台账"]
    results = match_requirements(reqs, ledger, retriever=retriever)

    print("[4/4] 输出缺失清单")
    meta = {"extract_mode": mode, "ledger": os.path.basename(ledger_path),
            "source": os.path.basename(file_path), "ragflow": retriever is not None,
            "parse_mode": parse_meta.get("mode")}
    report = build_report(results, meta)

    base = os.path.join(out_dir, stem)
    with open(base + ".requirements.json", "w", encoding="utf-8") as f:
        json.dump(reqs, f, ensure_ascii=False, indent=2)
    with open(base + ".match.json", "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    with open(base + ".缺失清单.md", "w", encoding="utf-8") as f:
        f.write(report)

    n_miss = len([r for r in results if r["status"] == "missing"])
    n_part = len([r for r in results if r["status"] == "partial"])
    n_rev = len([r for r in results if r["status"] == "review"])
    n_info = len([r for r in results if r["status"] == "info"])
    print("\n========== 结果 ==========")
    print(f"要求总数: {len(results)}  已满足: {len(results)-n_miss-n_part-n_rev-n_info}  "
          f"部分满足: {n_part}  需复核: {n_rev}  缺失: {n_miss}  非资质项: {n_info}")
    print(f"缺失清单: {base}.缺失清单.md")
    print(f"匹配结果: {base}.match.json")
    return results


def main():
    ap = argparse.ArgumentParser(description="投标助手最小闭环（全本地）")
    sub = ap.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="完整执行：解析→抽取→匹配→缺失清单")
    run_p.add_argument("file", help="招标文件路径（pdf/docx/md/txt）")
    run_p.add_argument("--ledger", default=DEFAULT_LEDGER, help="资质台账 JSON 路径")
    run_p.add_argument("--out", default=DEFAULT_OUT, help="输出目录")
    run_p.add_argument("--no-llm", action="store_true", help="不调用本地 LLM，强制规则抽取")
    run_p.add_argument("--no-ocr", action="store_true", help="扫描件不走本地 OCR（仅取文本层）")
    run_p.add_argument("--dpi", type=int, default=200, help="OCR 渲染 DPI，默认 200")
    run_p.add_argument("--no-ragflow", action="store_true", help="不启用 RAGFlow 检索召回")
    run_p.add_argument("--ragflow-url", default=None, help="RAGFlow 地址，默认 http://127.0.0.1:9380")
    run_p.add_argument("--ragflow-key", default=None, help="RAGFlow API Key")
    run_p.add_argument("--datasets", default=None, help="指定数据集 ID，逗号分隔；默认全部")
    run_p.add_argument("--threshold", type=float, default=REVIEW_THRESHOLD,
                       help="检索相似度阈值，默认 0.2")

    args = ap.parse_args()
    if args.command != "run":
        ap.print_help()
        return 1

    retriever = None
    if not args.no_ragflow:
        key = args.ragflow_key or RAGFLOW_API_KEY
        if key:
            ds = [x.strip() for x in args.datasets.split(",") if x.strip()] if args.datasets else None
            retriever = RAGFlowRetriever(
                base_url=args.ragflow_url or RAGFLOW_URL,
                api_key=key, dataset_ids=ds)
            print(f"[检索] 已启用 RAGFlow 召回层：{retriever.base_url}（阈值 {args.threshold}）")
        else:
            print("[检索] 未提供 RAGFLOW_API_KEY，跳过 RAGFlow 召回层")
    ocr = None if args.no_ocr else _make_ocr(args.dpi)
    run(args.file, args.ledger, args.out, use_llm=not args.no_llm,
        retriever=retriever, ocr=ocr)
    return 0


if __name__ == "__main__":
    main()
