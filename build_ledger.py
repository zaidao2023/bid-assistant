#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_ledger.py —— 企业资质台账标准化工具（开源版）

把企业《资质台账》Excel（多工作表）统一解析为标准结构化台账，供投标助手做
"招标要求 ↔ 企业资质" 的确定性匹配。纯本地脚本：不调用任何大模型。

输入要求：
  - .xlsx 文件，可含多个工作表（如 企业资质 / 软著 / 专利 / 检测报告 / 商标 …）
  - 每个工作表需有一行表头，且包含「序号」列；常见列名会被自动识别：
    资质名称/软著名称/专利名称、证书编号/登记号/专利号、认证时间、有效期截止时间、
    状态、备注、对业务的支持作用、获取或维持条件

输出：
  <output>.unified.json   统一结构化台账（程序读取）
  <output>.unified.csv    统一表格（人工查看 / Excel 打开）
  <output>.解析报告.md     统计与数据质量提示

用法：
  pip install openpyxl
  python build_ledger.py --input 我的资质台账.xlsx --out-prefix 资质台账
  # 自定义「工作表 -> 分类」映射（覆盖自动推断）
  python build_ledger.py --input 台账.xlsx --sheet-map config.example.json
  # 关联知识库证据文件候选
  python build_ledger.py --input 台账.xlsx --evidence-dir ./knowledge_base
