#!/usr/bin/env python3
"""竞赛 13 实验编排：白盒 200 题派发 + 异步 gold 批改 + 黑盒轨迹到 300 停。

用户 2026-12-08 拍板的边界（务必先读）：

  1. ``gold_sql`` / ``gold_rows`` 只进**隐藏评分器**（grade 阶段，学习结束之后），
     绝不进 Phase1 追问器 / P2 critic 的「学习成功判据」。否则等于把标准答案
     交给追问判官再让它按答案反推学生，测到的是抄答案、不是泛化。
  2. 白盒 200 题由本脚本逐题派发，每题独立 ``req_id``。派发进程**不 import
     gold_store**，只落学习侧答案快照 ``comp13_whitebox_answers.jsonl``；
     快照里不允许出现 gold_sql / gold_rows / verdict 任何字段。
  3. 批改是**异步**的：学习跑完后（甚至中断后随时）单独执行 grade，读答案
     快照，用 ``gold_sql`` 在场景库只读实跑，与学习侧候选 SQL 结果做
     multiset 执行匹配（BIRD 口径），输出 gold_view 兼容的批改账。
  4. 黑盒自由学由本脚本作 supervisor：监控 ``learn_trace.jsonl`` 行数，达到
     ``baseline + 300`` 时写 ``pilot_state.json`` 的 ``stop_requested``。
     scene_learn.py:573 每轮自查该信号，当前任务收尾后优雅退出（不硬杀），
     核心循环一行不改。
  5. 跑测试默认关联网：``actions.set_switch(scene, "MCP 远端工具"/"联网能力",
     False)``，与 math_world_experiment.py:183-184 同构；开关经
     actions._save_snapshot() 落盘，子进程 curriculum_auto.py:861 /
     preflight.py:67 / learn_orchestrate.py:280 的 restore_switches() 会生效。
  6. 自由学 100 题**由 MVE 自己出**（auto 模式队列空自动出题），脚本只按
     ``baseline + 300`` 写停止信号，不派发题面。启动前执行 ``preflight``
     硬闸门：对真实渲染出的出题观察面逐字扫描自指材料，不干净就拒绝启动。

诚实边界：
  · 关的是**工具层联网能力**，不关 LLM API（glm-4-flash / embedding-3）——
    学习本身必须调模型。若竞赛要求物理断网，需另配本地模型，本脚本不伪造。
  · white200.json / bird60.sqlite 不在 git（大文件），真跑需部署到 VPS 场景 O。
  · 赛题要求 BM25 词袋检索器；本实验只做计时/批改诊断，不代表合规参赛提交。

用法（在 mve/ 目录下）：

    python3 competition13_experiment.py offline --scene O
    python3 competition13_experiment.py whitebox --scene O --limit 3
    python3 competition13_experiment.py grade --scene O
    python3 competition13_experiment.py free --scene O --trace-target 300
    python3 competition13_experiment.py report --scene O
    python3 competition13_experiment.py run --scene O        # 串起全流程
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

DEFAULT_SCENE = "O"
DEFAULT_WHITEBOX = ROOT / "scene_data" / "DS" / "white200.json"
TRACE_PATH = HERE / "learn_trace.jsonl"
PILOT_STATE = HERE / "pilot_state.json"
ANSWERS_PATH = HERE / "comp13_whitebox_answers.jsonl"
STATE_PATH = HERE / "comp13_experiment_state.json"
GRADED_PATH = ROOT / "logs" / "comp13_grade.jsonl"
SUMMARY_PATH = ROOT / "logs" / "comp13_grade_summary.json"
SKILLS_PATH = HERE / "skill_store.json"
REPORT_JSON = ROOT / "logs" / "competition13_metrics.json"
REPORT_MD = ROOT / "logs" / "competition13_metrics.md"

# 学习侧答案快照里禁止出现的字段（证明 gold 没进学习侧）
FORBIDDEN_IN_ANSWERS = ("gold_sql", "gold_rows", "gold_sample", "verdict", "score")

# 与 gold_store._candidate_sqls 同构，但最短长度从 20 放宽到 8、并改用
# lookahead 不吞结尾引号：避免 ``x = "SELECT b FROM u"`` 这类短 SQL 被漏抽，
# 否则批改会把「交了 SQL」误记成 no_answer（旧旁观账 10 条全 no_answer 的坑）。
_SQL_RE = re.compile(r"\b(SELECT|WITH)\b[^\"]{8,}?(?=;|\"|$)",
                     re.IGNORECASE | re.DOTALL)


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------
def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                out.append(row)
        except Exception:
            continue
    return out


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with open(path, "rb") as f:
        return sum(1 for ln in f if ln.strip())


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)


def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# --------------------------------------------------------------------------
# 关联网（跑测试时）
# --------------------------------------------------------------------------
def go_offline(scene: str = DEFAULT_SCENE, *, allow_online: bool = False,
               actions_mod: Any = None) -> dict[str, Any]:
    """关工具层联网能力组，同 math_world_experiment.p2_switch_off。

    ``allow_online=True`` 时明确不关（诊断用），返回值如实标 offline=False。
    """
    if allow_online:
        return {"offline": False, "scene": scene,
                "why": "显式 --allow-online，未拨开关"}
    if actions_mod is None:
        import actions as actions_mod  # type: ignore[no-redef]
    try:
        actions_mod.restore_switches()
    except Exception:
        pass
    r1 = actions_mod.set_switch(scene, "MCP 远端工具", False)
    r2 = actions_mod.set_switch(scene, "联网能力", False)
    still: list[str] = []
    try:
        still = [str(e.get("name") or "")
                 for e in actions_mod.enabled_entries(scene)]
    except Exception:
        pass
    return {
        "offline": True, "scene": scene,
        "switches": {"MCP 远端工具": r1.get("enabled"),
                     "联网能力": r2.get("enabled")},
        "still_enabled": still,
        "note": "只关工具层；LLM API 仍可调用（学习必须调模型）",
        "ts": _ts(),
    }


# --------------------------------------------------------------------------
# 白盒：200 题逐题派发（学习侧零 gold）
# --------------------------------------------------------------------------
def _learner_sqls(result: dict[str, Any], cap: int = 5) -> list[str]:
    """只从学习侧 result 抽候选 SQL，与 gold_store._candidate_sqls 同构。

    刻意不 import gold_store / 不读注册表：派发进程与标准答案物理隔离。
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(sql: Any) -> None:
        s = str(sql or "").strip().rstrip(';"\n\r \t').strip()
        if s and s.lower().startswith(("select", "with")) and s not in seen:
            seen.add(s)
            out.append(s)

    execution = result.get("execution") or {}
    add(execution.get("sql"))
    for src in (str((result.get("milestone_skill") or {}).get("session_code") or ""),
                str((result.get("phase2") or {}).get("final_code") or "")):
        if src and not src.isdigit():
            for m in _SQL_RE.finditer(src):
                add(m.group(0))
    for it in ((result.get("skills") or {}).get("added") or []):
        if isinstance(it, dict):
            for k in ("sql", "code", "rollout_sql", "session_code"):
                add(it.get(k))
    return out[:cap]


