#!/usr/bin/env bash
# start-vllm.sh —— vLLM / vLLM-Ascend 本地模型启动模板（脱敏通用版）
#
# 用途：在 vLLM（或 vLLM-Ascend）容器内启动四类角色中的任意一种：
#   llm    对话大模型（抽取 / 生成）
#   ocr    文档多模态解析
#   embed  文本嵌入
#   rerank 重排序
#
# 用法（容器内）：
#   KIND=llm     MODEL_DIR=/opt/models/<模型> MODEL_ID=<模型ID> PORT=8000 \
#     bash start-vllm.sh
#   KIND=embed   MODEL_DIR=/opt/models/<模型> MODEL_ID=<模型ID> PORT=8002 \
#     bash start-vllm.sh
#
# 昇腾环境请额外设置：export VLLM_PLUGINS=ascend 与 ASCEND_RT_VISIBLE_DEVICES=<卡号>
#
# 说明：本脚本仅示例通用参数，具体模型可能需要额外开关（如混合架构、多模态限制），
#       请结合所用模型官方部署说明调整。

set -euo pipefail

: "${KIND:=llm}"
: "${MODEL_DIR:?请设置 MODEL_DIR（容器内模型目录）}"
: "${MODEL_ID:?请设置 MODEL_ID（对外暴露的模型名）}"
: "${PORT:?请设置 PORT}"
: "${TP:=1}"
: "${MAX_NUM_SEQS:=32}"
: "${GPU_MEM_UTIL:=0.90}"

# 昇腾：仅当调用方声明时才设置插件
if [[ "${BACKEND:-}" == "ascend" ]]; then
    export VLLM_PLUGINS=ascend
    : "${ASCEND_RT_VISIBLE_DEVICES:=0}"
fi

COMMON_ARGS=(
    "$MODEL_DIR"
    --host 0.0.0.0
    --port "$PORT"
    --served-model-name "$MODEL_ID"
    --tensor-parallel-size "$TP"
    --trust-remote-code
    --max-num-seqs "$MAX_NUM_SEQS"
    --gpu-memory-utilization "$GPU_MEM_UTIL"
    --dtype float16
)

case "$KIND" in
  llm)
    # 对话大模型：如需工具调用，追加 --enable-auto-tool-choice --tool-call-parser <name>
    exec vllm serve "${COMMON_ARGS[@]}" \
        --max-model-len "${MAX_MODEL_LEN:-32768}"
    ;;

  ocr)
    # 文档多模态：--limit-mm-per-prompt 控制单请求图片数
    exec vllm serve "${COMMON_ARGS[@]}" \
        --max-model-len "${MAX_MODEL_LEN:-32768}" \
        --limit-mm-per-prompt "${LIMIT_MM:-{\"image\":4\}}"
    ;;

  embed)
    # 嵌入模型必须使用 pooling；只提供 /v1/embeddings
    exec vllm serve "${COMMON_ARGS[@]}" \
        --runner pooling \
        --max-model-len "${MAX_MODEL_LEN:-32768}"
    ;;

  rerank)
    # cross-encoder 重排：需指定分类架构；max-model-len 需覆盖 query+最长切片
    : "${RERANK_ARCH:=Qwen3ForSequenceClassification}"
    exec vllm serve "${COMMON_ARGS[@]}" \
        --runner pooling \
        --hf_overrides "{\"architectures\":[\"${RERANK_ARCH}\"],\"classifier_from_token\":[\"no\",\"yes\"]}" \
        --max-model-len "${MAX_MODEL_LEN:-4096}"
    ;;

  *)
    echo "未知 KIND=$KIND（可选：llm / ocr / embed / rerank）" >&2
    exit 2
    ;;
esac
