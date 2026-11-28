#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipeline.py —— 投标助手全流程编排（学习项目 · 持续优化中）

把「模型服务自检 → 资质台账标准化 → （可选）知识库检查 → 招标文件解析与资质核查
→ 标书生成 → 汇总报告」串成一条可复跑、可断点续跑的流程。

特性：
  - 阶段化（stage），每阶段独立执行、记录状态与耗时
  - 断点续跑：已成功的阶段默认跳过（--rerun 强制重跑）
  - 统一日志：每个阶段的输出写入 <workdir>/logs/
  - 汇总报告：<PIPELINE_REPORT.md>

用法：
  # 首次运行
  python pipeline.py run --config pipeline.example.json

  # 只跑指定阶段
  python pipeline.py run --config pipeline.example.json --stages analyze generate

  # 查看状态
  python pipeline.py status --config pipeline.example.json

配置示例见 pipeline.example.json；模型/知识库部署见 docs/DEPLOYMENT.md。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable or "python3"

STAGES = ["preflight", "ledger", "kb_check", "analyze", "generate", "report"]

# ------------------------------------------------------------------ 重试策略
# 三层重试：服务探测（preflight）→ 阶段整体（pipeline）→ 步骤内部（OCR页/LLM请求/标书章）
# 一律有限重试 + 退避 + 时间预算，禁止无限重试与静默重试。
RETRY_DEFAULTS = {
    "retries": 2,              # 阶段子进程失败后的额外尝试次数
    "stage_retries": 1,        # 阶段整体失败后的重跑次数
    "preflight_retries": 3,    # 服务探测重试次数（适配模型冷启动/唤醒）
    "retry_backoff": 2.0,      # 退避基数（秒），指数增长
    "retry_max_wait": 60.0,    # 单次退避上限（秒）
    "stage_time_budget": 900.0,  # 单阶段总时间预算（秒），超限停止重试
}


def opts(cfg):
    o = dict(RETRY_DEFAULTS)
    o.update(cfg.get("options", {}) or {})
    return o


def backoff_seconds(attempt, base, cap):
    """第 attempt 次失败后等待的时长（秒），指数退避并封顶。"""
    return min(float(base) * (2 ** max(int(attempt) - 1, 0)), float(cap))


def attempts_for(cfg, key="retries"):
    """把「额外重试次数」换算成总尝试次数（至少 1 次）。"""
    if cfg.get("_no_retry"):
        return 1
    return max(1, int(opts(cfg).get(key, 2)) + 1)


def retry_params(cfg):
    o = opts(cfg)
    return (float(o.get("retry_backoff", 2.0)), float(o.get("retry_max_wait", 60.0)))


def child_env(cfg):
    """为子步骤注入重试参数（可被外部环境变量覆盖）。"""
    env = os.environ.copy()
    n = 0 if cfg.get("_no_retry") else int(opts(cfg).get("retries", 2))
    env.setdefault("LLM_RETRIES", str(n))
    env.setdefault("RETRIEVAL_RETRIES", str(n))
    env.setdefault("GEN_RETRIES", str(n))
    return env


def log(msg):
    print(f"[pipeline] {msg}", flush=True)


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("workdir", "tender_file"):
        if key not in cfg:
            raise SystemExit(f"配置缺少必填项：{key}")
    cfg.setdefault("project_name", "未命名项目")
    cfg.setdefault("ledger_xlsx", None)
    cfg.setdefault("sheet_map", None)
    cfg.setdefault("evidence_dir", None)
    cfg.setdefault("dataset_ids", [])
    cfg.setdefault("stages", STAGES)
    cfg.setdefault("options", {})
    # CLI 重试覆盖（由 main 写入）
    cfg["_retries_override"] = None
    cfg["_no_retry"] = False
    return cfg



def state_path(cfg):
    return os.path.join(cfg["workdir"], "pipeline_state.json")


def load_state(cfg):
    p = state_path(cfg)
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"project": cfg.get("project_name"), "stages": {}}