def _default_runner(question: str, scene: str, req_id: str) -> dict[str, Any]:
    """现成入口：dashboard.py:4808 同款 asyncio.run(start_learning(...))。"""
    import learn_orchestrate
    return asyncio.run(learn_orchestrate.start_learning(
        question, scene_id=scene, req_id=req_id))


def dispatch_whitebox(
    scene: str = DEFAULT_SCENE,
    whitebox_path: Path = DEFAULT_WHITEBOX,
    answers_path: Path = ANSWERS_PATH,
    state_path: Path = STATE_PATH,
    trace_path: Path = TRACE_PATH,
    *,
    limit: int = 0,
    trace_target: int = 300,
    allow_online: bool = False,
    runner: Callable[[str, str, str], dict[str, Any]] | None = None,
    actions_mod: Any = None,
) -> dict[str, Any]:
    """逐题派发白盒题；只落学习侧答案快照，绝不写 gold / verdict。

    每题独立 ``req_id = comp13-wb-<qid>``；轨迹基线在派发前记录，供 free
    阶段算 ``baseline + trace_target``。
    """
    items = json.loads(whitebox_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise ValueError("白盒注册表必须是 JSON 数组")
    picked = items[:limit] if limit and limit > 0 else items
    baseline = _count_lines(trace_path)
    offline = go_offline(scene, allow_online=allow_online,
                         actions_mod=actions_mod)
    state = {
        "scene": scene, "phase": "whitebox",
        "baseline_trace_lines": baseline,
        "trace_target": int(trace_target),
        "whitebox_total": len(items),
        "whitebox_dispatched": 0,
        "started_at": _ts(),
        "offline": offline.get("offline"),
    }
    _atomic_json(state_path, state)

    run = runner or _default_runner
    dispatched = 0
    for it in picked:
        qid = str(it.get("qid") or "").strip()
        question = str(it.get("question") or "").strip()
        if not question:
            continue
        label = qid or f"{dispatched:04d}"
        req_id = f"comp13-wb-{label}"
        try:
            result = run(question, scene, req_id) or {}
        except Exception as e:
            result = {"status": "failed", "why": f"{type(e).__name__}: {e}"}
        row = {
            "ts": _ts(),
            "phase": "whitebox",
            "scene": scene,
            "run_id": req_id,
            "req_id": req_id,
            "qid": qid,
            "question": question,
            "status": str(result.get("status") or ""),
            "why": str(result.get("why") or "")[:220],
            "learner_sqls": _learner_sqls(result),
            "retrieve_ms": (result.get("retrieval") or {}).get("retrieve_ms"),
            "e2e_ms": result.get("e2e_ms"),
            "retrieved_n": (result.get("retrieval") or {}).get("retrieved_n"),
            "skills_added": len((result.get("skills") or {}).get("added") or []),
        }
        for bad in FORBIDDEN_IN_ANSWERS:
            if bad in row:
                raise RuntimeError(f"学习侧答案快照泄漏了 {bad}")
        _append_jsonl(answers_path, row)
        dispatched += 1

    state.update({"phase": "whitebox_done", "whitebox_dispatched": dispatched,
                  "finished_at": _ts()})
    _atomic_json(state_path, state)
    return {"scene": scene, "dispatched": dispatched,
            "baseline_trace_lines": baseline, "answers": str(answers_path),
            "offline": offline}


# --------------------------------------------------------------------------
# 异步批改：gold_sql 只读实跑，multiset 执行匹配
# --------------------------------------------------------------------------
def grade_one(row: dict[str, Any], scene: str, gold_api: Any,
             *, run_id_prefix: str = "") -> dict[str, Any]:
    """对一条学习侧答案快照出 verdict；不回写任何学习状态。"""
    q = str(row.get("question") or "").strip()
    g = gold_api.for_question(scene, q)
    base = {
        "ts": _ts(),
        "topic_id": str(row.get("run_id") or ""),
        "question": q[:120],
        "scene": scene,
        "qid": str(row.get("qid") or ""),
        "run_id": str(row.get("run_id") or ""),
        "phase": "whitebox_graded",
        "retrieve_ms": row.get("retrieve_ms"),
        "e2e_ms": row.get("e2e_ms"),
        "learner_sqls_n": len(row.get("learner_sqls") or []),
        "source": "gold_sql",
        "observer": False,
        "grader": "competition13_experiment.grade",
    }
    if not g:
        return {**base, "verdict": "skip", "score": None,
                "why": "不在 gold 注册表或场景无库", "gold_rows_n": 0,
                "gold_sample": None, "learner_sql_tried": 0,
                "db_id": "", "difficulty": ""}
    db_path = str(g.get("_db_path") or "")
    gold_rows, gerr = gold_api.run_sql(db_path, str(g.get("gold_sql") or ""))
    if gold_rows is None:
        verdict, score, why = "gold_error", None, f"gold 实跑失败：{gerr}"
        n_tried = 0
    else:
        verdict, score, why = "no_answer", None, "学习侧没有可对照的结果集"
        n_tried = 0
        for cand in (row.get("learner_sqls") or []):
            lr, _ = gold_api.run_sql(db_path, cand)
            if lr is None:
                continue
            n_tried += 1
            if gold_api._rows_key(lr) == gold_api._rows_key(gold_rows):
                verdict, score = "correct", 1
                why = "结果集与 gold 一致（执行匹配）"
                break
            verdict, score = "wrong", 0
            why = (f"结果集与 gold 不一致（学习侧 {len(lr)} 行 / "
                   f"gold {len(gold_rows)} 行）")
        if verdict == "no_answer":
            why = f"学习侧 {n_tried} 个候选都没跑出结果集 / 没抽到 SQL"
    return {
        **base,
        "db_id": str(g.get("db_id") or ""),
        "difficulty": str(g.get("difficulty") or ""),
        "verdict": verdict, "score": score, "why": why,
        "gold_rows_n": len(gold_rows) if gold_rows is not None else 0,
        "gold_sample": gold_rows[:3] if gold_rows else None,
        "learner_sql_tried": n_tried,
    }


def grade_answers(
    scene: str = DEFAULT_SCENE,
    answers_path: Path = ANSWERS_PATH,
    graded_path: Path = GRADED_PATH,
    summary_path: Path = SUMMARY_PATH,
    state_path: Path = STATE_PATH,
    *,
    gold_api: Any = None,
) -> dict[str, Any]:
    """异步批改：读答案快照，逐题判，写 gold_view 兼容账与结论汇总。"""
    if gold_api is None:
        import gold_store as gold_api  # type: ignore[no-redef]
    rows = _jsonl(answers_path)
    counts: dict[str, int] = {}
    views: list[dict[str, Any]] = []
    for row in rows:
        view = grade_one(row, scene, gold_api)
        _append_jsonl(graded_path, view)
        views.append(view)
        v = str(view.get("verdict") or "unknown")
        counts[v] = counts.get(v, 0) + 1
    graded_n = sum(counts.get(k, 0)
                   for k in ("correct", "wrong", "no_answer"))
    summary = {
        "scene": scene, "ts": _ts(),
        "answers": len(rows), "by_verdict": counts,
        "execution_accuracy": (counts.get("correct", 0) / graded_n
                               if graded_n else None),
        "graded_path": str(graded_path),
        "note": "gold_sql 只在此时实跑；学习/追问/critic 阶段零 gold 输入",
    }
    _atomic_json(summary_path, summary)
    if state_path.exists():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st.update({"phase": "graded", "grade_summary": summary})
            _atomic_json(state_path, st)
        except Exception:
            pass
    return summary


# --------------------------------------------------------------------------
# 自指污染预检：启动自由学（100 题由 MVE 自己出）之前的硬闸门
# --------------------------------------------------------------------------
SELF_REF_MARKERS = (
    "B ⊆ A", "B≠A", "B != A", "真实代码仓库", "原机", "证明仓库",
    "仓库对自己的声明", "Cantor", "停机问题", "自指", "自我感知",
    "围绕自身", "自我拆解", "repo_observation",
)


def preflight_self_reference(scene: str, *, scenes_mod: Any = None,
                             curriculum_mod: Any = None,
                             registry_mod: Any = None) -> dict[str, Any]:
    """断言该场景的自由学出题上下文里没有任何自指材料。

    背景：curriculum_auto.py 的 _is_grounded() 分支（verify_claim 场景）会把
    「真实代码仓库 / B⊆A / 证明仓库声明与真实行为不一致」写进观察面；那套
    出题契约会让自由学围绕 MVE 自己拆解，污染本实验的 100 道自发题。

    场景 O 不声明 verify_claim，故该分支不触发；但这里不靠配置猜，而是在
    启动前对**真实渲染出的观察面**逐字扫描，并检查跨场景残留的历史任务账
    与已登记题。任一不干净就抛 RuntimeError，拒绝启动自由学。

    模块可注入，便于零联网单元测试。
    """
    if scenes_mod is None:
        import scenes as scenes_mod  # type: ignore[no-redef]
    if curriculum_mod is None:
        import curriculum_auto as curriculum_mod  # type: ignore[no-redef]
    decl = scenes_mod.get_scene(str(scene)) or {}

    agent = curriculum_mod.agent_for(str(scene))
    grounded = bool(agent._is_grounded())
    obs = agent.render_observation() or {}
    obs_text = "\n".join(str(v or "") for v in obs.values())
    obs_hits = [m for m in SELF_REF_MARKERS if m in obs_text]

    hist_parts = [str(x) for x in (getattr(agent, "completed_tasks", None) or [])]
    hist_parts += [str(x) for x in (getattr(agent, "failed_tasks", None) or [])]
    if registry_mod is None:
        try:
            import req_registry as registry_mod  # type: ignore[no-redef]
        except Exception:
            registry_mod = None
    if registry_mod is not None:
        try:
            hist_parts += [str((x or {}).get("question") or "")
                           for x in (registry_mod.list_reqs(str(scene)) or [])]
        except Exception:
            pass
    hist_text = "\n".join(hist_parts)
    hist_hits = [m for m in SELF_REF_MARKERS if m in hist_text]

    checks = {
        "verify_claim_empty": not bool(decl.get("verify_claim")),
        "not_grounded": not grounded,
        "observation_clean": not obs_hits,
        "history_clean": not hist_hits,
    }
    report: dict[str, Any] = {
        "scene": str(scene), "checked_at": _ts(),
        "verify_claim": decl.get("verify_claim"),
        "is_grounded": grounded,
        "observation_chars": len(obs_text),
        "biome": str(obs.get("biome") or "")[:200],
        "checks": checks,
        "observation_hits": obs_hits, "history_hits": hist_hits,
        "clean": all(checks.values()),
    }
    if not report["clean"]:
        bad = {k: v for k, v in checks.items() if not v}
        raise RuntimeError(
            "自指污染预检未通过，拒绝启动自由学："
            + json.dumps(bad, ensure_ascii=False)
            + f"；命中标记 {obs_hits + hist_hits}")
    return report


# --------------------------------------------------------------------------
# 黑盒：轨迹到 300 停止（外部 supervisor，不改核心循环）
# --------------------------------------------------------------------------
def set_stop_requested(path: Path, value: bool, *, why: str = "") -> dict[str, Any]:
    """读-改-写保留 pilot_state 其余字段；原子替换，不硬杀进程。"""
    cur: dict[str, Any] = {}
    if path.exists():
        try:
            cur = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cur, dict):
                cur = {}
        except Exception:
            cur = {}
    cur["stop_requested"] = bool(value)
    if why:
        cur["why"] = why
    _atomic_json(path, cur)
    return cur


