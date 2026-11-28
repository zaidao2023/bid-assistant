#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bid_generator.py —— 投标助手 Phase 3：标书分章生成（全本地）

流程： 读取上一步的抽取结果(requirements)与匹配结果(match)
       → ①资格通过性检查（必备资质缺失则拦截，--force 可跳过）
       → ②分章检索增强生成：每章先查 RAGFlow 企业知识库取证，再由本地
          qwen3.5 撰写，强制引用标注、证据不足标 [待补充]
       → ③确定性自检：引用可溯源校验、[待补充]统计、评分点覆盖、缺失提醒
       → ④导出 Markdown + DOCX + 自检报告 + 生成明细

用法：
  python bid_generator.py generate --req 投标输出/tender_sample.requirements.json \
      --match 投标输出/tender_sample.match.json --force

说明：生成调用本地 Model-Router 的 qwen3.5，通过 chat_template_kwargs 关闭
      思考过程，输出干净正文，避免思考内容占用 token 预算。
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

from bid_assistant import (RAGFlowRetriever, RAGFLOW_URL, RAGFLOW_API_KEY,
                           ROUTER_URL, LLM_MODEL)

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(BASE, "投标输出")

GEN_RETRIES = int(os.environ.get("GEN_RETRIES", "2"))              # 单章额外重试次数
GEN_RETRY_BACKOFF = float(os.environ.get("GEN_RETRY_BACKOFF", "3"))  # 退避基数（秒）
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "300"))

# 分章计划：标题、检索补充词、关联要求类型
CHAPTER_PLAN = [
    {"title": "一、投标人基本情况", "query_extra": "公司简介 企业资质 高新技术企业 信用评价 成立",
     "req_types": ["qualification", "credit"]},
    {"title": "二、技术方案", "query_extra": "技术方案 国产化适配 信创 虹膜识别 身份核验 算法",
     "req_types": ["qualification"]},
    {"title": "三、产品方案", "query_extra": "产品方案 虹膜采集设备 虹膜身份核查系统 产品规格 检测报告",
     "req_types": ["device", "performance"]},
    {"title": "四、实施方案", "query_extra": "实施方案 系统集成 部署 实施计划 项目管理",
     "req_types": ["qualification"]},
    {"title": "五、售后服务与培训", "query_extra": "售后服务 培训 运维 响应 技术支持",
     "req_types": []},
    {"title": "六、企业资质与能力证明", "query_extra": "资质认证 ISO 高新 软著 专利 检测报告 信创互认",
     "req_types": ["qualification", "credit", "performance"]},
]

GEN_PROMPT = """你是资深投标技术负责人，只依据【企业证据】撰写，严禁编造。

任务：撰写标书章节「{title}」。

【本章节要求】{section_requirement}
【相关招标要求】
{related_reqs}
【企业资质摘要】
{qual_summary}
【企业证据（必须引用，格式 [证据:文档名]）】
{evidence_block}

写作铁律：
1. 只使用上述证据。凡涉及资质、产品、参数、编号等事实，必须在句末标注引用，
   格式为 [证据:文档名]，例如：
   「本公司持有 ISO9001 质量管理体系认证证书（编号：<证书编号>）[证据:ISO9001.md]。」
2. 【企业资质摘要】中已核验通过的资质，可直接陈述，无需 [证据:] 引用；
   [证据:] 仅用于引用下方【企业证据】中列出的文档，不要引用证据中不存在的文档。
3. 证书编号、登记号、专利号、统一社会信用代码等关键编号，必须原样照抄证据中的
   编号，严禁改写、推测、补全或替换；证据里没有的编号一律不要出现。
4. 证据不足或无法佐证处，写「[待补充：……]」，不要写成「[证据:待补充：……]」。
5. 用 Markdown 撰写，可用 ### 组织小节；直接响应要求，不要空话套话，
   不要解释写作过程，不要输出与本章节无关的内容。"""