def save_state(cfg, state):
    os.makedirs(cfg["workdir"], exist_ok=True)
    p = state_path(cfg)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def run_cmd(cmd, logfile, env=None, attempts=1, backoff=2.0, cap=60.0):
    """执行子命令，输出同时打印并写入日志文件。

    失败时按 attempts 重试（指数退避）。返回最后一次的 returncode。
    """
    attempts = max(1, int(attempts))
    os.makedirs(os.path.dirname(logfile), exist_ok=True)
    rc = 1
    for i in range(1, attempts + 1):
        if i > 1:
            wait = backoff_seconds(i - 1, backoff, cap)
            log(f"  第 {i}/{attempts} 次尝试，等待 {wait:.1f}s")
            time.sleep(wait)
        tag = f"{i}/{attempts}" if attempts > 1 else "1"
        log(f"$ [{tag}] " + " ".join(cmd))
        with open(logfile, "a", encoding="utf-8") as lf:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} (attempt {i}/{attempts}) =====\n")
            lf.write(" ".join(cmd) + "\n\n")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, env=env)
            out = proc.stdout or ""
            lf.write(out)
            # 仅回显关键行，避免刷屏
            for line in out.splitlines():
                if any(k in line for k in ("[", "==", "结果", "完成", "失败", "Error", "错误",
                                           "Traceback", "缺失清单", "标书稿", "引用")):
                    print("   " + line)
            rc = proc.returncode
        if rc == 0:
            break
    return rc


# ------------------------------------------------------------------ 各阶段
def _probe_once(url, timeout=8):
    """探测服务。返回 (ok, message, retryable)。"""
    import urllib.error
    import urllib.request

    probe = url.rstrip("/")
    if not probe.endswith("/v1"):
        probe += "/v1"
    try:
        with urllib.request.urlopen(probe + "/models", timeout=timeout) as r:
            return True, f"OK ({probe})", False
    except urllib.error.HTTPError as e:
        # 有响应说明服务在，多为鉴权/路径问题：不重试
        if e.code in (401, 403):
            return False, f"HTTP {e.code}（鉴权失败，请检查 API Key）", False
        return True, f"HTTP {e.code}（服务有响应）", False
    except Exception as e:  # 连接超时/拒绝/冷启动中：可重试
        return False, f"{type(e).__name__}: {e}", True


def stage_preflight(cfg, state, env):
    """检查本地服务与输入文件是否就绪（服务探测支持有限重试）。"""
    o = opts(cfg)
    attempts = 1 if cfg.get("_no_retry") else int(o.get("preflight_retries", 3))
    backoff = float(o.get("retry_backoff", 2.0))
    cap = float(o.get("retry_max_wait", 60.0))

    problems = []
    for name, url in (("LLM/Router", os.environ.get("ROUTER_URL", "http://127.0.0.1:8010/v1")),
                      ("OCR", os.environ.get("OCR_API_BASE", "http://127.0.0.1:8001/v1")),
                      ("RAGFlow", os.environ.get("RAGFLOW_URL", "http://127.0.0.1:9380"))):
        if name == "RAGFlow" and not os.environ.get("RAGFLOW_API_KEY"):
            log(f"  {name}: 未提供 API Key，将跳过检索相关步骤")
            continue
        ok, msg, retryable = False, "", True
        for i in range(1, attempts + 1):
            ok, msg, retryable = _probe_once(url)
            if ok or not retryable:
                break
            if i < attempts:
                wait = backoff_seconds(i, backoff, cap)
                log(f"  {name}: {msg}；{wait:.1f}s 后重试 ({i}/{attempts})")
                time.sleep(wait)
        if ok:
            log(f"  {name}: {msg}")
        else:
            problems.append(f"{name} 不可达：{msg}")

    for label, path in (("招标文件", cfg["tender_file"]),
                        ("台账 Excel", cfg.get("ledger_xlsx"))):
        if path and not os.path.isfile(path):
            problems.append(f"{label}不存在：{path}")
    if cfg.get("evidence_dir") and not os.path.isdir(cfg["evidence_dir"]):
        log(f"  提示：证据目录不存在，将忽略：{cfg['evidence_dir']}")

    if problems:
        for p in problems:
            log("  ✗ " + p)
        state.setdefault("diagnostics", {})["preflight"] = problems
        return False
    log("  自检通过")
    return True


