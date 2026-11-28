#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地模型服务自检：确认 LLM / OCR / Embedding / Rerank / 知识库是否可达。

用法： python scripts/check_services.py
说明：全部为只读探测，不修改任何状态。
"""
import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT = 8


def probe(name, url, path="/models"):
    try:
        req = urllib.request.Request(url.rstrip("/") + path)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read(400).decode("utf-8", "ignore")
        return True, f"OK  {body[:120]}"
    except urllib.error.HTTPError as e:
        # 有响应即视为服务存在（部分实现该路径返回 404/405）
        return True, f"HTTP {e.code}（服务有响应）"
    except Exception as e:
        return False, f"不可达: {type(e).__name__}: {e}"


def main():
    router = os.environ.get("ROUTER_URL", "http://127.0.0.1:8010/v1")
    ocr = os.environ.get("OCR_API_BASE", "http://127.0.0.1:8001/v1")
    rag = os.environ.get("RAGFLOW_URL", "http://127.0.0.1:9380")

    checks = [("LLM/Router", router)]
    if os.environ.get("OCR_MODEL") or True:
        checks.append(("OCR", ocr))
    if os.environ.get("RAGFLOW_API_KEY"):
        checks.append(("RAGFlow", rag))

    ok_all = True
    for name, url in checks:
        ok, msg = probe(name, url)
        ok_all &= ok
        print(f"{'✔' if ok else '✗'} {name:<10} {url:<38} {msg}")

    print()
    if not os.environ.get("RAGFLOW_API_KEY"):
        print("提示：未设置 RAGFLOW_API_KEY，检索类步骤将不可用（仍可跑台账匹配）。")
    if not ok_all:
        print("存在不可达服务，请参考 docs/DEPLOYMENT.md 检查部署。")
        return 1
    print("全部服务可达。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
