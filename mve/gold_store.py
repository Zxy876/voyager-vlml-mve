#!/usr/bin/env python3
"""gold 对照层（用户 2026-11-28 拍板：数据源有关 → gold）。

数据源有关的题（场景有 db、题在 gold 注册表里）：裁判的标准答案不再走
VLML0 独立取数，而是 **gold SQL 对场景库实跑** 的结果集；学习侧同样把
这一轮真跑的 SQL 结果集拿出来，与 gold 做执行匹配（multiset 相等，同
BIRD 官方 execution match 口径）。φ：correct=1 / wrong=0 / no_answer=⊥。

gold 注册表 = scene_data/DS/*.json（条目含 question + gold_sql；
white200.json 是第一份）。实跑引擎与 vlml_env.execute_custom_sql 的
sqlite 分支同源（只读 sqlite3 连同一个库文件），不是模拟。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
GOLD_DIRS = [HERE.parent / "scene_data" / "DS"]
_QUERY_TIMEOUT = 8.0

_reg: dict[str, dict[str, Any]] | None = None


def _norm(q: str) -> str:
    return " ".join(str(q or "").split()).strip().lower()


def _load() -> dict[str, dict[str, Any]]:
    global _reg
    if _reg is not None:
        return _reg
    reg: dict[str, dict[str, Any]] = {}
    for d in GOLD_DIRS:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, list):
                continue
            for it in data:
                if (isinstance(it, dict) and str(it.get("question") or "").strip()
                        and str(it.get("gold_sql") or "").strip()):
                    reg.setdefault(_norm(it["question"]), it)
    _reg = reg
    return reg


def for_question(scene_id: str, question: str) -> dict[str, Any] | None:
    """数据源有关判定：场景有 db 且题在注册表里。否则 None（不换，走原裁判）。"""
    q = _norm(question)
    if not q or q not in _load():
        return None
    try:
        import scene_profile as _sp
        prof = _sp.profile(str(scene_id or ""))
        db_path = str(prof.get("db_path") or "")
        if not db_path or not Path(db_path).exists():
            return None
    except Exception:
        return None
    return {**_load()[q], "_db_path": db_path}


def run_sql(db_path: str, sql: str, *, timeout: float = _QUERY_TIMEOUT,
            max_rows: int = 2000) -> tuple[list[list[str]] | None, str]:
    """只读实跑（sqlite URI ro，写语句天然被拒）。返回 (rows|None, err)。"""
    s = str(sql or "").strip()
    if not s:
        return None, "no_sql"
    if not s.lower().startswith(("select", "with")):
        return None, "not_a_query"
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.execute("PRAGMA query_only=ON")
        t0 = time.time()
        con.set_progress_handler(
            lambda: 1 if (time.time() - t0) > timeout else 0, 200000)
        try:
            cur = con.execute(s)
            rows = cur.fetchmany(max_rows)
            return _norm_rows(rows), ""
        finally:
            con.set_progress_handler(None, 0)
            con.close()
    except Exception as e:
        msg = str(e)
        return None, ("timeout>%.0fs" % timeout) if "interrupted" in msg.lower() else msg[:160]


def _norm_rows(rows: list[tuple]) -> list[list[str]]:
    out = []
    for r in rows:
        out.append(["" if v is None
                    else (f"{v:.6g}" if isinstance(v, float) else str(v))
                    for v in r])
    return out


def _rows_key(rows: list[list[str]]) -> list[list[str]]:
    """执行匹配：忽略行序与列名，multiset 对齐（BIRD 口径）。"""
    return sorted(r for r in rows)


_SQL_RE = re.compile(r"\b(SELECT|WITH)\b[^\"]{20,}?(?:;|\"|$)",
                     re.IGNORECASE | re.DOTALL)


def _candidate_sqls(result: dict[str, Any]) -> list[str]:
    """学习侧 SQL 候选：执行账 → 交付程序文本 → 技能配方条目。"""
    out: list[str] = []
    seen: set[str] = set()

    def _add(sql: str) -> None:
        s2 = str(sql or "").strip().rstrip(";")
        if s2 and s2 not in seen and s2.lower().startswith(("select", "with")):
            seen.add(s2)
            out.append(s2)

    execu = result.get("execution") or {}
    _add(str(execu.get("sql") or ""))
    # 交付程序（里程碑复合技能 / finalCode 全文）里的 SQL 字符串
    for _src in (str((result.get("milestone_skill") or {}).get("session_code") or ""),
                 str((result.get("phase2") or {}).get("final_code") or "")):
        if _src and not _src.isdigit():
            for m in _SQL_RE.finditer(_src):
                _add(m.group(0))
    # 技能配方条目（维度取证 SQL）
    for it in ((result.get("skills") or {}).get("added") or []):
        if isinstance(it, dict):
            for k in ("sql", "code", "rollout_sql", "session_code"):
                _add(str(it.get(k) or ""))
    try:
        import skill_store as _ss
        for it in ((result.get("skills") or {}).get("added") or []):
            key = str((it or {}).get("key") or "") if isinstance(it, dict) else ""
            if key:
                for sk in _ss.all_skills():
                    if str(sk.get("key") or "") == key:
                        _add(str((sk.get("blueprint") or {}).get("rollout_sql") or ""))
                        _add(str(sk.get("code") or ""))
    except Exception:
        pass
    # 长的在前（整题程序优先于片段）
    return sorted(out, key=len, reverse=True)


def judge(result: dict[str, Any], scene_id: str, question: str) -> None:
    """学习一轮收尾时调（learn_orchestrate._record）。就地写 result["gold"]，
    并把 gold 标准答案写进裁判缓存（面板「裁判 · 标准答案」来源=gold_sql）。"""
    try:
        g = for_question(scene_id, question)
        if not g:
            return
        db_path = g["_db_path"]
        gold_rows, gerr = run_sql(db_path, str(g.get("gold_sql") or ""))
        if gold_rows is None:
            verdict, score, why = "gold_error", None, f"gold 实跑失败：{gerr}"
        else:
            verdict, score, why = "no_answer", None, "学习侧没有可对照的结果集"
            n_ran = 0
            for cand in _candidate_sqls(result):
                lr, lerr = run_sql(db_path, cand)
                if lr is None:
                    continue
                n_ran += 1
                if _rows_key(lr) == _rows_key(gold_rows):
                    verdict, score = "correct", 1
                    why = "结果集与 gold 一致（执行匹配）"
                    break
                verdict, score = "wrong", 0
                why = (f"结果集与 gold 不一致（学习侧 {len(lr)} 行 / "
                       f"gold {len(gold_rows)} 行）")
            if verdict == "no_answer":
                why = f"学习侧 {n_ran} 个候选都没跑出结果集 / 没找到 SQL"

        result["gold"] = {
            "hit": True, "verdict": verdict, "score": score, "why": why,
            "gold_rows": gold_rows[:5] if gold_rows is not None else None,
            "gold_rows_n": len(gold_rows) if gold_rows is not None else 0,
            "learner_rows_n": int((result.get("gold") or {}).get("learner_sql_tried") or 0),
            "db_id": str(g.get("db_id") or ""),
            "difficulty": str(g.get("difficulty") or ""),
            "source": "gold_sql",
            "learner_sql_tried": n_ran,
        }
        _save_referee_fact(result, g, gold_rows, question)
        print(f"  · gold 对照：{verdict}"
              + (f"（{why[:90]}）" if why else ""), flush=True)
    except Exception as e:
        print(f"  · gold 对照挂了（不拦学习）：{type(e).__name__}: {e}", flush=True)


def _save_referee_fact(result: dict[str, Any], g: dict[str, Any],
                       gold_rows: list[list[str]] | None,
                       question: str) -> None:
    """标准答案进裁判 STORE（topic_id 对齐面板「裁判 · 标准答案」视图）。"""
    tid = str((result.get("absorbed") or {}).get("topic_id") or "")
    if not tid:
        return
    import vlml0_referee as _ref
    store = _ref._load_store()
    val = ""
    if gold_rows is not None:
        val = json.dumps(gold_rows[:5], ensure_ascii=False)
        if len(gold_rows) > 5:
            val += f" …共{len(gold_rows)}行"
    store[tid] = {
        "topic_id": tid,
        "spec_fingerprint": "",
        "facts": [{
            "subject": {"db": str(g.get("db_id") or "scene")},
            "dimension": "answer",
            "value": val or "(gold 实跑失败)",
            "base": str(len(gold_rows)) if gold_rows is not None else "",
            "source": {"tool": "gold_sql"},
        }],
        "narrative": f"gold 对照（{g.get('db_id')}·{g.get('difficulty')}）："
                     f"gold SQL 对场景库实跑的结果集。",
        "trajectory": ["gold_sql→场景库实跑"],
        "ok": gold_rows is not None,
        "error": "" if gold_rows is not None else "gold 实跑失败",
    }
    _ref._save_store(store)