def stage_ledger(cfg, state, env):
    if not cfg.get("ledger_xlsx"):
        log("  未配置 ledger_xlsx，跳过台账阶段（后续将使用已有台账或缺失判定受限）")
        return True
    prefix = os.path.join(cfg["workdir"], "资质台账")
    cmd = [PY, os.path.join(HERE, "build_ledger.py"),
           "--input", cfg["ledger_xlsx"], "--out-prefix", prefix]
    if cfg.get("sheet_map"):
        cmd += ["--sheet-map", cfg["sheet_map"]]
    if cfg.get("evidence_dir"):
        cmd += ["--evidence-dir", cfg["evidence_dir"]]
    b, cap = retry_params(cfg)
    rc = run_cmd(cmd, os.path.join(cfg["workdir"], "logs", "ledger.log"), env,
                  attempts=attempts_for(cfg), backoff=b, cap=cap)
    if rc != 0:
        return False
    state["ledger_json"] = prefix + ".unified.json"
    return True


def stage_kb_check(cfg, state, env):
    """只读检查 RAGFlow 数据集是否可达（不做任何修改）。"""
    key = os.environ.get("RAGFLOW_API_KEY")
    if not key:
        log("  未提供 RAGFLOW_API_KEY，跳过知识库检查")
        return True
    try:
        sys.path.insert(0, HERE)
        from bid_assistant import RAGFlowRetriever
        r = RAGFlowRetriever()
        ids = r.list_datasets()
        names = {}
        try:
            for d in r._request("GET", "/api/v1/datasets").get("data") or []:
                names[d.get("id")] = d.get("name")
        except Exception:
            pass
        log(f"  知识库可达，数据集 {len(ids)} 个")
        for i in ids:
            log(f"    - {names.get(i, '?')}  ({i})")
        wanted = cfg.get("dataset_ids") or []
        missing = [d for d in wanted if d not in ids]
        if missing:
            log(f"  ✗ 配置的数据集不存在：{missing}")
            return False
        return True
    except Exception as e:
        log(f"  ✗ 知识库检查失败：{e}")
        return False


def _stem(path):
    return os.path.splitext(os.path.basename(path))[0]


def stage_analyze(cfg, state, env):
    out = os.path.join(cfg["workdir"])
    ledger = state.get("ledger_json") or os.path.join(HERE, "资质台账.unified.json")
    cmd = [PY, os.path.join(HERE, "bid_assistant.py"), "run", cfg["tender_file"],
           "--ledger", ledger, "--out", out]
    opts = cfg.get("options", {})
    if opts.get("no_llm"):
        cmd.append("--no-llm")
    if opts.get("no_ocr"):
        cmd.append("--no-ocr")
    if opts.get("no_ragflow"):
        cmd.append("--no-ragflow")
    if opts.get("dpi"):
        cmd += ["--dpi", str(opts["dpi"])]
    if opts.get("threshold") is not None:
        cmd += ["--threshold", str(opts["threshold"])]
    if cfg.get("dataset_ids"):
        cmd += ["--datasets", ",".join(cfg["dataset_ids"])]
    b, cap = retry_params(cfg)
    rc = run_cmd(cmd, os.path.join(out, "logs", "analyze.log"), env,
                  attempts=attempts_for(cfg), backoff=b, cap=cap)
    if rc != 0:
        return False
    stem = _stem(cfg["tender_file"])
    state["requirements"] = os.path.join(out, f"{stem}.requirements.json")
    state["match"] = os.path.join(out, f"{stem}.match.json")
    state["missing_report"] = os.path.join(out, f"{stem}.缺失清单.md")
    return True


