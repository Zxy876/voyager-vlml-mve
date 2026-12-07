#!/usr/bin/env python3
"""场景学习循环：**只学当前场景自己的任务**（被 pilot 在非 VLML 场景下拉起）。

用户 2026-10-19 的设计原话：

    【人导入意图】「现在最前沿的世界模型是什么」→ 未命中、取到真空、写入图谱
    → 驾驶舱 ▶ 启动 Voyager【学习】= 开始拆分 **B 场景、B 图谱的任务**，
    并且规划课程 → 用编排（从猫娘搬来的 MCP、插件、联网能力）去达到任务
    （成功依据是取没取到内容）→ 人再次导入 → 命中、给出答案、掌握度变化。

为什么需要这个文件：驾驶舱原来的 `learn` 单元跑的是 `learn.py`（VLML 课程，
vlml_grain_* 那套）—— 在 Scene B 下点「跑学习单元」，跑的却是 VLML 的题，
这正是用户截图问的「为什么在场景 b 下会跑 VLML 的学习」。

所以本文件就是**非 VLML 场景的学习单元**：
  · 任务来源 = 这个场景**自己**的账：coach_log 里本场景没答出来（fetched_empty /
    failed）的导入问题 + 待审区条目；已答出（written）的不重学（同「不再重复出题」）。
  · 执行 = `learn_orchestrate.start_learning(question, scene)`：拆分 B 图谱任务 →
    补缺口 → 本机/联网原语取数（成功判据 = 取没取到内容）→ 入库 → 结晶。
  · 场景显式传参，**不跟「当前场景」漂**（后台线程/子进程里人可能切了场景）。

用法（pilot 拉起）：python mve/scene_learn.py --scene B --units 4
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
for p in (str(HERE), str(REPO)):
    if p not in sys.path:
        sys.path.insert(0, p)

COACH_LOG = HERE / "coach_log.jsonl"
PILOT_STATE = HERE / "pilot_state.json"

# 模块级导入：_run_one 是模块级函数，必须能直接取到 learn_orchestrate。
# 原来它写在 main() 局部 → 模块级作用域里没有这个名字 →
#   NameError: name 'learn_orchestrate' is not defined
# 于是 start_learning 一行都没跑，学习主循环（拆分/补缺口/MCP/取数/入库）全空转。
# learn_orchestrate 不反向 import scene_learn（已 grep 确认只在注释里出现），
# 放到顶层没有循环导入风险。
import learn_orchestrate  # noqa: E402
import graph_books  # noqa: E402  （自由学选题：将做 → 书单；不反向 import 本文件）


def _asked_to_stop() -> bool:
    """与驾驶舱共用一个停止信号：点「■ 停止」后跑完当前这一单元才退。"""
    try:
        return bool(json.loads(PILOT_STATE.read_text(encoding="utf-8")
                               ).get("stop_requested"))
    except Exception:
        return False


def _log(text: str) -> None:
    print(text, flush=True)


def scene_questions(scene_id: str) -> list[dict[str, Any]]:
    """这个场景**自己**的学习任务清单（去重、新→旧）。

    · 没答出来的（fetched_empty / failed）→ 要学；
    · 已经答出来的（written）→ 不重学（同「不再重复出题」）；
    · 待审区条目（人导入了但还没建到活图谱的）也排进来。

    ⚠️ 「答出来过」看**最近一次**的判读，不是「历史上曾经答出来过」。
    实测（2026-10-19 服务器）：同一句先被联网答出来（written），
    之后关掉联网能力再导入 → fetched_empty（真空、需外部数据源）。
    旧写法因为历史上那条 written 就把它永久判「已掌握」，
    驾驶舱于是显示「待学任务 0 个」—— 明明刚刚才答不出来。
    当前答不出来 = 要学；历史上答出来过不能抵消这一点。
    """
    latest: dict[str, str] = {}
    latest_scope: dict[str, str] = {}
    latest_db: dict[str, bool | None] = {}
    todo: list[str] = []
    try:
        if COACH_LOG.exists():
            rows = [json.loads(l) for l in
                    COACH_LOG.read_text(encoding="utf-8").splitlines()
                    if l.strip()]
        else:
            rows = []
    except Exception:
        rows = []
    for r in rows:                                   # 旧→新扫一遍：留最后一次判读
        if str(r.get("root_scene") or "") != scene_id:
            continue
        if str(r.get("mode") or "") != "voyager_consume":
            continue
        q = str(r.get("question") or "").strip()
        if not q:
            continue
        latest[q] = str(r.get("judgment_result") or "")   # 后写的覆盖先写的
        # 这条题**规划里有没有 db 路**（None = 老记录，没有 plan_routes 字段）。
        # 学习侧的学习单元 = 环境里的一次 rollout；规划没排 db 路 = 这题不需要
        # 环境（联网题 / 概念题 / 聊天），排进待学只会让驾驶舱反复拆库内维度、
        # 白烧轮次（实测 b2a70f4：外部对比题硬拆 5 个库内维度、learned 空；
        # 那时还会轮次攒到 given_up —— 2026-10-29 起 given_up 只作观测、不跳过）。
        # 同一把尺子：规划决定走不走环境（_use_env），
        # 也就决定学不学。老记录保持旧行为（宁可学，不静默丢）。
        _pr = r.get("plan_routes")
        latest_db[q] = (bool((_pr or {}).get("db"))
                        if isinstance(_pr, dict) and _pr else None)
        latest_scope[q] = str(r.get("scope_line") or "")
    # ⚠️ **不能**拿 coach_log 的 judgment_result=="written" 当"课程已完成"。
    # 那是**消费侧**的判读（人问一句、当场答出来），原版里对应的是"这次答复成功"，
    # 不是 curriculum 的两本账。原版课程账只由 curriculum 自己记
    # （completed_tasks / failed_tasks，curriculum.py:330-365）。
    # 2026-10-19 实测踩过：Scene D 导入「什么是阿斯伯格（孤独症）」→ 消费层
    # 用模型记忆写了段 RESULT={"answer": …} 就判 written → 这句话立刻被踢出
    # 待学队列 → 队列空 → 自动课程围着空目录编出 room_data.txt，用户看到的
    # 就是「课程完全没按我导入的问题来」。
    # 现在课程完成只认下面这本账（学习链路自己落盘的 learned/partial），
    # 与消费侧判读解耦 —— 这就是原版「课程账 vs 执行结果」的分工。
    learned_done: set[str] = set()
    try:
        import run_log as _rl
        for l in _rl.load_all():
            if str(l.get("mode")) != "scene_learn":
                continue
            if str(l.get("scene") or "A") != scene_id:
                continue
            if str(l.get("learn_status") or "") in ("learned", "partial"):
                learned_done.add(str(l.get("question") or "").strip())
    except Exception:
        pass
    for r in reversed(rows):                         # 新→旧排任务
        if str(r.get("root_scene") or "") != scene_id:
            continue
        if str(r.get("mode") or "") != "voyager_consume":
            continue
        q = str(r.get("question") or "").strip()
        if latest_db.get(q) is False:
            continue             # 规划里没 db 路：不排学习（见上，含待审区）
        if q and q not in learned_done and q not in todo:
            todo.append(q)
    # 待审区（人导入了、还没解出来的另一本账）
    # ⚠️ 同一把尺子也管这里：待审区的题若已判过「规划里没有 db 路」，同样
    # 不排 —— 否则上一段的过滤被这一段的补录洗掉（服务器实测：三句外部题
    # 就是从这里被加回待学队列的）。
    try:
        import routing
        for item in routing.pending_for_scene(scene_id) or []:
            q = str((item or {}).get("question") or "").strip()
            if latest_db.get(q) is False:
                continue
            if q and q not in learned_done and q not in todo:
                todo.append(q)
    except Exception:
        pass
    # 2026-11-18：图谱「将做」排头已删 —— 材料入口只剩背包，没有"将做清单"
    # 这种预设队列（原版 curriculum 也只有 completed/failed 两本账）。
    return [{"question": q} for q in todo]


def _log_learning_detail(r: dict[str, Any]) -> None:
    """把一轮学习的「拆解 / 暴露能力 / 取数 / 入库」打到日志 —— 面板运行日志
    才看得见学习主循环（用户 2026-10-19：原来只打 status，看不到课程规划/
    任务拆解/用了什么能力）。失败也照打，方便定位。"""
    if not isinstance(r, dict):
        return
    plan = r.get("plan") or {}
    subs = plan.get("subtasks") or plan.get("subgoals") or []
    if subs:
        needs = [str(s.get("need") or s.get("goal") or "") for s in subs]
        _log("  · 拆解子目标(" + str(len(needs)) + ")：" +
             "；".join(n[:42] for n in needs if n))
    exposed = r.get("exposed") or {}
    if exposed.get("exposed"):
        _log("  · 暴露的远端/MCP·猫娘能力：" +
             "，".join(str(x) for x in exposed["exposed"][:12]))
    elif exposed.get("connected"):
        _log("  · 已连 MCP server：" +
             "，".join(str(c.get("server")) for c in exposed["connected"]))
    elif exposed.get("reason"):
        _log("  · MCP：" + str(exposed["reason"])[:80])
    execu = r.get("execution") or {}
    if execu:
        _log(f"  · 取数：calls={execu.get('calls')} 真取到={execu.get('real_calls')} "
             f"行数={execu.get('rows')} ok={execu.get('ok')} "
             f"证据={execu.get('evidence') or 'unknown'}"
             + ("（知识型：无数据源，成败交 critic 判）"
                if execu.get("evidence") == "knowledge" else ""))
        sql = str(execu.get("sql") or "")
        if sql:
            _log("  · 脚本/SQL(head)：" + sql[:160].replace("\n", " "))
    absorbed = r.get("absorbed") or {}
    if absorbed:
        _log(f"  · 入库：topic={absorbed.get('topic_id')} 掌握={absorbed.get('mastered')} "
             f"动作={absorbed.get('skill_action')}")
    ms = r.get("milestone") or {}
    if ms.get("topic_id"):
        _log("  · 里程碑解锁：" + ("是" if ms.get("unlocked") else "否") +
             f"（{ms.get('topic_id')}）")
    cry = r.get("crystallized") or {}
    if isinstance(cry, dict) and cry.get("ok"):
        _log("  · 技能结晶：" + str(cry.get("entry") or cry.get("name") or "ok"))
    # 闭合点只有两个（用户 2026-11-12 口径）：Phase1 spec 冻结、Phase2
    # finalCode 交付。维度条数是动态的，不再数「几维闭合」。
    _so = r.get("spec_outcome") or {}
    if _so:
        _log("  · Phase1 spec：" + ("已冻结" if _so.get("phase1_passed")
                                    else "未冻结")
             + "｜Phase2 finalCode：" + ("已交" if _so.get("phase2_submitted")
                                        else "未交"))
    _dres = r.get("dimension_results")
    if _dres:  # 仅 MVE_P1_WHOLE=0 的逐维回退路径
        _ok = _dres.get("learned") or []
        _bad = _dres.get("failed") or []
        _log(f"  · 维度子任务：{len(_ok)}/{_dres.get('total')} 个答到"
             + (f"（未闭合：{'，'.join(str(f.get('id') or '') for f in _bad)}）"
                if _bad else "（全部闭合）"))
    ms = r.get("milestone_scaffold") or {}
    if ms:
        _name = str(ms.get("name") or "")
        _log(f"  · 里程碑：{_name}（{ms.get('closed')}/{ms.get('total')} 闭合）"
             + ("✅ 达成" if ms.get("achieved")
                else f"未达成（还差：{'，'.join(ms.get('missing') or []) or '？'}）"))
        # 重试多轮仍不闭合的维度：**只作观测**（2026-10-29 按原版 inference 改：
        # 子目标失败不跳过，下一轮还是它，止损只有外层 max_iterations）。
        _gu = ms.get("given_up") or []
        if _gu:
            try:
                import maieutic_scaffold as _msc
                _n_gu = int(getattr(_msc, "GIVE_UP_AFTER_ROUNDS", 3))
            except Exception:
                _n_gu = 3
            _log(f"  · 顽固维度 {len(_gu)} 条（已重试 ≥{_n_gu}"
                 f" 轮仍未闭合，按原版语义继续重试、不跳过）："
                 + "，".join(str(x) for x in _gu))
    sk = r.get("skills") or {}
    if sk:
        _add = sk.get("added") or []
        _skip = sk.get("skipped") or []
        _log(f"  · 技能入库：{len(_add)} 条"
             + (f"（{', '.join(str(a.get('dim')) for a in _add)}）" if _add else "")
             + (f"；跳过 {len(_skip)} 条（没调取数动作，不是配方）" if _skip else "")
             + (f" · {sk['error']}" if sk.get("error") else ""))
    gate = (r.get("critic") or {}).get("gate") or {}
    if isinstance(gate, dict) and (gate.get("addressed") or gate.get("open")):
        _open = gate.get("open") or []
        _log(f"  · 闸门：闭合 {len(gate.get('addressed') or [])} 条"
             f" / 未闭合 {len(_open)} 条"
             + ("（未闭合 = 这轮不算完成，维度 id 留在进度里下轮补）"
                if _open else "（闭合 → 判完成）"))


# ── 种子闭合验收（2026-11-19 用户口径）───────────────────────────────
# 「在第一个人导入的种子 progress 闭合后，agent 的所有产出物经过 chat，
#  chat 判定这段对话属不属于 phase 产物；判定成功才分配可推进性；
#  推不动了就同构原 voyager 重试人导入的种子（mc 任务）。」
#
# 为什么读账本而不是再调一次 chat：原版 chat 卡 phase==2（route.ts:37-42 /
# phase2_chat.py:185-188），种子闭合时 phase 已到 3/4，再调必被 409 拒。
# 而账本（opusExchanges）里已经记着种子那几轮「产出物经过 chat」的结果 ——
# mode 是 chat 判的（schema 强制二值），r_site 是它的游程读数。
# 所以这次验收 **0 次新增 LLM 调用**。
SEED_RETRY_MAX = 4          # 原版 action_agent_task_max_retries（voyager.py:30）


def _seed_verdict_on_close(scene: str, question: str, cur,
                           max_retries: int) -> str:
    """种子 progress 闭合后的验收：chat 判「这段产出属不属于 phase 产物」。

    返回 "passable" / "no_sample" / "stuck_final"。
    推不动 → 原地重做种子，封顶 SEED_RETRY_MAX 次（原版 rollout 语义）。
    """
    import curriculum_auto as _ca
    q = str(question or "")

    # 种子 = 人给的第 0 题（原版 manual 的 input，curriculum.py:322-330）。
    # 第一次闭合时若种子账还空（人导入未经出题闸门的旧路径），补记一次。
    if not str(getattr(cur, "seed_task", "") or ""):
        cur.seed_task = q
        cur._save()

    def _judge():
        try:
            n = len(cur.chat_exchanges() or [])
        except Exception:
            n = 0
        try:
            r = int(cur.r_site)
        except Exception:
            r = 0
        if n <= 0:
            return "no_sample", r, n      # 一次过、没问过 chat → 无从判定
        if r >= _ca.CHAT_PASS_K:
            return "passable", r, n
        return "stuck", r, n

    verdict, r, n = _judge()
    _log(f"[场景学习] 种子闭合验收 → chat 样本 {n} 条 / r_site={r}"
         f"（阈值 {_ca.CHAT_PASS_K}）→ {verdict}")
    if verdict != "stuck":
        cur.seed_verdict = verdict
        cur._save()
        return verdict

    # 推不动：原地重做（原版 rollout 封顶 4 次；是重做同一条，不是换题 ——
    # inference 的 while progress < len(sub_goals) 里失败不推进 progress，
    # 下一轮拿到的还是这一条）
    prev_n = n
    while int(getattr(cur, "seed_retry_streak", 0) or 0) < SEED_RETRY_MAX:
        cur.seed_retry_streak = int(getattr(cur, "seed_retry_streak", 0) or 0) + 1
        cur._save()
        _log(f"[场景学习] 种子没在推进产物（r_site={r} < {_ca.CHAT_PASS_K}）"
             f" → 重做第 {cur.seed_retry_streak}/{SEED_RETRY_MAX} 次"
             "（原版 rollout 原地重试）")
        try:
            _run_one(q, scene, max_retries=max_retries,
                     critique="上一轮对话没有推进承诺（chat 判定在换落点）；"
                              "重做时先把承诺重新落实成可验证的行为",
                     milestone_retry=True)
        except Exception as e:
            _log(f"[场景学习] 种子重做异常：{type(e).__name__}: {e}")
            break
        verdict, r, n = _judge()
        if n <= prev_n:
            _log("[场景学习] 重做后没有新的 chat 样本 → 停止重试"
                 "（无从判定就不烧，也不误判）")
            cur.seed_verdict = "no_sample"
            cur._save()
            return "no_sample"
        prev_n = n
        if verdict == "passable":
            _log(f"[场景学习] 种子重做后 chat 判定可推进（r_site={r}）→ 验收通过")
            cur.seed_verdict = "passable"
            cur._save()
            return "passable"

    cur.seed_verdict = "stuck_final"
    cur._save()
    _log(f"[场景学习] ★ 停机信号：种子重做 {cur.seed_retry_streak} 次后 chat 仍判"
         f"「没有推进 phase 产物」（r_site={r}，阈值 {_ca.CHAT_PASS_K}）"
         "—— 交人回看分段 session；循环按原版继续（不硬停）。")
    return "stuck_final"


def _light_up_milestone(scene: str, question: str, db_path: str,
                        max_retries: int) -> bool:
    """phase-3（天授 test/watch 同构）：里程碑前置维度全闭合后，**重试里程碑本身**
    （重跑合成题、组合已学原子技能）直至取到真数为止（用户 2026-10-25：
    「完成前置任务后重试里程碑直至里程碑任务成功为止」）。

    2026-10-31 改口径（按原版逐行核对后的结论）：**原版没有"整题总验收"这一层**，
    `inference()` 的任务完成 = 最后一条子目标 rollout 成功
    （voyager.py:417 `while progress < len(sub_goals)`，progress = len(completed_tasks)，
    curriculum.py:133-135）——「子目标全闭合但任务不亮」这个状态在原版不存在。
    原版对「做不出的任务」也**从不原地无限重试**：单次 rollout 封顶
    `action_agent_task_max_retries=4`（voyager.py:30,277-280），没成就
    `update_exploration_progress` 记 failed + 打印 "Skipping to next task."
    （curriculum.py:340-344）→ 下一轮 propose **换题**。inference 的「失败不跳过」
    是子目标层、人在场看着的 eval 语义 —— 抄进训练循环等于自造死循环
    （实测：3/3 闭合但整题执行 KeyError: 0 → no_data → 26 轮同一题）。

    现在的处置：
      · 取到真数（成功）→ mark_milestone_achieved 点亮节点，返回 True；
      · 连续 MAX_RETRY_STREAK 次没取到 → 按原版记 failed（note_milestone_round
        挂冷却）→ 调用方本轮换题做自由出题，冷却清零后**回来再攻**（不判死：
        原版 failed 的任务也还在账上，前置能力长出来后还会被 propose 到）。
      · 维度已闭合的成果保留（原版 clean_up_tasks 从不清 completed）。
    """
    # 单任务重试上限 = 原版 `action_agent_task_max_retries`（voyager.py:30）。
    MAX_RETRY_STREAK = 4
    fetched = False
    # 跨轮评语缓存（2026-10-26）：原版 inference 的重试发生在**同一个 agent
    # 会话**里，critic 反馈天然可见；MVE 每轮重试是冷启动 —— 不把上一轮的
    # 失败评语带进去，LLM 会用同样的输入重复同样的错误（实测：组合层把
    # 题面词「工资」写进 SQL 被守卫拒 → 整轮 no_data → 10s 后原样重试）。
    _prev = getattr(_light_up_milestone, "_last_crit", "") or ""
    try:
        if _asked_to_stop():
            _log("[场景学习] 收到停止信号，跳过本轮里程碑重试（已学的维度保持）。")
            return False
        t0 = time.time()
        info = _run_one(question, scene, max_retries=max_retries,
                        critique=_prev, milestone_retry=True)
        r0 = info.get("result", {}) or {}
        # 「真取到」口径（2026-10-26 修）：real_calls/rows 挂在 r0["execution"]
        # 嵌套层（learn_orchestrate out["execution"]），顶层键不存在 —— 只读
        # 顶层会永远 fetched=False，哪怕本体 rollout 真取了 4 次数（实测：
        # calls=4 真取到=4 证据=data 却判"未取到真数"，死活不点亮）。
        _exec0 = r0.get("execution") or {}
        # 助产士同构（2026-11-16）：闭合标准 = 缺口序列闭合；「真取到数」只是
        # **有外部材料的场景**（grounded=True）的验真手段。推导场景（无外部
        # 材料）重跑成功 = 代码真算过一遍，本身就是验真 —— 之前这里无条件
        # 要求 real_calls/rows，P 的里程碑全闭合后永远“未取到真数”，4 次重试
        # 挂冷却，永远点不亮（用户 2026-11-16「我们要和助产士同构」）。
        _g_light = True
        try:
            import scene_profile as _sp_l
            _g_light = bool(_sp_l.grounded(scene))
        except Exception:
            _g_light = True
        fetched = ((bool(r0.get("real_calls")) or bool(_exec0.get("real_calls"))
                    or (int(r0.get("rows") or 0) > 0)
                    or (int(_exec0.get("rows") or 0) > 0))
                   or (bool(info.get("success")) and not _g_light))
        _log(f"[场景学习] 里程碑重试 → status={r0.get('status')}"
             f"（{time.time() - t0:.0f}s，真取到={fetched}）")
        _log_learning_detail(r0)
        # 失败评语 = critic 评语 + 复合技能组合失败原因（守卫/fan-out/执行
        # 拒因在这里），下一轮重试带进去 —— 重试才有修正的信息，不是原样重摇。
        _parts = [str(((r0.get("critic") or {}).get("critique")) or "")]
        _mcomp = r0.get("milestone_skill") or {}
        if isinstance(_mcomp, dict) and _mcomp.get("skipped"):
            _parts.append("上轮里程碑复合技能组合失败："
                          + str(_mcomp["skipped"]))
        _light_up_milestone._last_crit = "；".join(p for p in _parts if p)[:600]
    except Exception as e:
        _log(f"[场景学习] 里程碑重试异常（按未成功处理，下轮继续）："
             f"{type(e).__name__}: {e}")
    if not fetched:
        # 失败计数（跨轮保留，成功清零）——封顶 = 原版单任务 4 步。到顶后按
        # 原版 `update_exploration_progress` 处置：记 failed + "Skipping to
        # next task."，挂冷却让驾驶舱先换题；不判死，冷却清零回来再攻。
        _streak = int(getattr(_light_up_milestone, "_fail_streak", 0)) + 1
        _light_up_milestone._fail_streak = _streak
        _log("[场景学习] 里程碑重试未取到真数 → 本轮不点亮、不解锁"
             f"（连续第 {_streak}/{MAX_RETRY_STREAK} 次）。")
        if _streak >= MAX_RETRY_STREAK:
            try:
                import maieutic_scaffold as _msf
                _rec = _msf.note_milestone_round(scene, question, new_closed=0)
                _cd = int(_rec.get("cooldown") or 0)
            except Exception:
                _rec, _cd = {}, 0
            _light_up_milestone._fail_streak = 0
            _log(f"[场景学习] Skipping to next task.（原版 learn()：单任务 "
                 f"{MAX_RETRY_STREAK} 次没成 → 记 failed → 换题）—— 先做 "
                 f"{_cd} 道自由出题再回来攻这个里程碑"
                 "（维度闭合的成果保留，不判死）。")
        return False
    try:
        import maieutic_scaffold as _ms
        _ms.mark_milestone_achieved(scene, question, fetched=True)
    except Exception as e:
        _log(f"[场景学习] 里程碑点亮写盘失败（按未成功处理，下轮继续）："
             f"{type(e).__name__}: {e}")
        return False
    _light_up_milestone._fail_streak = 0      # 成功清零失败计数
    # 2026-11-18：书单单元账（unit_of_proposed → record_solved）已删 ——
    # 材料入口只剩背包，进度不再按「书单单元」记，而是按会话装格
    # （curriculum_auto.recall_session，在 update_exploration_progress 里）。
    _log("[场景学习] 里程碑任务成功：重跑取到真数 → 节点点亮变实"
         "（组合复合技能入库由本轮 learn_orchestrate achieved 分支自动完成）。")
    return True


def _run_one(q: str, scene: str, *, context: str = "",
             max_retries: int = 1, critique: str = "",
             preset_dimension: dict | None = None,
             milestone_retry: bool = False,
             new_req: bool = False) -> dict[str, Any]:
    """一次外层 rollout（原版 voyager.py:298-301，默认**只跑 1 次**）。

    同构修正（2026-10-24）：原版每轮课程对每个任务只 rollout 一次
    （voyager.py:326-330），任务内部的动作级 4 次重试
    （action_agent_task_max_retries，voyager.py:30/:277-279）发生在**执行层
    solve 的 4 步迭代**里 —— 之前这里默认 4 × 内层 4 = 16 次执行，是原版没有
    的双层重试。默认改回 1；失败 → 进 failed 账换下一个任务
    （curriculum.py:330-345 "Skipping to next task"），人导入题由主循环
    沉底重试（那是 manual 语义，见下方主循环注释）。

    每次失败把 critic 的 critique 拼进下一次（:262-268 迭代提示）——
    本函数保留该机制，供 max_retries>1 的显式调用方使用。
    """
    _log(f"\n----- 场景学习 · Scene {scene} · {q} -----")
    critique = str(critique or "")   # 重试题带入上次的失败评语（迭代提示初值）
    info: dict[str, Any] = {"task": q, "success": False, "critique": "",
                            "attempts": 0, "result": {}}
    for i in range(max(1, int(max_retries))):
        t0 = time.time()
        try:
            r = asyncio.run(learn_orchestrate.start_learning(
                q, scene, critique=critique, judge=True, context=context,
                preset_dimension=preset_dimension,
                milestone_retry=milestone_retry, new_req=new_req))
        except Exception as e:
            r = {"status": "failed", "why": f"{type(e).__name__}: {e}"}
        status = str(r.get("status") or "")
        why = str(r.get("why") or "")
        _log(f"[场景学习] 第 {i + 1}/{max_retries} 次 → status={status}"
             f"（{time.time() - t0:.0f}s）"
             + (f" · {why[:160]}" if why else "")
             + (f" · 后端={((r.get('backend') or {}).get('kind'))}"
                if r.get("backend") else ""))
        _log_learning_detail(r)
        # 完成判定：learn_orchestrate 里已经调过 critic（judge=True，原版在
        # rollout 判、判过才入库）。这里只取结论；没判过（prepared/unreachable）
        # 才自己再判一次。
        c = r.get("critic") or {}
        if "success" in c:
            success, critique2 = bool(c.get("success")), str(c.get("critique") or "")
        else:
            try:
                import task_critic
                from reward import scene_has_env as _she
                success, critique2 = task_critic.check_task_success(
                    q, context, r, has_env=_she(scene), scene_id=scene)
            except Exception as e:
                success, critique2 = False, f"critic 失败：{type(e).__name__}: {e}"
        info.update(task=q, success=bool(success),
                    critique=str(critique2 or ""), attempts=i + 1, result=r)
        _log("  · critic 判完成：" + ("是" if success else "否")
             + (f" · 评语：{str(critique2)[:160]}"
                if (not success and critique2) else ""))
        if success:
            break
        critique = str(critique2 or why or "")
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene", required=True)
    ap.add_argument("--units", type=int, default=4,
                    help="每次从待学队列取多少个候选（兼容保留；原版每轮只学 1 个）。")
    ap.add_argument("--question", default="",
                    help="强制重学这一句（即使账上记过 written —— 用于把历史误记的"
                         "『成功』纠正回来）。先单独跑一次，再进入正常循环。")
    ap.add_argument("--curriculum", choices=["auto", "queue"], default="auto",
                    help="auto=原版 Voyager 行为（人导入的题优先，队列空了自动出题，"
                         "不停；默认）；queue=只学人导入的题，队列空就退。")
    ap.add_argument("--max-retries", type=int, default=1,
                    help="外层 rollout 次数，默认 1（原版 voyager.py:326-330 每轮"
                         "只 rollout 一次，判不过 → 进 failed 换下一个任务）；"
                         "单任务内部的 4 步迭代在执行层 solve 里"
                         "（对应原版 action_agent_task_max_retries=4，"
                         "voyager.py:30/:277-279），两层各管各的，不再相乘。")
    ap.add_argument("--max-iterations", type=int, default=160,
                    help="最多学多少个任务（原版 max_iterations=160）")
    args = ap.parse_args()
    scene = args.scene
    units = max(1, min(50, args.units))
    max_retries = max(1, min(10, args.max_retries))
    max_iter = max(1, int(args.max_iterations))
    forced = str(args.question).strip()

    import curriculum_auto
    # ⚠️ 必须递真 llm：CurriculumAgent 是 `if self._llm is not None` 才调模型，
    #    传 None 会**静默不出题**（2026-11-15 实测：点「▶ 启动 Voyager」在 P
    #    场景跑起来后队列一空就"提不出任务"退出，不是数据学完了，是没人给它
    #    一个能调的模型）。
    cur = curriculum_auto.agent_for(scene, llm=graph_books.default_llm)

    # 强制重学：先单独跑一次（纠正误记），再进入正常循环。
    if forced:
        _log(f"\n[场景学习] 强制重学这一句（纠正历史误记的 written）：{forced}")
        info = _run_one(forced, scene, max_retries=max_retries)
        cur.update_exploration_progress(info)

    # 同构原版 voyager.py:326 `while True`：每轮 propose_next_task → rollout →
    # update_exploration_progress（completed/failed 两本账）→ 下一轮。退出只有三种：
    # 人点「■ 停止」、达到 --max-iterations（原版 160）、课程提不出任务（数据源空/LLM 挂）。
    _log(f"\n[场景学习] Scene {scene} · 进入 Voyager 式循环"
         f"（原版 learn()：propose → rollout → 记账；已完成 {len(cur.completed_tasks)}"
         f" / 失败 {len(cur.failed_tasks)}；任务上限 {max_iter}，单任务重试 {max_retries}）"
         f" · {time.strftime('%Y-%m-%d %H:%M:%S')}")
    iteration = 0
    tried_this_run: set[str] = set()   # 单次启动内防死循环：同一题无论成败只重学一次
    while True:
        if _asked_to_stop():
            _log("\n[场景学习] 收到停止信号（人在驾驶舱点了停止），当前任务已结束，退出。")
            break
        if iteration >= max_iter:
            _log(f"[场景学习] 达到任务上限 {max_iter}（原版 max_iterations），退出。"
                 "已完成 " + str(len(cur.completed_tasks)) + "，失败 "
                 + str(len(cur.failed_tasks)) + "。")
            break
        # ⚠️ 里程碑维度优先（用户 2026-10-24）：场景有未完成里程碑时，选题源
        # 从「LLM 自由出题」改成「该里程碑的未闭合维度」，逐维度 solve→落技能
        # →全闭合解锁；全部完成后才降级回下面的自由出题。这样自动学习精准长
        # 在目标的前置阶梯上，不再散点（之前跑出「李娜出勤」「销售出勤」这类
        # 与目标「求出九月份总工资」完全无关的题，就是因为驾驶舱从没看过里程碑）。
        try:
            import maieutic_scaffold as _ms
            import scene_profile as _sp
            _tgt = _ms.current_target(scene)
            if _tgt:
                _dbp = str((_sp.profile(scene) or {}).get("db_path") or "")
                _unclosed = _ms.milestone_unclosed(scene, _tgt, db_path=_dbp)
                _cool = _ms.milestone_cooldown(scene, _tgt)
                if _unclosed and _cool > 0:
                    # 整题层节流（原版 learn() 语义，2026-10-31）：上一次整题
                    # rollout 0 闭合 = 这个 task 失败 → 下一轮**换题**，先做
                    # N 道自由出题把前置能力长出来再回来（不是把维度判死）。
                    _log(f"[场景学习] 里程碑「{_tgt[:36]}」上一轮整题 0 闭合"
                         f"（原版 learn()：失败进 failed_tasks、下一轮换题）；"
                         f"先做 {_cool} 道自由出题再回来重试"
                         f"（还剩 {len(_unclosed)} 条未闭合维度，不跳过）。")
                elif _unclosed:
                    _log(f"\n[场景学习] 当前里程碑「{_tgt[:42]}」有 {len(_unclosed)}"
                         f" 个未闭合维度 → 驾驶舱优先闭合它们"
                         f"（而不是自由出题）")
                    _before = set(_ms.load_progress(scene, _tgt))
                    # 2026-11-24：逐条选题，不再按骨架原序一次跑完 —— 每闭合/
                    # 失败一条就重选，判词一变下一条就变（原版 spec-examiner
                    # priorIterations 语义：不同回答走不同路径）。骨架仍冻结，
                    # 变的只是"这一轮先攻哪条"。
                    _tried_ids: set[str] = set()
                    _cap = max(1, len(_unclosed))
                    _guard = 0
                    while True:
                        if _asked_to_stop():
                            break
                        _pick = _ms.next_dimension(scene, _tgt,
                                                   unclosed=_unclosed,
                                                   db_path=_dbp,
                                                   exclude=_tried_ids)
                        if not _pick:
                            break
                        _d = _pick.get("dimension") or {}
                        _did = str(_d.get("id") or "")
                        if _did:
                            _tried_ids.add(_did)
                        _guard += 1
                        if _guard > _cap:
                            # 同一轮里同一条被反复选中 → 硬上限兜底，交回整题记账
                            _log("[场景学习] 维度选题达到本轮上限，交回整题记账")
                            break
                        _log(f"[场景学习] 选题依据：{_pick.get('why')}")
                        iteration += 1
                        tried_this_run.add(_tgt)
                        _log(f"\n----- 场景学习 · Scene {scene} · 里程碑维度："
                             f"{str(_d.get('question') or '')[:50]} -----")
                        t0 = time.time()
                        info = _run_one(_tgt, scene, max_retries=max_retries,
                                        preset_dimension=_d)
                        _r0 = info.get("result", {}) or {}
                        _log(f"[场景学习] 里程碑维度闭合 → status="
                             f"{_r0.get('status')}（{time.time() - t0:.0f}s）")
                        _log_learning_detail(_r0)
                        # 里程碑维度不进 cur.failed_tasks（那是自由课程的账）；
                        # 进度由 maieutic_scaffold.save_progress 记，断点续学认得。
                    # 整题层记账（原版 update_exploration_progress）：本轮有几条
                    # 新闭合 = 有没有进展。0 闭合 → 这次 rollout 算失败，挂
                    # cooldown、**不 continue**（下一轮换题）；否则继续攻剩下的。
                    _after = set(_ms.load_progress(scene, _tgt))
                    _new = len(_after - _before)
                    _rec = _ms.note_milestone_round(scene, _tgt, new_closed=_new)
                    _log(f"[场景学习] 整题记账：本轮新闭合 {_new} 条"
                         f"（累计轮次 {_rec.get('rounds')}、失败轮 "
                         f"{_rec.get('fail_rounds')}）"
                         + ("" if _new else
                            " → 按原版 learn() 记 failed，下一轮让 curriculum 出新题"))
                    # 维度闭合只是**前置任务完成**，里程碑本身要重跑取到真数才算
                    # 成功（用户 2026-10-25：「完成前置任务后重试里程碑直至里程碑
                    # 任务成功为止」）。重试统一走下方「全闭合」分支，这里不再
                    # 顺手点亮 —— 旧版「失败也点亮 + 降级自由出题」正是缺的
                    # 「直至成功为止」循环语义、假掌握就是从这漏出去的。
                    if _new:
                        continue
                # ---- 前置维度全闭合 → 重试里程碑本体（带单任务重试上限）----
                # 成功（重跑取到真数）才点亮解锁、清锚点降级自由出题；连败到
                # 原版单任务上限（4）→ 记 failed 挂冷却 → 先换题再回来
                # （原版 learn() 的 "Skipping to next task."，curriculum.py:340-344）。
                _lit = _ms.milestone_lit(scene, _tgt)
                if _lit.get("total_dims") == 0:
                    # 骨架拆不出维度 → 不构成里程碑（与 milestone_state「0 维度
                    # 不报达成」同口径），释放锚点降级自由出题，不空转重试。
                    _log(f"[场景学习] 里程碑「{_tgt[:42]}」骨架无维度（拆解失败/"
                         f"非数据题），释放锚点降级自由出题。")
                    _ms.clear_current_target(scene)
                elif _lit.get("exhausted") and not _lit.get("achieved"):
                    # ⚠️ 2026-10-29 按原版 inference 改：子目标失败**不跳过**。
                    # 这里原来判 failed + 「降级自由出题」，那是替原版发明的取舍
                    # （原版 `while progress < len(sub_goals)` 里失败不推进 progress，
                    # 下一轮照样拿同一条，止损只有外层 max_iterations）。而且它把
                    # 两件事混成一件：「这条维度不可达」和「前置能力还没长出来」
                    # （用户原话：「查 webdoc 可能是我们让它做的里程碑的前置能力」）。
                    # 前置会在反复重试里被技能库补上，判死等于掐断这条学习曲线。
                    # 现在只如实报「这条很顽固」（人看得见），**落在下方自由出题**，
                    # 下一轮 while 再回来看它 —— 不判死、也不原地空转。
                    # 正常走不到这里：`milestone_unclosed` 已不再排除顽固维度，
                    # 只要还 missing 就一定在 `_unclosed` 里被上面的维度循环接走；
                    # 真走到说明骨架与进度账对不上（读缓存失败之类），如实报 + 降级。
                    _gu = _lit.get("given_up") or []
                    _n_gu = getattr(_ms, "GIVE_UP_AFTER_ROUNDS", 3)
                    _log(f"[场景学习] 里程碑「{_tgt[:42]}」这些维度已重试 ≥{_n_gu}"
                         f" 轮仍未闭合（{'，'.join(str(x) for x in _gu) or '？'}）"
                         f" → 按原版 inference 语义继续重试（不跳过、不判死）；"
                         f"本轮先降到自由出题，下一轮回来再攻。")
                elif not _lit.get("achieved"):
                    # 冷却未清 → 原版 "Skipping to next task."：本轮先换题
                    # （自由出题，做完 tick 冷却），回来再重试里程碑。
                    # 不再 `continue` 原地重撞 —— 那是自造的死循环
                    # （2026-10-31 实测 26 轮同一题，KeyError: 0 每轮重犯）。
                    if _ms.milestone_cooldown(scene, _tgt) > 0:
                        _log(f"[场景学习] 里程碑「{_tgt[:42]}」在冷却中"
                             "（整题连败，原版 Skipping to next task.）"
                             "→ 本轮先自由出题，冷却清零再回来重试。")
                    else:
                        iteration += 1
                        if _light_up_milestone(scene, _tgt, _dbp, max_retries):
                            # 里程碑任务成功：点亮解锁 → 清锚点 → 本轮直接降级
                            # 自由出题，等下一次人导入立新锚点。
                            _ms.clear_current_target(scene)
                            # ★ 2026-11-18（用户拍板「第一个 123 已促成 → 自由学
                            #   可续上」）：里程碑重跑成功 = 原版 inference 的
                            #   「最后一条子目标 rollout 成功」—— progress =
                            #   len(completed_tasks)（curriculum.py:133-135）必须
                            #   记账。之前只点亮节点不进 curriculum 账，种子闸门
                            #   永远拦着自由学（实测 07:54 循环如实退出）。
                            try:
                                cur.update_exploration_progress(
                                    {"task": _tgt, "success": True,
                                     "critique": ""})
                            except Exception as _e:
                                _log("[场景学习] 里程碑入 completed 账失败："
                                     f"{_e.__class__.__name__}: {_e}")
                            # 轨迹账回写点亮（2026-11-18）：里程碑点亮是
                            # 事后事件，learn_trace 那行落盘时还不知道 ——
                            # 这里补 lit=True，轨迹页才能显示「已点亮」。
                            try:
                                import learn_trace as _lt2
                                _lt2.mark_lit(scene, _tgt)
                            except Exception:
                                pass
                            # ★ 2026-11-19：种子 progress 闭合 → 验收。
                            #   chat 判「这段产出属不属于 phase 产物」= 可推进性，
                            #   0 次新增调用（读 opusExchanges 账本，mode 是 chat
                            #   判的）。推不动 → 原地重做种子，封顶 4 次。
                            #   只在种子闭合这一次做：容量事件（背包满）不参与。
                            _seed_q = str(getattr(cur, "seed_task", "") or "")
                            if (not str(getattr(cur, "seed_verdict", "") or "")
                                    and (not _seed_q or _seed_q == str(_tgt))):
                                try:
                                    _seed_verdict_on_close(scene, _tgt, cur,
                                                           max_retries)
                                except Exception as _e:
                                    _log("[场景学习] 种子验收失败（不拦循环）："
                                         f"{_e.__class__.__name__}: {_e}")
                        # 未成功：不解锁；失败计数/换题由 _light_up_milestone
                        # 内部按原版处置（挂冷却），本轮落到下面的自由出题。
                # 成功或已点亮 → 落到下面的自由出题
        except Exception as e:
            _log(f"[场景学习] 里程碑锚点检查失败（降级回自由出题）："
                 f"{type(e).__name__}: {e}")
        # 队列 = 人导入的题（原版 manual 模式的对应物）。
        # ⚠️ 2026-10-24 机制修复：failed 的题**不再被永久屏蔽**——原版 failed
        #   账（curriculum.py:330-345 "Skipping to next task"）约束的是自动
        #   课程别原地打转；人导入的题是 manual 语义，人明确要它学会，失败
        #   过的下一轮要**沉底重试**（新鲜题优先），否则「导入→学→重试」
        #   闭环第 3 步永远走不通（实测工资题失败一次后就此消失）。
        #   单次启动内同一题只重学一次（tried_this_run），不无限打转。
        _qs = [t["question"] for t in scene_questions(scene)]
        fresh = [q for q in _qs
                 if q not in cur.completed_tasks and q not in cur.failed_tasks]
        retries = [q for q in _qs
                   if q in cur.failed_tasks and q not in cur.completed_tasks]
        queued = ([q for q in fresh if q not in tried_this_run]
                  + [q for q in retries if q not in tried_this_run])[:units]
        _is_new_task = False
        if not queued and args.curriculum != "queue":
            # 队列空了 → **自由学**：只剩一个入口（graph_books.next_task →
            # curriculum_auto.propose_for → 出题器）。2026-11-18 起没有
            # 「图谱将做」「书单当前单元」两条分支了：材料入口只剩背包。
            # 用户 2026-11-15 原话「我点这个按钮其实就是自由学呀，不用多做一个
            # 按钮」——所以这条口径就长在驾驶舱这条链上，不再另开入口。
            try:
                _nt = graph_books.next_task(scene,
                                            llm=graph_books.default_llm)
            except Exception as e:
                _nt = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if _nt.get("ok") and _nt.get("question"):
                # 来源必须显式标 auto：出题器给的是**系统题**，不能顶
                # 「人导入的种子」那个位（curriculum_auto 按这个字段判，
                # 见 `_SEED_ORIGINS`）。2026-11-18 前这里塞的是裸字符串，
                # 于是系统题在 progress==0 时冒充了第一个 123 的入口。
                queued = [{"question": str(_nt["question"]), "origin": "auto"}]
                # 自由学出的题是**新题**：让 learn_orchestrate 走 register
                # (force_new=True)，跳过「归题找回」—— 否则词面相近的两道
                # 数学题会共用一个 req，追问历史与 addressed 全串在一起
                # （2026-11-15 实测：「2/3 × 9/8」被归到「3 的 6 次方」）。
                _is_new_task = True
                _log(f"[场景学习] 自由学选题（{_nt.get('source')}；"
                     "系统题，不占种子位）"
                     + (f" · {_nt['unit']}" if _nt.get("unit") else "")
                     + f"：{queued[0].get('question', queued[0])[:70]}")
            else:
                queued = []
                _log("[场景学习] 自由学提不出题（"
                     + str(_nt.get("error") or "未知")
                     + "）—— 交给出题器再试一次。")
        elif not queued and args.curriculum == "queue":
            _log("[场景学习] 队列空了（queue 模式：只学人导入的题），退出。"
                 "要原版那种不停出题，用 --curriculum auto。")
            break
        try:
            task, context = cur.propose_next_task(
                queue=[t for t in queued], max_retries=5)
        except Exception as e:
            if "Max retries reached" in str(e):
                # 原版在这里也是 raise（curriculum.py:294-296）；它不是故障，是
                # "当前数据被学完了、模型提不出不重复的题"。日志要说人话。
                _log("[场景学习] 自动课程连续 5 次提不出可用的新题（"
                     + str(e) + "）—— 这个场景现有数据大概已经学完了"
                    f"（已完成 {len(cur.completed_tasks)} 条）。"
                    "放新数据 / 导入新问题 / 改写问题后再启动，不是故障。")
            else:
                _log(f"[场景学习] 课程规划失败：{type(e).__name__}: {e} —— 退出。")
            break
        if not task:
            # queue 里的题都被账本挡住（理论上不该发生）→ 落到自动出题。
            task, context = cur.propose_next_task(max_retries=5)
            if not task:
                _log("[场景学习] 课程提不出下一个任务"
                     + (f"：{context}" if context else
                        "（工作区没数据 / LLM 不可用 / 连续 5 次解析失败）")
                     + " —— 如实退出，不硬凑。")
                break
        # 2026-11-19 撤：这里原来有一段「存箱批 → 重跑种子」的判定消费块，
        # 已删除。原因：容量事件（背包满 33）与验收语义无关，且与「种子闭合处
        # 验收 + 封顶重试」形成两个触发点 —— 同一件事两条路，迟早互相踩。
        # 存箱现在只归档；种子验收归 _light_up_milestone。
        tried_this_run.add(task)
        # 重试题把上次的失败评语带回去当 critique 初值（原版把 critique 拼进
        # 下一次 rollout 的同一条通路）。
        retry_critique = ""
        if task in cur.failed_tasks:
            retry_critique = str(
                (getattr(cur, "_failed_why", {}) or {}).get(task) or "")[:300]
            if retry_critique:
                _log(f"[场景学习] 「{task[:36]}」上次失败过（沉底重试），"
                     f"带着上次的评语重学：{retry_critique[:120]}")
        iteration += 1
        # QA 攻略层（原版 voyager.py:419-424 的同构：rollout 前先
        # get_task_context(task)，qa_llm 出的 tips 拼进 context）。
        # 失败返回空串照常跑 —— 攻略层挂掉不能拦住学习。
        try:
            qa_ctx = cur.get_task_context(task)
        except Exception as e:
            qa_ctx = ""
            _log(f"[场景学习] QA 攻略层失败（照常继续）：{type(e).__name__}: {e}")
        if qa_ctx:
            _log("[场景学习] 攻略 tips 已注入 context（qa agent）：\n"
                 + qa_ctx[:400])
            context = "；".join(x for x in (context, qa_ctx) if x)
        info = _run_one(task, scene, context=context, max_retries=max_retries,
                        critique=retry_critique, new_req=_is_new_task)
        # 原版 curriculum.update_exploration_progress：成功进 completed、失败进 failed
        cur.update_exploration_progress(info)
        # 整题层节流：做完一道自由出题 → 里程碑的 cooldown 减一（原版「学完
        # 相邻任务再回来」）。到了 0，下一轮 while 才会重新进里程碑维度循环。
        try:
            import maieutic_scaffold as _msc
            _t2 = _msc.current_target(scene)
            if _t2 and _msc.milestone_cooldown(scene, _t2) > 0:
                _left = _msc.tick_milestone_cooldown(scene, _t2)
                _log(f"[场景学习] 自由出题完成一道 → 里程碑重试冷却 -1"
                     f"（还剩 {_left}）")
        except Exception:
            pass
        _log(f"[场景学习] 进度 {iteration}/{max_iter}：已完成 "
             f"{len(cur.completed_tasks)} / 失败 {len(cur.failed_tasks)}"
             + ("（失败→Skipping to next task）" if not info.get("success") else ""))
        # progress==0 游程兜底（2026-11-18 浅蔚口径）：原版 skip 无限次也不停
        # （curriculum.py:342-344 只换题），但类图灵测试的自由学需要「连续无
        # 进展就停、交人看分段 session」。口径：progress = len(completed_tasks)
        # （原版 :133-135）；种子结论判定未过也计入游程（同一提交点）。
        if cur.fail_streak >= curriculum_auto.FAIL_STREAK_STOP:
            _log(f"\n[场景学习] 连续 {cur.fail_streak} 轮无进展（progress==0 "
                 f"游程 ≥ {curriculum_auto.FAIL_STREAK_STOP}）—— 如实停，交人看"
                 "最近失败评语与分段 session。")
            break
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