"""
import argparse
import csv
import json
import os
import re

import openpyxl

BASE = os.path.dirname(os.path.abspath(__file__))

# 工作表名 -> 资质分类 的关键词推断（sheet-map 未显式给出时使用）
SHEET_CATEGORY_KEYWORDS = [
    (("软著", "著作权"), "软件著作权"),
    (("专利",), "专利"),
    (("检测", "检验", "认证", "测试"), "产品检测认证"),
    (("互信", "兼容", "信创", "适配"), "信创产品互认"),
    (("商标",), "商标"),
    (("标准",), "标准"),
    (("人员", "职称", "员工"), "人员职称"),
    (("财务", "审计"), "财务"),
    (("资质", "证书", "荣誉"), "企业资质"),
]


def infer_category(sheet_name):
    for keys, cat in SHEET_CATEGORY_KEYWORDS:
        if any(k in sheet_name for k in keys):
            return cat
    return "其他"


def load_sheet_map(path):
    """加载 {工作表名: 分类} 映射。"""
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    sheets = data.get("sheets", data)
    return {str(k): str(v) for k, v in sheets.items() if isinstance(v, str)}


# ------------------------------------------------------------------ 通用清洗
def norm(v):
    if v is None:
        return None
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    s = str(v).replace("\xa0", " ").strip()
    s = re.sub(r"\s+", " ", s)
    return s or None


def find_header(ws, max_scan=10):
    """定位表头行，返回 (行号, {列名: 列号})；找不到返回 (None, {})。"""
    for r in range(1, min(ws.max_row, max_scan) + 1):
        vals = [norm(c.value) for c in ws[r]]
        named = {v: i + 1 for i, v in enumerate(vals) if v}
        if "序号" in named:
            return r, named
    return None, {}


def cell(ws, row, col):
    if row is None or col is None:
        return None
    try:
        return ws.cell(row=row, column=col).value
    except Exception:
        return None


def pick(cols, *names):
    for n in names:
        if n in cols:
            return cols[n]
    return None


def collect_evidence_files(root):
    """扫描证据目录下的文档，作为「证据文件候选」（仅文件名关键词匹配）。"""
    files = []
    if not root or not os.path.isdir(root):
        return files
    exts = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".docx", ".md", ".html")
    for dirpath, _, filenames in os.walk(root):
        for fn in sorted(filenames):
            if fn.lower().endswith(exts):
                files.append(os.path.join(dirpath, fn))
    return files


# 证据文件名关键词（与分类无关的通用词 + 产品型号）
EVIDENCE_TOKENS = ["ISO", "高新", "软著", "专利", "商标", "CCC", "CE", "FCC",
                   "检测", "麒麟", "统信", "超云", "信用", "专精特", "标准",
                   "EyeSafe", "Rohs"]
MODEL_TOKENS = ["GX20", "GX30", "GX300", "H4", "D26", "D27", "G9000", "M02P",
                "M06", "M06S", "M06X", "M16", "P40", "DM1530", "G3000", "G630"]


def evidence_for(name, files):
    """基于名称关键词匹配候选证据文件（候选，需人工确认）。型号 token 权重更高。"""
    name_l = (name or "").lower()
    models = [t for t in MODEL_TOKENS if t.lower() in name_l]
    generic = [t for t in EVIDENCE_TOKENS if t.lower() in name_l]
    scored = []
    for f in files:
        base = os.path.basename(f).lower()
        score = 2 * sum(1 for m in models if m.lower() in base)
        score += 1 * sum(1 for t in generic if t.lower() in base)
        if score > 0:
            scored.append((score, f))
    scored.sort(key=lambda x: -x[0])
    return [f for _, f in scored[:3]]


# ------------------------------------------------------------------ 主解析
def parse_workbook(xlsx_path, sheet_map, evidence_files):
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    items, warnings = [], []

    for ws in wb.worksheets:
        sheet = ws.title
        category = sheet_map.get(sheet) or infer_category(sheet)

        hrow, cols = find_header(ws)
        if hrow is None:
            warnings.append(f"[{sheet}] 未找到含「序号」的表头行，已跳过")
            continue

        name_col = pick(cols, "资质名称", "软著名称", "专利名称", "标准名称", "证书名称")
        cert_col = pick(cols, "证书编号", "登记号", "专利号", "申请/注册号", "申请号", "编号")
        start_col = pick(cols, "认证时间", "申请日期", "申请时间", "发布时间")
        expire_col = pick(cols, "有效期截止时间", "有效期", "实施时间")
        status_col = pick(cols, "状态", "软著状态", "案件状态", "专利状态")
        remark_col = pick(cols, "备注")
        benefit_col = pick(cols, "对业务的支持作用和竞争优势", "业务支持作用", "竞争优势")
        maintain_col = pick(cols, "获取或维持该资质的条件", "维持条件")

        for r in range(hrow + 1, ws.max_row + 1):
            seq = norm(cell(ws, r, cols.get("序号")))
            name = norm(cell(ws, r, name_col))
            if name is None and seq is None:
                continue

            cert = norm(cell(ws, r, cert_col))
            status = norm(cell(ws, r, status_col))
            remark = norm(cell(ws, r, remark_col))

            # 台账中常见「申请中/实质审查」等未生效状态，标注可用性
            st = status or ""
            if "申请" in st or "审查" in st or "未下证" in st:
                availability = "申请中/未下证"
            elif any(k in st for k in ("生效", "已下证", "已发布", "已取得登记证书")):
                availability = "有效"
            else:
                availability = "待确认"

            item = {
                "资质分类": category,
                "资质名称": name,
                "证书编号": cert,
                "认证时间": norm(cell(ws, r, start_col)),
                "有效期截止时间": norm(cell(ws, r, expire_col)),
                "状态": status,
                "可用性": availability,
                "备注": remark,
                "业务支持作用": norm(cell(ws, r, benefit_col)),
                "获取维持条件": norm(cell(ws, r, maintain_col)),
                "来源表": sheet,
                "原始序号": seq,
                "证据文件候选": evidence_for(name, evidence_files),
            }
            if not cert:
                warnings.append(f"[{sheet}] 序号{seq}「{name}」缺少证书编号")
            items.append(item)

    items.sort(key=lambda x: (x["资质分类"], str(x["原始序号"] or ""), x["资质名称"] or ""))
    return items, warnings


FIELDS = ["资质分类", "资质名称", "证书编号", "认证时间", "有效期截止时间", "状态",
          "可用性", "备注", "业务支持作用", "获取维持条件", "来源表", "原始序号",
          "证据文件候选"]


def write_outputs(items, files, warnings, prefix):
    os.makedirs(os.path.dirname(os.path.abspath(prefix)) or ".", exist_ok=True)
    jpath = prefix + ".unified.json"
    cpath = prefix + ".unified.csv"
    rpath = prefix + ".解析报告.md"
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump({"台账总数": len(items), "证据文件数": len(files),
                   "台账": items, "警告": warnings}, f, ensure_ascii=False, indent=2)
    with open(cpath, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for it in items:
            w.writerow({k: ("; ".join(it[k]) if isinstance(it.get(k), list) else it.get(k))
                        for k in FIELDS})

    by_cat, invalid = {}, [i for i in items if i["可用性"] != "有效"]
    for it in items:
        by_cat[it["资质分类"]] = by_cat.get(it["资质分类"], 0) + 1
    md = ["# 企业资质台账解析报告\n",
          f"- 台账条目总数：**{len(items)}**",
          f"- 证据文件数：**{len(files)}**",
          f"- 已匹配到候选证据的条目：**{sum(1 for i in items if i['证据文件候选'])}**",
          f"- 状态非「有效」条目：**{len(invalid)}**\n",
          "## 分类统计\n", "| 资质分类 | 条目数 |", "|---|---|"]
    for k, v in sorted(by_cat.items(), key=lambda x: -x[1]):
        md.append(f"| {k} | {v} |")
    md += ["\n## 状态非有效条目（投标时需注意）\n",
           "| 资质名称 | 状态 | 来源表 |", "|---|---|---|"]
    for it in invalid:
        md.append(f"| {it['资质名称']} | {it['状态']} | {it['来源表']} |")
    md += ["\n## 数据质量提示\n"]
    md += [f"- {w}" for w in warnings] or ["- 无"]
    md.append("\n> 说明：证据文件为关键词匹配的**候选**，正式投标前需人工确认证据文件与台账条目一一对应。\n")
    with open(rpath, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    return jpath, cpath, rpath


def main():
    ap = argparse.ArgumentParser(description="企业资质台账标准化工具")
    ap.add_argument("--input", required=True, help=".xlsx 台账路径")
    ap.add_argument("--out-prefix", default="资质台账", help="输出前缀，默认 资质台账")
    ap.add_argument("--sheet-map", default=None, help='工作表映射 JSON：{"sheets":{"表名":"分类"}}')
    ap.add_argument("--evidence-dir", default=None, help="知识库/证据目录（用于关联候选证据）")
    args = ap.parse_args()

    if not os.path.isfile(args.input):
        raise SystemExit(f"输入文件不存在：{args.input}")
    sheet_map = load_sheet_map(args.sheet_map)
    evidence_files = collect_evidence_files(args.evidence_dir)
    items, warnings = parse_workbook(args.input, sheet_map, evidence_files)
    jp, cp, rp = write_outputs(items, evidence_files, warnings, args.out_prefix)

    print(f"台账条目: {len(items)}  证据文件: {len(evidence_files)}  非有效: "
          f"{sum(1 for i in items if i['可用性'] != '有效')}")
    print(f"JSON : {jp}\nCSV  : {cp}\n报告 : {rp}")
    for w in warnings:
        print("  提示:", w)


if __name__ == "__main__":
    main()