# 无检索证据时的降级提示词：基于已核验资质清单撰写，不强制引用
GEN_PROMPT_NO_EVIDENCE = """你是资深投标技术负责人。

任务：撰写标书章节「{title}」。

【本章节要求】{section_requirement}
【相关招标要求】
{related_reqs}
【企业已核验资质（可据此陈述，无需引用）】
{qual_summary}

要求：
1. 仅依据上方【已核验资质】撰写，不得编造资质、编号或参数；
2. 无法佐证的内容明确写「[待补充：……]」，不要伪造引用；
3. 关键编号如需出现，必须来自资质清单，不得改写；
4. 用 Markdown 撰写，直接响应要求，不要空话套话。"""


# ----------------------------------------------------------------------------
# 本地 LLM 调用（关闭思考过程，输出干净正文）
# ----------------------------------------------------------------------------
def chat(content, max_tokens=4096, temperature=0.4):
    body = json.dumps({
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": content}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode("utf-8")
    last_err = None
    for attempt in range(1, GEN_RETRIES + 2):  # 首次 + 额外重试
        req = urllib.request.Request(ROUTER_URL + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"].strip()
        except Exception as e:
            last_err = e
            if attempt <= GEN_RETRIES:
                wait = min(GEN_RETRY_BACKOFF * (2 ** (attempt - 1)), 30)
                print(f"    [生成] 本地模型第 {attempt} 次失败（{type(e).__name__}），"
                      f"{wait:.0f}s 后重试", flush=True)
                time.sleep(wait)
    raise RuntimeError(f"本地模型调用失败（已重试 {GEN_RETRIES} 次）：{last_err}")


# ----------------------------------------------------------------------------
# ① 资格通过性检查
# ----------------------------------------------------------------------------
def eligibility(match_results, force=False):
    missing = [r for r in match_results if r["status"] == "missing"]
    review = [r for r in match_results if r["status"] == "review"]
    hard_missing = [r for r in missing if (r.get("level") or "必备") == "必备"]
    if hard_missing and not force:
        return False, hard_missing
    return True, hard_missing


# ----------------------------------------------------------------------------
# ② 分章检索增强生成
# ----------------------------------------------------------------------------
def matched_summary(match_results):
    lines = []
    for r in match_results:
        if r["status"] == "matched":
            items = r.get("matched_item") or []
            if isinstance(items, dict):
                items = [items]
            for it in items:
                lines.append(f"- {it.get('资质名称')}（编号：{it.get('证书编号')}）")
    return "\n".join(lines) or "（无）"


def build_section_query(section, reqs):
    parts = [section["title"], section.get("query_extra", "")]
    req_types = section.get("req_types", [])
    for r in reqs:
        if r.get("type") in req_types:
            parts.append(r.get("name", ""))
    return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()[:300]


def generate_section(section, reqs, match_results, retriever):
    query = build_section_query(section, reqs)
    hits = retriever.retrieve(query, top_k=5, threshold=0.2) if retriever else []

    evidence_block = "\n".join(
        f"{i}. [{h['document']}] {h['content']}" for i, h in enumerate(hits, 1)) or "（未检索到相关证据）"

    related = "\n".join(
        f"- {r.get('id')} {r.get('name')}" for r in reqs
        if r.get("type") in section.get("req_types", [])) or "（无）"

    prompt = (GEN_PROMPT.format(
        title=section["title"],
        section_requirement=section.get("query_extra", "围绕本项目要求展开"),
        related_reqs=related,
        qual_summary=matched_summary(match_results),
        evidence_block=evidence_block,
    ) if hits else GEN_PROMPT_NO_EVIDENCE.format(
        title=section["title"],
        section_requirement=section.get("query_extra", "围绕本项目要求展开"),
        related_reqs=related,
        qual_summary=matched_summary(match_results),
    ))
    # 单章重试：学习失败在章节级恢复，避免整份标书重来
    last_err = None
    for attempt in range(1, GEN_RETRIES + 2):
        try:
            text = chat(prompt)
            return text, hits
        except Exception as e:
            last_err = e
            if attempt <= GEN_RETRIES:
                wait = min(GEN_RETRY_BACKOFF * (2 ** (attempt - 1)), 30)
                print(f"    [生成] 章节「{section['title']}」第 {attempt} 次失败，"
                      f"{wait:.0f}s 后重试", flush=True)
                time.sleep(wait)
    return f"[生成失败：{last_err}，需人工撰写本章节]", hits


# ----------------------------------------------------------------------------
# ③ 自检（确定性，不调模型）
# ----------------------------------------------------------------------------
# 编号类 token 正则：登记号/专利号/统一社会信用代码/长编号等
NUM_PATTERNS = [
    re.compile(r"\d{4}SR\d{6,}"),            # 软件著作权登记号 2025SR1086839
    re.compile(r"CN\d{6,}[A-Z0-9]*"),        # 专利号 CN221101412U
    re.compile(r"\d{15,}[A-Z0-9]"),          # 统一社会信用代码/长编号
    re.compile(r"[A-Z]{1,4}\d{6,}[A-Z0-9]*"),  # 证书编号等
]


def _norm_doc(name):
    """规范化文档名用于比对：去空白、统一全/半角括号、去扩展名。"""
    s = re.sub(r"\s+", "", name or "")
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\.(md|markdown|docx|doc|pdf|txt)$", "", s, flags=re.I)


def extract_numbers(text):
    nums = set()
    for pat in NUM_PATTERNS:
        nums.update(pat.findall(text))
    # 去掉被其他更长编号包含的子串（如 SR1086839 ⊂ 2025SR1086839）
    keep = set()
    for n in nums:
        if not any(n != o and n in o for o in nums):
            keep.add(n)
    return sorted(keep)


def _all_evidence(section_evidence, match_results):
    """汇总全部检索证据，返回 (文档名集合, 证据原文拼接)。"""
    docs = set()
    texts = []
    for hits in section_evidence.values():
        for h in hits or []:
            docs.add(_norm_doc(h.get("document", "")))
            texts.append(h.get("content") or "")
    for r in match_results:
        if r.get("status") == "matched":
            items = r.get("matched_item") or []
            if isinstance(items, dict):
                items = [items]
            for it in items:
                if it.get("证书编号"):
                    texts.append(str(it["证书编号"]))
    return docs, "\n".join(texts)


def self_check(doc_text, section_evidence, match_results, kb_doc_names=None,
               failed_chapters=None):
    # 引用校验：允许证据文档名 / 全局知识库文档名 / 资质摘要 / 真实编号
    all_docs, evidence_text = _all_evidence(section_evidence, match_results)
    if kb_doc_names:
        all_docs |= {_norm_doc(n) for n in kb_doc_names}
    evidence_norm = re.sub(r"\s+", "", evidence_text)
    def _is_known_doc(name):
        n = _norm_doc(name)
        if not n:
            return False
        for d in all_docs:
            if n == d or n in d or d in n:
                return True
        return False

    citations = re.findall(r"\[证据[:：]([^\]]+)\]", doc_text)
    invalid = []
    valid_citations = []
    for c in citations:
        c_clean = c.strip()
        if not c_clean or c_clean in ("无", "-", "无。"):
            continue  # 空引用，不计入
        if c_clean.startswith("待补充"):
            continue  # [证据:待补充：xxx] 混用，归入待补充统计
        if _is_known_doc(c_clean) or c_clean in ("企业资质摘要", "资质清单"):
            valid_citations.append(c_clean)
        elif _norm_doc(c_clean) in evidence_norm:
            valid_citations.append(c_clean)  # 证据中真实出现的编号/产品码
        else:
            invalid.append(c_clean)

    # 编号一致性校验：生成稿中的编号必须能在证据原文/资质清单中找到
    doc_nums = extract_numbers(doc_text)
    suspicious_nums = [n for n in doc_nums if n not in evidence_norm]

    # 待补充标记（含 [证据:待补充：...] 混用形态）
    todo = re.findall(r"\[(?:证据[:：])?待补充[:：]?[^\]]*\]", doc_text)

    # 缺失资质提醒
    missing = [r for r in match_results if r["status"] == "missing"]
    review = [r for r in match_results if r["status"] == "review"]

    lines = ["# 标书自检报告\n",
             f"- 引用标注总数：**{len(valid_citations)}**（有效）",
             f"- 不可溯源引用（疑似虚构来源）：**{len(invalid)}**",
             f"- 正文编号数：**{len(doc_nums)}**",
             f"- 编号存疑（证据中未出现，疑似编造）：**{len(suspicious_nums)}**",
             f"- [待补充] 标记：**{len(todo)}**",
             f"- 缺失资质：**{len(missing)}** 项 | 待复核资质：**{len(review)}** 项\n"]
    if invalid:
        lines += ["## ❌ 不可溯源引用（须修正）\n", "| 引用 |", "|---|"]
        lines += [f"| {c} |" for c in invalid]
    if suspicious_nums:
        lines += ["\n## ❌ 编号存疑（证据中查无此编号，须核对）\n", "| 编号 |", "|---|"]
        lines += [f"| {n} |" for n in suspicious_nums]
    if todo:
        lines += ["\n## ⚠️ [待补充] 清单（须补齐材料）\n", "| 标记 |", "|---|"]
        lines += [f"| {t} |" for t in todo]
    if missing:
        lines += ["\n## ❌ 缺失资质提醒（投标前须补正）\n",
                  "| 编号 | 要求 | 原因 |", "|---|---|---|"]
        lines += [f"| {r['requirement_id']} | {r['name']} | {r['reason']} |" for r in missing]
    if review:
        lines += ["\n## 🟡 待复核资质（须人工确认）\n",
                  "| 编号 | 要求 |", "|---|---|"]
        lines += [f"| {r['requirement_id']} | {r['name']} |" for r in review]
    if failed_chapters:
        lines += ["\n## ❌ 未生成章节（需人工补写）\n", "| 章节 | 原因 |", "|---|---|"]
        lines += [f"| {c.get('标题')} | {str(c.get('原因','')).replace('|','\\|')} |"
                  for c in failed_chapters]
    lines.append("\n> 说明：引用校验与编号一致性均为确定性规则检查，确保标书引用可溯源、编号未被改写。")
    return "\n".join(lines), {"citations": citations, "valid_citations": valid_citations,
                              "invalid": invalid, "numbers": doc_nums,
                              "suspicious_numbers": suspicious_nums, "todo": todo}


# ----------------------------------------------------------------------------
# ④ 组装与导出
# ----------------------------------------------------------------------------
def _normalize_section(title, text):
    """规整章节：去除模型重复输出的章节标题行，并统一为一级标题。"""
    lines = text.split("\n")
    cleaned = []
    for ln in lines:
        s = ln.strip()
        # 丢弃与本章节标题重复的模型标题行（# 开头）
        if s.startswith("#") and title.replace("、", " ") in s.replace("、", " "):
            continue
        if s == title or s.rstrip("# ").strip() == title:
            continue
        cleaned.append(ln)
    return f"# {title}\n" + "\n".join(cleaned).strip()


def build_qualification_appendix(match_results):
    lines = ["## 附：企业资质证明文件清单\n",
             "以下资质已在企业知识库中核验通过，投标时按清单附对应证书复印件。\n",
             "| 资质名称 | 证书编号 | 来源分类 |", "|---|---|---|"]
    for r in match_results:
        if r["status"] == "matched":
            items = r.get("matched_item") or []
            if isinstance(items, dict):
                items = [items]
            for it in items:
                lines.append(f"| {it.get('资质名称')} | {it.get('证书编号') or '-'} | "
                             f"{it.get('资质分类') or '-'} |")
    return "\n".join(lines)


def md_to_docx(md_text, docx_path):
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    table_rows = []
    for raw in md_text.split("\n"):
        line = raw.rstrip()
        if line.startswith("|") and line.endswith("|"):
            table_rows.append([c.strip() for c in line.strip("|").split("|")])
            continue
        if table_rows:
            _add_table(doc, table_rows)
            table_rows = []
        if not line.strip():
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            level = len(m.group(1))
            doc.add_heading(m.group(2).strip(), level=min(level, 4))
            continue
        if re.match(r"^[-*]\s+", line):
            doc.add_paragraph(re.sub(r"^[-*]\s+", "", line).strip(), style="List Bullet")
            continue
        p = doc.add_paragraph(line.strip())
        for run in p.runs:
            run.font.size = Pt(11)
    if table_rows:
        _add_table(doc, table_rows)
    doc.save(docx_path)


def _add_table(doc, rows):
    if not rows:
        return
    header = rows[0]
    body = [r for r in rows[1:] if not set("".join(r)) <= set("-: ") and r]
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Light Grid Accent 1"
    for i, h in enumerate(header):
        t.rows[0].cells[i].text = h
    for r in body:
        cells = t.add_row().cells
        for i in range(len(header)):
            cells[i].text = r[i] if i < len(r) else ""


def run_generate(req_path, match_path, out_dir, force, use_retrieval, only=None):
    os.makedirs(out_dir, exist_ok=True)
    with open(req_path, "r", encoding="utf-8") as f:
        reqs = json.load(f)
    with open(match_path, "r", encoding="utf-8") as f:
        match_results = json.load(f)
    stem = os.path.splitext(os.path.basename(req_path))[0].replace(".requirements", "")

    print("[1/4] 资格通过性检查")
    ok, hard_missing = eligibility(match_results, force)
    if not ok:
        print("  ⚠️ 存在必备资质缺失，默认拦截生成：")
        for r in hard_missing:
            print(f"    - {r['requirement_id']} {r['name']}：{r['reason']}")
        print("  如需强制生成，请加 --force")
        return None
    print(f"  通过（缺失 {len(hard_missing)} 项，{'已 --force 跳过拦截' if force else '无缺失'}）")

    retriever = None
    if use_retrieval:
        key = RAGFLOW_API_KEY
        if key:
            retriever = RAGFlowRetriever(base_url=RAGFLOW_URL, api_key=key)
            print(f"[2/4] 检索增强：已启用 RAGFlow 召回层 {retriever.base_url}")
        else:
            print("[2/4] 未提供 RAGFLOW_API_KEY，仅基于规则匹配结果生成（无检索证据）")

    plan = [s for s in CHAPTER_PLAN if not only or s["title"].startswith(only)]
    print(f"[3/4] 分章生成：{len(plan)} 章（本地模型 {LLM_MODEL}）")

    sections = []
    section_evidence = {}
    failed_chapters = []
    for sec in plan:
        print(f"   - 生成「{sec['title']}」…")
        text, hits = generate_section(sec, reqs, match_results, retriever)
        if text.startswith("[生成失败"):
            failed_chapters.append({"标题": sec["title"], "原因": text})
        sections.append((sec["title"], _normalize_section(sec["title"], text)))
        section_evidence[sec["title"]] = hits
    if failed_chapters:
        print(f"  ⚠️ {len(failed_chapters)} 个章节生成失败，已用占位文本替代，请人工补写：")
        for c in failed_chapters:
            print(f"    - {c['标题']}")

    # 组装文档
    doc_lines = [f"# {stem} 投标文件（AI 辅助生成稿）\n",
                "> 本文件由投标助手基于企业知识库本地生成，引用均已标注来源，投标前请人工复核。\n"]
    for title, text in sections:
        doc_lines.append(f"\n{text}\n")
    doc_lines.append("\n" + build_qualification_appendix(match_results) + "\n")
    doc_text = "\n".join(doc_lines)

    print("[4/4] 自检与导出")
    kb_names = retriever.list_document_names() if retriever else None
    report, check = self_check(doc_text, section_evidence, match_results, kb_names,
                               failed_chapters)
    base = os.path.join(out_dir, f"{stem}.标书")
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(doc_text)
    with open(base + ".自检报告.md", "w", encoding="utf-8") as f:
        f.write(report)
    with open(base + ".生成明细.json", "w", encoding="utf-8") as f:
        json.dump({"章节": [{"标题": t,
                             "证据文档": [h.get("document") for h in d],
                             "证据内容": [h.get("content") for h in d]}
                            for t, d in section_evidence.items()],
                   "失败章节": failed_chapters,
                   "自检": check}, f, ensure_ascii=False, indent=2)
    md_to_docx(doc_text, base + ".docx")

    print(f"\n========== 生成完成 ==========")
    print(f"标书稿:   {base}.md")
    print(f"Word版:   {base}.docx")
    print(f"自检报告: {base}.自检报告.md")
    print(f"引用 {len(check['citations'])} 处，不可溯源 {len(check['invalid'])} 处，"
          f"编号存疑 {len(check['suspicious_numbers'])} 处，"
          f"[待补充] {len(check['todo'])} 处")
    if failed_chapters:
        print(f"未生成章节：{len(failed_chapters)}（详见 .生成明细.json）")
    return base


def selfcheck_only(req_path, match_path, out_dir, stem="tender_sample"):
    """读取已生成的标书与生成明细，仅重跑自检并覆盖报告。"""
    base = os.path.join(out_dir, f"{stem}.标书")
    md_path = base + ".md"
    detail_path = base + ".生成明细.json"
    with open(md_path, "r", encoding="utf-8") as f:
        doc_text = f.read()
    with open(detail_path, "r", encoding="utf-8") as f:
        detail = json.load(f)
    section_evidence = {}
    for sec in detail.get("章节", []):
        section_evidence[sec["标题"]] = [
            {"document": d, "content": c}
            for d, c in zip(sec.get("证据文档", []), sec.get("证据内容", []))
        ]
    with open(match_path, "r", encoding="utf-8") as f:
        match_results = json.load(f)
    retriever = None
    if RAGFLOW_API_KEY:
        retriever = RAGFlowRetriever(base_url=RAGFLOW_URL, api_key=RAGFLOW_API_KEY)
    kb_names = retriever.list_document_names() if retriever else None
    failed_chapters = detail.get("失败章节", [])
    report, check = self_check(doc_text, section_evidence, match_results, kb_names,
                               failed_chapters)
    with open(base + ".自检报告.md", "w", encoding="utf-8") as f:
        f.write(report)
    with open(base + ".生成明细.json", "w", encoding="utf-8") as f:
        json.dump({"章节": detail.get("章节", []),
                   "失败章节": failed_chapters,
                   "自检": check}, f, ensure_ascii=False, indent=2)
    print("========== 仅自检完成 ==========")
    print(f"引用 {len(check['valid_citations'])} 处，不可溯源 {len(check['invalid'])} 处，"
          f"编号存疑 {len(check['suspicious_numbers'])} 处，"
          f"[待补充] {len(check['todo'])} 处")
    return base


def main():
    ap = argparse.ArgumentParser(description="标书分章生成（本地模型 + 检索增强）")
    sub = ap.add_subparsers(dest="command")
    g = sub.add_parser("generate", help="生成标书")
    g.add_argument("--req", required=True, help="上一步 requirements.json 路径")
    g.add_argument("--match", required=True, help="上一步 match.json 路径")
    g.add_argument("--out", default=DEFAULT_OUT, help="输出目录")
    g.add_argument("--force", action="store_true", help="必备资质缺失时仍强制生成")
    g.add_argument("--no-retrieval", action="store_true", help="不启用 RAGFlow 检索增强")
    g.add_argument("--only", default=None, help="只生成指定章节（标题前缀）")
    g.add_argument("--selfcheck-only", action="store_true",
                   help="不重新生成，仅对已有标书重跑自检")
    args = ap.parse_args()
    if args.command != "generate":
        ap.print_help()
        return 1
    if args.selfcheck_only:
        stem = os.path.splitext(os.path.basename(args.req))[0].replace(".requirements", "")
        selfcheck_only(args.req, args.match, args.out, stem)
        return 0
    run_generate(args.req, args.match, args.out, args.force,
                 not args.no_retrieval, args.only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