def run_free(
    scene: str = DEFAULT_SCENE,
    trace_path: Path = TRACE_PATH,
    pilot_state_path: Path = PILOT_STATE,
    state_path: Path = STATE_PATH,
    *,
    trace_target: int = 300,
    free_budget: int = 100,
    poll_interval: float = 2.0,
    wait_timeout: float = 180.0,
    baseline: int | None = None,
    allow_online: bool = False,
    actions_mod: Any = None,
    popen: Callable[..., Any] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """启动自由学并监控轨迹行数，到 baseline+trace_target 写停止信号。

    停止靠 scene_learn.py:573 每轮自查 pilot_state.stop_requested，当前任务
    收尾后优雅退出；max_iterations 仅作兜底，不是主判据。
    """
    if baseline is None:
        if state_path.exists():
            try:
                baseline = int(json.loads(
                    state_path.read_text(encoding="utf-8")
                ).get("baseline_trace_lines") or 0)
            except Exception:
                baseline = _count_lines(trace_path)
        else:
            baseline = _count_lines(trace_path)
    target_abs = int(baseline) + int(trace_target)
    offline = go_offline(scene, allow_online=allow_online,
                         actions_mod=actions_mod)
    set_stop_requested(pilot_state_path, False, why="竞赛13自由学中")

    launch = popen or subprocess.Popen
    cmd = [sys.executable, str(HERE / "scene_learn.py"),
           "--scene", scene, "--curriculum", "auto",
           "--max-iterations", str(int(free_budget))]
    proc = launch(cmd, cwd=str(HERE))

    stop_at: str | None = None
    reason = ""
    t0 = now()
    while True:
        n = _count_lines(trace_path)
        if n >= target_abs:
            set_stop_requested(pilot_state_path, True,
                               why=f"轨迹达 {n}/{target_abs}，当前任务收尾后停")
            stop_at, reason = _ts(), f"trace {n} >= {target_abs}"
            break
        alive = proc.poll() is None if hasattr(proc, "poll") else False
        if not alive:
            reason = "自由学进程先退出（课程耗尽 / max_iterations / 连续无进展）"
            break
        if now() - t0 > wait_timeout:
            set_stop_requested(pilot_state_path, True,
                               why="supervisor 等待超时，发停止信号")
            stop_at, reason = _ts(), "supervisor wait_timeout"
            break
        sleeper(poll_interval)

    # 等当前任务收尾（协作式），不硬杀
    if stop_at and hasattr(proc, "wait"):
        try:
            proc.wait(timeout=wait_timeout)
        except Exception:
            reason += "；进程未在本轮等待窗口内退出（未强杀）"

    out = {
        "scene": scene, "baseline_trace_lines": int(baseline),
        "target_abs": target_abs, "trace_lines_now": _count_lines(trace_path),
        "stop_signal_sent": bool(stop_at), "stop_at": stop_at,
        "reason": reason, "offline": offline.get("offline"),
        "cmd": cmd,
    }
    if state_path.exists():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st.update({"phase": "free_done", "free": out})
            _atomic_json(state_path, st)
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------
# 报告（复用已有聚合脚本，不另造体系）
# --------------------------------------------------------------------------
def build_report(
    scene: str = DEFAULT_SCENE,
    trace_path: Path = TRACE_PATH,
    graded_path: Path = GRADED_PATH,
    skills_path: Path = SKILLS_PATH,
    report_json: Path = REPORT_JSON,
    report_md: Path = REPORT_MD,
    *,
    run: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    exec_run = run or subprocess.run
    cmd = [sys.executable, str(HERE / "competition13_metrics.py"),
           "--scene", scene, "--trace", str(trace_path),
           "--gold", str(graded_path), "--skills", str(skills_path),
           "--output", str(report_json), "--markdown-output", str(report_md)]
    proc = exec_run(cmd, cwd=str(HERE), capture_output=True, text=True)
    return {"cmd": cmd, "returncode": getattr(proc, "returncode", None),
            "stdout": (getattr(proc, "stdout", "") or "")[-800:],
            "stderr": (getattr(proc, "stderr", "") or "")[-800:],
            "report_json": str(report_json), "report_md": str(report_md)}


def cmd_run(args: argparse.Namespace, *,
            preflight_fn: Callable[[str], dict[str, Any]] | None = None
            ) -> dict[str, Any]:
    """串起 preflight → whitebox → grade → free → report。"""
    pf = (preflight_fn or preflight_self_reference)(args.scene)
    dispatch_whitebox(
        scene=args.scene, whitebox_path=args.whitebox,
        answers_path=args.answers, state_path=args.state,
        trace_path=args.trace, limit=args.limit,
        trace_target=args.trace_target, allow_online=args.allow_online)
    grade = grade_answers(scene=args.scene, answers_path=args.answers,
                          graded_path=args.graded, summary_path=args.summary,
                          state_path=args.state)
    free = run_free(scene=args.scene, trace_path=args.trace,
                    pilot_state_path=args.pilot_state, state_path=args.state,
                    trace_target=args.trace_target,
                    free_budget=args.free_budget,
                    poll_interval=args.poll_interval,
                    wait_timeout=args.wait_timeout,
                    allow_online=args.allow_online)
    report = build_report(scene=args.scene, trace_path=args.trace,
                          graded_path=args.graded, skills_path=args.skills,
                          report_json=args.report_json,
                          report_md=args.report_md)
    return {"preflight": pf, "grade": grade, "free": free, "report": report}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", default=DEFAULT_SCENE)
    ap.add_argument("--whitebox", type=Path, default=DEFAULT_WHITEBOX)
    ap.add_argument("--trace", type=Path, default=TRACE_PATH)
    ap.add_argument("--answers", type=Path, default=ANSWERS_PATH)
    ap.add_argument("--state", type=Path, default=STATE_PATH)
    ap.add_argument("--pilot-state", type=Path, default=PILOT_STATE)
    ap.add_argument("--graded", type=Path, default=GRADED_PATH)
    ap.add_argument("--summary", type=Path, default=SUMMARY_PATH)
    ap.add_argument("--skills", type=Path, default=SKILLS_PATH)
    ap.add_argument("--report-json", type=Path, default=REPORT_JSON)
    ap.add_argument("--report-md", type=Path, default=REPORT_MD)
    ap.add_argument("--trace-target", type=int, default=300)
    ap.add_argument("--free-budget", type=int, default=100)
    ap.add_argument("--limit", type=int, default=0, help="只派发前 N 题（调试）")
    ap.add_argument("--poll-interval", type=float, default=2.0)
    ap.add_argument("--wait-timeout", type=float, default=7200.0,
                    help="supervisor 等待上限（秒）；100 题自由学需数小时，默认 2 小时")
    ap.add_argument("--baseline", type=int, default=None)
    ap.add_argument("--allow-online", action="store_true",
                    help="诊断用：显式不关联网（默认跑测试就关）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("offline", "preflight", "whitebox", "grade", "free",
                 "report", "run", "state"):
        sub.add_parser(name)
    args = ap.parse_args(argv)

    if args.cmd == "offline":
        out: Any = go_offline(args.scene, allow_online=args.allow_online)
    elif args.cmd == "preflight":
        out = preflight_self_reference(args.scene)
    elif args.cmd == "whitebox":
        out = dispatch_whitebox(
            scene=args.scene, whitebox_path=args.whitebox,
            answers_path=args.answers, state_path=args.state,
            trace_path=args.trace, limit=args.limit,
            trace_target=args.trace_target, allow_online=args.allow_online)
    elif args.cmd == "grade":
        out = grade_answers(scene=args.scene, answers_path=args.answers,
                            graded_path=args.graded, summary_path=args.summary,
                            state_path=args.state)
    elif args.cmd == "free":
        preflight_self_reference(args.scene)   # 硬闸门：不干净就不许出题
        out = run_free(scene=args.scene, trace_path=args.trace,
                       pilot_state_path=args.pilot_state, state_path=args.state,
                       trace_target=args.trace_target,
                       free_budget=args.free_budget,
                       poll_interval=args.poll_interval,
                       wait_timeout=args.wait_timeout,
                       baseline=args.baseline,
                       allow_online=args.allow_online)
    elif args.cmd == "report":
        out = build_report(scene=args.scene, trace_path=args.trace,
                           graded_path=args.graded, skills_path=args.skills,
                           report_json=args.report_json,
                           report_md=args.report_md)
    elif args.cmd == "run":
        out = cmd_run(args)
    else:
        out = (json.loads(args.state.read_text(encoding="utf-8"))
               if args.state.exists() else {"phase": "no_state"})
        out["trace_lines_now"] = _count_lines(args.trace)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
