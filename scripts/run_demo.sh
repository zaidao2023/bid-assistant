#!/usr/bin/env bash
# 一键跑通开源示例（合成虚构数据）
#
# 用法：
#   PYTHON=python3 ./scripts/run_demo.sh                 # 完整流程
#   EXTRA_ARGS="--no-llm" ./scripts/run_demo.sh          # 传给 bid_assistant 的额外参数
#
# 前置：已按 config.example.env 配好本地模型与 RAGFlow（可选）。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-python3}"
OUT="${OUT_DIR:-examples/output}"
EXTRA="${EXTRA_ARGS:-}"

mkdir -p "$OUT"

echo "== 1/3 标准化企业资质台账 =="
"$PY" build_ledger.py \
    --input examples/台账示例.xlsx \
    --sheet-map examples/config.example.json \
    --evidence-dir examples/knowledge_base \
    --out-prefix "$OUT/资质台账"

echo
echo "== 2/3 解析招标文件并核查资质 =="
# shellcheck disable=SC2086
"$PY" bid_assistant.py run examples/tender_sample.md \
    --ledger "$OUT/资质台账.unified.json" \
    --out "$OUT" $EXTRA

echo
echo "== 3/3 生成标书（若存在必备缺失会被拦截，可加 --force）=="
if "$PY" bid_generator.py generate \
      --req "$OUT/tender_sample.requirements.json" \
      --match "$OUT/tender_sample.match.json" \
      --out "$OUT" --force; then
    echo "已生成：$OUT/tender_sample.标书.docx"
else
    echo "提示：资质核查未通过，未生成标书。请先处理缺失项，或使用 --force。"
fi

echo
echo "完成，输出目录：$OUT"