def stage_generate(cfg, state, env):
    req, match = state.get("requirements"), state.get("match")
    if not req or not match or not (os.path.isfile(req) and os.path.isfile(match)):
        log("  未找到上一步的 requirements/match，跳过生成（请先跑 analyze）")
        return False
    out = cfg["workdir"]
    cmd = [PY, os.path.join(HERE, "bid_generator.py"), "generate",
           "--req", req, "--match", match, "--out", out]
    if cfg.get("options", {}).get("force_generate", True):
        cmd.append("--force")
    if cfg.get("options", {}).get("no_retrieval"):
        cmd.append("--no-retrieval")
    b, cap = retry_params(cfg)
    rc = run_cmd(cmd, os.path.join(out, "logs", "generate.log"), env,
                  attempts=attempts_for(cfg), backoff=b, cap=cap)
    if rc != 0:
        return False
    stem = _stem(cfg["tender_file"])
    state["bid_md"] = os.path.join(out, f"{stem}.标书.md")
    state["bid_docx"] = os.path.join(out, f"{stem}.标书.docx")
    state["selfcheck"] = os.path.join(out, f"{stem}.标书.自检报告.md")
    return True


def stage_report(cfg, state, env):
    lines = [f"# Pipeline 执行报告：{cfg.get('project_name', '')}\n",
             f"- 执行时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
             f"- 工作目录：{os.path.abspath(cfg['workdir'])}",
             f"- 招标文件：{cfg['tender_file']}\n",
             "## 阶段状态\n", "| 阶段 | 状态 | 尝试 | 耗时(s) | 最近错误 |",
             "|---|---|---|---|---|"]
    for s in STAGES:
        st = state["stages"].get(s, {})
        status = st.get("status", "-")
        dur = st.get("duration", "")
        attempts = st.get("attempts", "")
        err = st.get("last_error", "") or ""
        err = err.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {s} | {status} | {attempts} | {dur} | {err} |")
    lines += ["\n## 产物\n"]
    for key, label in (("ledger_json", "标准台账 JSON"),
                       ("missing_report", "资质缺失清单"),
                       ("bid_md", "标书 Markdown"),
                       ("bid_docx", "标书 Word"),
                       ("selfcheck", "标书自检报告")):
        v = state.get(key)
        if v and os.path.isfile(v):
            lines.append(f"- {label}：`{os.path.relpath(v, cfg['workdir'])}`")
    lines += ["\n> 本流程由学习项目「投标助手」自动编排，结论需人工复核。"]
    rp = os.path.join(cfg["workdir"], "PIPELINE_REPORT.md")
    with open(rp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    log(f"  报告已生成：{rp}")
    return True


STAGE_FUNCS = {
    "preflight": stage_preflight,
    "ledger": stage_ledger,
    "kb_check": stage_kb_check,
    "analyze": stage_analyze,
    "generate": stage_generate,
    "report": stage_report,
}


# ------------------------------------------------------------------ 主控
def run_pipeline(cfg, only=None, rerun=False):
    os.makedirs(cfg["workdir"], exist_ok=True)
    os.makedirs(os.path.join(cfg["workdir"], "logs"), exist_ok=True)
    state = load_state(cfg)
    state["project"] = cfg.get("project_name")
    plan = [s for s in cfg["stages"] if s in STAGE_FUNCS]
    if only:
        plan = [s for s in plan if s in only]

    log(f"项目：{cfg.get('project_name')} | 工作目录：{cfg['workdir']}")
    log(f"计划阶段：{' -> '.join(plan)}")

    failed = []
    for stage in plan:
        prev = state["stages"].get(stage, {})
        if prev.get("status") == "ok" and not rerun:
            log(f"== [{stage}] 已成功，跳过（--rerun 可强制重跑）")
            continue
        log(f"== [{stage}] 开始")

        o = opts(cfg)
        stage_attempts = 1 if cfg.get("_no_retry") else int(o.get("stage_retries", 1)) + 1
        budget = float(o.get("stage_time_budget", 900.0))
        backoff = float(o.get("retry_backoff", 2.0))
        cap = float(o.get("retry_max_wait", 60.0))
        stage_start = time.time()
        ok, last_err = False, ""
        used = 0

        for i in range(1, stage_attempts + 1):
            used = i
            if i > 1:
                wait = backoff_seconds(i - 1, backoff, cap)
                log(f"  阶段第 {i}/{stage_attempts} 次尝试，等待 {wait:.1f}s")
                time.sleep(wait)
            t0 = time.time()
            try:
                ok = STAGE_FUNCS[stage](cfg, state, child_env(cfg))
                last_err = "" if ok else "阶段返回失败（详见该阶段日志）"
            except Exception as e:
                ok = False
                last_err = f"{type(e).__name__}: {e}"
                log(f"  阶段异常：{last_err}")
            log(f"  第 {i} 次尝试耗时 {round(time.time() - t0, 1)}s -> "
                f"{'成功' if ok else '失败'}")
            if ok:
                break
            # 时间预算保护：超预算不再重试
            elapsed = time.time() - stage_start
            if i < stage_attempts and elapsed >= budget:
                log(f"  阶段累计耗时 {elapsed:.0f}s 超过预算 {budget:.0f}s，停止重试")
                break

        dur = round(time.time() - stage_start, 1)
        state["stages"][stage] = {"status": "ok" if ok else "failed",
                                  "attempts": used,
                                  "duration": dur,
                                  "last_error": "" if ok else last_err,
                                  "finished_at": datetime.now().isoformat(timespec="seconds")}
        save_state(cfg, state)
        log(f"== [{stage}] {'成功' if ok else '失败'} (尝试 {used} 次，{dur}s)")
        if not ok:
            failed.append(stage)
            if stage in ("preflight", "ledger", "analyze"):
                log("  关键阶段失败，终止后续阶段")
                break

    save_state(cfg, state)
    if failed:
        log(f"流程未完全成功，失败阶段：{failed}")
        return 1
    log("流程全部完成")
    return 0


def show_status(cfg):
    state = load_state(cfg)
    print(f"项目：{state.get('project')}")
    print(f"工作目录：{cfg['workdir']}")
    for s in STAGES:
        st = state["stages"].get(s, {})
        status = st.get("status", "-")
        dur = st.get("duration")
        dur_s = f"{dur}s" if dur is not None else ""
        att = st.get("attempts", "")
        err = (st.get("last_error") or "")[:60]
        print(f"  {s:<10} {status:<8} 尝试={att or '-':<3} {dur_s:<8} {err}")
    print("\n最近产物：")
    for k in ("ledger_json", "missing_report", "bid_md", "bid_docx", "selfcheck"):
        v = state.get(k)
        print(f"  {k:<16} {v or '-'}")


def main():
    ap = argparse.ArgumentParser(description="投标助手全流程编排（学习项目）")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="运行流程")
    r.add_argument("--config", required=True, help="配置文件 JSON")
    r.add_argument("--stages", default=None, help="只跑指定阶段，逗号分隔")
    r.add_argument("--rerun", action="store_true", help="强制重跑已成功阶段")
    r.add_argument("--retries", type=int, default=None,
                   help="每阶段总尝试次数（覆盖配置；如 --retries 3 表示最多 3 次）")
    r.add_argument("--no-retry", action="store_true", help="关闭所有重试")
    s = sub.add_parser("status", help="查看状态")
    s.add_argument("--config", required=True)
    args = ap.parse_args()

    if args.cmd == "run":
        cfg = load_config(args.config)
        only = [x.strip() for x in args.stages.split(",")] if args.stages else None
        if args.no_retry:
            cfg["_no_retry"] = True
        if args.retries is not None:
            n = max(1, int(args.retries))
            cfg["options"]["stage_retries"] = n - 1
            cfg["options"]["preflight_retries"] = n
        sys.exit(run_pipeline(cfg, only=only, rerun=args.rerun))
    if args.cmd == "status":
        show_status(load_config(args.config))
        return
    ap.print_help()


if __name__ == "__main__":
    main()
