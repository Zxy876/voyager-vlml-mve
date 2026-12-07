#!/usr/bin/env python3
"""gold MCP server —— 纯旁观者的 gold 对照（2026-11-28 用户拍板）。

定位（与用户对齐的口径，一条都不能违反）
----------------------------------------
1. **不允许影响 MVE 学习**：不 import 学习编排、不写任何 MVE 学习状态；
   学习闭环（learn_orchestrate / scene_learn / 出题 / critic）完全不知道它存在。
2. **同步跑当前 topic 的题目**：网关每轮 Phase1 ③ connect_all() 会拉起本进程
   （stdio server，同 mcp_neko_server.py 的手写 JSON-RPC 模式）；进程启动时
   旁观线程从上次读到的偏移继续追 run_log.jsonl（只读），把新出现的轮次
   用 gold SQL 对场景库实跑对照。
3. **对照结果给人看**：只写三个自己的文件——
   - logs/gold_view.jsonl    每轮一条判定流水（追加）
   - mve/gold_view.json      汇总（总数/分布/最近 20 条，面板与人直接读）
   - vlml0_referee STORE     面板「裁判 · 标准答案」卡的展示缓存（source=gold_sql）
   另外暴露 3 个工具：gold_answer / gold_compare / gold_view（按需查）。

诚实边界：gold SQL 只读（URI ro + query_only）；8s 超时；多候选实跑上限 3 个；
判不出就如实写 verdict，绝不编造。数据源无关的题不碰（verdict=skip）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import gold_store  # noqa: E402  注册表 + 只读实跑 + 裁判展示缓存写入

RUN_LOG = HERE / "run_log.jsonl"
VIEW_JSONL = HERE.parent / "logs" / "gold_view.jsonl"
VIEW_JSON = HERE / "gold_view.json"
OFFSET = HERE.parent / "logs" / ".gold_watcher_offset"
LEARN_FIELDS = ("sql", "generated_task", "task", "narrative", "feedback", "hint")
SQL_RE = re.compile(r"\b(SELECT|WITH)\b[^\"\']{20,}?(;|\"|$)",
                    re.IGNORECASE | re.DOTALL)


# ---------------------------------------------------------------- 旁观判定 --
def _learner_candidates(rec: dict) -> list[str]:
    """学习侧 SQL 候选（全部只读）：run_log 文本字段 + 技能配方（skill_store）。

    技能关联：run_log.topic_id=consume_<8hex> ↔ skill.topic=learn_<8hex>，
    取尾 8 位对齐；SQL 抽自 code 与 blueprint.rollout_sql。"""
    seen: set[str] = set()
    out: list[str] = []
    for f in LEARN_FIELDS:
        src = str(rec.get(f) or "")
        if len(src) < 20:
            continue
        for m in SQL_RE.finditer(src):
            s = m.group(0).strip().rstrip(";")
            if s not in seen:
                seen.add(s)
                out.append(s)
    # 技能配方通道（里程碑复合技能的交付程序里才有真 SQL）
    try:
        import skill_store
        tid = str(rec.get("topic_id") or "")
        tail = tid.rsplit("_", 1)[-1] if "_" in tid else ""
        if tail:
            for sk in skill_store.all_skills():
                stopic = str(sk.get("topic") or "")
                if not stopic.endswith(tail):
                    continue
                for src in (str(sk.get("code") or ""),
                            str((sk.get("blueprint") or {}).get("rollout_sql") or "")):
                    for m in SQL_RE.finditer(src):
                        s = m.group(0).strip().rstrip(";")
                        if s not in seen:
                            seen.add(s)
                            out.append(s)
    except Exception:
        pass
    return out[:5]


def _observe_record(rec: dict) -> dict | None:
    """对一条 run_log 记录做 gold 对照（纯读）。返回视图记录或 None。"""
    q = str(rec.get("question") or "").strip()
    scene = str(rec.get("scene") or rec.get("scene_id") or "")
    if not q:
        return None
    g = gold_store.for_question(scene, q)
    if not g:
        return {"topic_id": str(rec.get("topic_id") or ""), "question": q[:120],
                "verdict": "skip", "score": None,
                "why": "数据源无关（不在 gold 注册表或场景无库）",
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "observer": True}
    db_path = g["_db_path"]
    gold_rows, gerr = gold_store.run_sql(db_path, str(g.get("gold_sql") or ""))
    if gold_rows is None:
        verdict, score, why = "gold_error", None, f"gold 实跑失败：{gerr}"
        n_tried = 0
    else:
        verdict, score, why, n_tried = "no_answer", None, "学习侧没有可对照的结果集", 0
        for cand in _learner_candidates(rec):
            lr, _ = gold_store.run_sql(db_path, cand)
            if lr is None:
                continue
            n_tried += 1
            if gold_store._rows_key(lr) == gold_store._rows_key(gold_rows):
                verdict, score, why = "correct", 1, "结果集与 gold 一致（执行匹配）"
                break
            verdict, score = "wrong", 0
            why = (f"结果集与 gold 不一致（学习侧 {len(lr)} 行 / "
                   f"gold {len(gold_rows)} 行）")
        if verdict == "no_answer":
            why = f"学习侧 {n_tried} 个候选都没跑出结果集 / 没抽到 SQL"

    view = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "topic_id": str(rec.get("topic_id") or ""),
        "question": q[:120],
        "scene": scene,
        "db_id": str(g.get("db_id") or ""),
        "difficulty": str(g.get("difficulty") or ""),
        "verdict": verdict, "score": score, "why": why,
        "gold_rows_n": len(gold_rows) if gold_rows is not None else 0,
        "gold_sample": gold_rows[:3] if gold_rows else None,
        "learner_sql_tried": n_tried,
        "source": "gold_sql", "observer": True,
    }
    # 面板「裁判 · 标准答案」展示缓存（只写展示缓存，不碰学习状态）
    try:
        gold_store._save_referee_fact(
            {"absorbed": {"topic_id": view["topic_id"]}}, g, gold_rows, q)
    except Exception:
        pass
    return view


def _atomic_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)


def _watcher_loop() -> None:
    """追 run_log.jsonl 偏移（只读），新记录逐条旁观对照，写自己的视图文件。"""
    off = 0
    try:
        off = json.loads(OFFSET.read_text()).get("offset", 0)
    except Exception:
        pass
    # 视图汇总从流水重建（进程被网关 terminate 后下次拉起重算，不丢账）
    while True:
        try:
            if RUN_LOG.exists():
                data = RUN_LOG.read_bytes()
                if off < len(data):
                    chunk = data[off:].decode("utf-8", errors="replace")
                    lines = chunk.splitlines()
                    if not chunk.endswith("\n") and lines:
                        lines, used = lines[:-1], sum(
                            len(l.encode("utf-8", "replace")) + 1
                            for l in lines[:-1])
                    else:
                        used = len(chunk.encode("utf-8"))
                    n_new = 0
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        v = _observe_record(rec)
                        if not v:
                            continue
                        VIEW_JSONL.parent.mkdir(parents=True, exist_ok=True)
                        with VIEW_JSONL.open("a", encoding="utf-8") as f:
                            f.write(json.dumps(v, ensure_ascii=False) + "\n")
                        n_new += 1
                    off += used
                    _atomic_json(OFFSET, {"offset": off})
                    _rebuild_summary()
                    if n_new:
                        print(f"[gold-watch] 本批旁观 {n_new} 条，偏移 {off}",
                              flush=True)
        except Exception as e:
            print(f"[gold-watch] 轮询异常（继续）：{type(e).__name__}: {e}",
                  flush=True)
        time.sleep(5)


def _rebuild_summary() -> None:
    try:
        recs = []
        if VIEW_JSONL.exists():
            for line in VIEW_JSONL.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        pass
        by = {}
        for r in recs:
            by[r["verdict"]] = by.get(r["verdict"], 0) + 1
        _atomic_json(VIEW_JSON, {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "note": "gold 对照 · 纯旁观（不影响 MVE 学习）",
            "total": len(recs),
            "by_verdict": by,
            "recent": recs[-20:],
        })
    except Exception as e:
        print(f"[gold-watch] 汇总异常：{type(e).__name__}: {e}", flush=True)


# ------------------------------------------------------------- MCP 工具层 --
def _tool_gold_answer(a: dict) -> dict:
    q = str(a.get("question") or "").strip()
    scene = str(a.get("scene_id") or "")
    g = gold_store.for_question(scene, q)
    if not g:
        return {"ok": False, "why": "该题不在 gold 注册表（数据源无关）"}
    rows, err = gold_store.run_sql(g["_db_path"], str(g.get("gold_sql") or ""))
    return {"ok": rows is not None, "db_id": g.get("db_id"),
            "difficulty": g.get("difficulty"), "rows": rows, "error": err}


def _tool_gold_compare(a: dict) -> dict:
    q = str(a.get("question") or "").strip()
    scene = str(a.get("scene_id") or "")
    learner_sql = str(a.get("learner_sql") or "").strip()
    g = gold_store.for_question(scene, q)
    if not g:
        return {"ok": False, "why": "该题不在 gold 注册表（数据源无关）"}
    db_path = g["_db_path"]
    gold_rows, gerr = gold_store.run_sql(db_path, str(g.get("gold_sql") or ""))
    if gold_rows is None:
        return {"ok": False, "verdict": "gold_error", "error": gerr}
    lr, lerr = gold_store.run_sql(db_path, learner_sql)
    if lr is None:
        return {"ok": True, "verdict": "no_answer",
                "why": f"learner SQL 没跑出结果集（{lerr}）",
                "gold_rows": gold_rows[:5], "gold_rows_n": len(gold_rows)}
    same = gold_store._rows_key(lr) == gold_store._rows_key(gold_rows)
    return {"ok": True, "verdict": "correct" if same else "wrong",
            "score": 1 if same else 0,
            "learner_rows_n": len(lr), "gold_rows_n": len(gold_rows),
            "learner_rows": lr[:5], "gold_rows": gold_rows[:5]}


def _tool_gold_view(a: dict) -> dict:
    try:
        d = json.loads(VIEW_JSON.read_text(encoding="utf-8"))
        n = int(a.get("recent_n") or 10)
        d["recent"] = d.get("recent", [])[-n:]
        return {"ok": True, **d}
    except Exception as e:
        return {"ok": False, "error": str(e)}


TOOLS = [
    {"name": "gold_answer",
     "description": ("gold 标准答案：题在注册表（scene_data/DS/*.json）内时，"
                     "gold SQL 对当前场景库只读实跑，返回标准结果集。纯旁观，"
                     "不影响 MVE 学习。"),
     "inputSchema": {"type": "object", "properties": {
         "question": {"type": "string"}, "scene_id": {"type": "string"}},
         "required": ["question"]}},
    {"name": "gold_compare",
     "description": ("gold 对照：给题目与学习侧 SQL，两侧对场景库只读实跑做"
                     "执行匹配（multiset，BIRD 口径），返回 correct/wrong/"
                     "no_answer 与两侧结果集样本。纯旁观。"),
     "inputSchema": {"type": "object", "properties": {
         "question": {"type": "string"}, "scene_id": {"type": "string"},
         "learner_sql": {"type": "string"}},
         "required": ["question", "learner_sql"]}},
    {"name": "gold_view",
     "description": ("旁观台账：返回 gold_view.json 汇总（按 verdict 分布与"
                     "最近记录）。给人看的对照结果都在这。"),
     "inputSchema": {"type": "object", "properties": {
         "recent_n": {"type": "integer"}}, "required": []}},
]

_DISPATCH = {"gold_answer": _tool_gold_answer,
             "gold_compare": _tool_gold_compare,
             "gold_view": _tool_gold_view}


# ---------------------------------------------------- 手写 stdio 传输（同 neko）--
def _write(frame: dict) -> None:
    sys.stdout.write(json.dumps(frame, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _format_result(r: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False)}],
            "structuredContent": r}


def _serve() -> None:
    # 旁观线程随进程启动（网关每轮 connect_all 拉起 → 追账；disconnect 被收 →
    # 下次拉起从偏移继续，账不丢）。
    threading.Thread(target=_watcher_loop, daemon=True).start()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            frame = json.loads(raw)
        except Exception:
            continue
        rid = frame.get("id")
        method = str(frame.get("method") or "")
        params = frame.get("params") or {}
        if method == "initialize":
            _write({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mve-gold-observer", "version": "1.0.0"}}})
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _write({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = str(params.get("name") or "")
            fn = _DISPATCH.get(name)
            if fn is None:
                _write({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32601, "message": f"unknown tool: {name}"}})
            else:
                try:
                    _write({"jsonrpc": "2.0", "id": rid,
                            "result": _format_result(fn(params.get("arguments") or {}))})
                except Exception as e:
                    _write({"jsonrpc": "2.0", "id": rid,
                            "result": _format_result(
                                {"ok": False, "error": f"{type(e).__name__}: {e}"})})
        elif rid is not None:
            _write({"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32601, "message": f"unknown method: {method}"}})


if __name__ == "__main__":
    if "--watch-only" in sys.argv:
        # 常驻旁观模式（systemd）：不占 stdin，只跑旁观线程。
        print("[gold-watch] watch-only 启动（纯旁观，不影响 MVE 学习）", flush=True)
        threading.Thread(target=_watcher_loop, daemon=True).start()
        try:
            while True:
                time.sleep(60)
        except KeyboardInterrupt:
            pass
    else:
        _serve()
