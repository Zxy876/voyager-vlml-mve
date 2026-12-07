"""人工挂起（协作式取消）—— 让「停」接在既有断点续学上，不另造断点。

为什么是协作式而不是 kill：
    学习循环的断点 = `maieutic_scaffold.save_progress` 落盘的 `learned` 维度集
    （每闭合一条维度就并集写一次，`maieutic_scaffold.py:1495`；续学时
    `learn_orchestrate.py:4729` 的 `_did in _prog` 直接跳过）。也就是说
    「停」只需要**在安全点退出**，已闭合的那部分自然成了下次的起点。
    反过来，直接在 LLM await 里杀线程/杀进程，正在闭合的那条维度既没写进
    progress、也没落技能 —— 杀掉的是证据，不是时间。

所以这里只有一张登记表：面板置位 → 学习循环在轮次/维度边界自查 → 填
`status="paused"` 返回 → `start_learning` 的 finally 清位并收服务。

key 用「本次投放的 req_id」：同一会话可以投很多道题，按会话停会把别的题
一起停掉；req_id 一次投放一个，语义正好是「这一轮学习」。

不 import 任何 MVE 模块（面板线程、学习线程、子进程都能用同一份）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

_LOCK = threading.Lock()
# key -> {"key","scene","question","started","cancel_at","why",
#         "stage","learned","paused_at"}
_FLAGS: dict[str, dict[str, Any]] = {}


def begin(key: str, *, scene: str = "", question: str = "") -> dict[str, Any]:
    """登记一次学习开始（同 key 重入则刷新 question，不重置 started）。"""
    k = str(key or "").strip()
    if not k:
        return {}
    with _LOCK:
        rec = _FLAGS.get(k)
        if rec is None:
            rec = {"key": k, "scene": str(scene or ""),
                   "question": str(question or ""), "started": time.time(),
                   "cancel_at": 0.0, "why": "", "stage": "",
                   "learned": 0, "paused_at": 0.0}
            _FLAGS[k] = rec
        else:
            rec["scene"] = str(scene or rec.get("scene") or "")
            rec["question"] = str(question or rec.get("question") or "")
            # ⚠️ 这里**不能**清 cancel_at：`start_learning` 进来必调 begin，
            # 一清就把「先置位再开跑」的停吃掉了（实测整轮跑完才退出）。
            # 续学的清位靠上一轮 `finish` 已经把记录删掉 —— begin 届时是
            # 新建一条干净记录，不需要在复用分支里重置。
        return dict(rec)


def request(key: str, why: str = "") -> dict[str, Any]:
    """置位：请求挂起。重复请求是幂等的（保留第一次的时间与理由）。"""
    k = str(key or "").strip()
    if not k:
        return {"ok": False, "why": "没有 key"}
    with _LOCK:
        rec = _FLAGS.get(k)
        if rec is None:
            return {"ok": False, "why": "这个 key 不在学习列表中（可能已经结束）"}
        if not rec.get("cancel_at"):
            rec["cancel_at"] = time.time()
            rec["why"] = str(why or "人工挂起")[:200]
        return {"ok": True, **dict(rec)}


def is_cancelled(key: str) -> bool:
    k = str(key or "").strip()
    if not k:
        return False
    with _LOCK:
        rec = _FLAGS.get(k)
        return bool(rec and rec.get("cancel_at"))


def note(key: str, *, stage: str = "", learned: int | None = None) -> None:
    """学习侧回填**当前阶段**（「在学 · phase1 轮次之间」）。

    ⚠️ `learned` 只是留档，**不要拿它做面板指标**（2026-11-25 用户：「每轮的
    闭合数量都会变化，这个不该做」）—— 闭合到哪一步由 progress 的 dimensions
    表达，面板只显示在学/挂起中 + 耗时 + 阶段。
    """
    k = str(key or "").strip()
    if not k:
        return
    with _LOCK:
        rec = _FLAGS.get(k)
        if rec is None:
            return
        if stage:
            rec["stage"] = str(stage)[:60]
        if learned is not None:
            rec["learned"] = int(learned)
        if rec.get("cancel_at"):
            rec["paused_at"] = time.time()


def finish(key: str) -> None:
    """学习结束（跑完 / 异常 / 挂起都走）—— 从登记表移除。

    `paused_at` 已经落在返回值与 exercise_meta 里，这里不必留档。
    """
    k = str(key or "").strip()
    if not k:
        return
    with _LOCK:
        _FLAGS.pop(k, None)


def get(key: str) -> dict[str, Any]:
    k = str(key or "").strip()
    with _LOCK:
        rec = _FLAGS.get(k)
        return dict(rec) if rec else {}


def list_all(scene: str = "") -> list[dict[str, Any]]:
    """正在跑的学习（可按场景过滤）。cancelled=True 表示「已受理，待落盘」。"""
    sid = str(scene or "").strip()
    with _LOCK:
        out = []
        for rec in _FLAGS.values():
            if sid and str(rec.get("scene") or "") != sid:
                continue
            d = dict(rec)
            d["cancelled"] = bool(rec.get("cancel_at"))
            d["elapsed"] = round(time.time() - float(rec.get("started") or 0), 1)
            out.append(d)
    return sorted(out, key=lambda x: x.get("started") or 0)
