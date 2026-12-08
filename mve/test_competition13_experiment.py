#!/usr/bin/env python3
"""竞赛 13 实验编排回归：全程 mock，零联网、零真库、零 LLM 调用。

重点验证用户 2026-12-08 拍板的四条边界：
  · 白盒派发阶段答案快照里没有 gold_sql / gold_rows / verdict；
  · 异步批改只有 grade 阶段才碰 gold_sql，且判据是执行匹配；
  · 黑盒由脚本按轨迹行数发 stop_requested，保留 pilot_state 其余字段；
  · 跑测试默认关联网能力组。
"""
from __future__ import annotations

import json
from pathlib import Path

import competition13_experiment as ex


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------
class FakeActions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.restored = 0
        self.switches: dict[str, dict[str, bool]] = {}

    def restore_switches(self) -> dict:
        self.restored += 1
        return {}

    def set_switch(self, scene: str, group: str, enabled: bool) -> dict:
        self.calls.append((scene, group, bool(enabled)))
        self.switches.setdefault(scene, {})[group] = bool(enabled)
        return {"enabled": bool(enabled), "scene_id": scene, "group": group}

    def enabled_entries(self, scene: str) -> list[dict]:
        return [{"name": "query_sql"}, {"name": "list_files"}]


class FakeGold:
    """内存版 gold 注册表：只认注册的题面，SQL 结果用字符串表模拟。"""

    def __init__(self, gold_sql: str = "SELECT 1",
                 gold_rows: list[list[str]] | None = None) -> None:
        self.gold_sql = gold_sql
        self.gold_rows = gold_rows if gold_rows is not None else [["42"]]
        self.db = "/fake/bird60.sqlite"
        self.queries: list[str] = []
        self.fail_gold = False

    def for_question(self, scene: str, question: str) -> dict | None:
        if not question.startswith("known"):
            return None
        return {"question": question, "gold_sql": self.gold_sql,
                "db_id": "card_games", "difficulty": "moderate",
                "_db_path": self.db}

    def run_sql(self, db_path: str, sql: str) -> tuple[list[list[str]] | None, str]:
        self.queries.append(sql)
        if self.fail_gold and sql == self.gold_sql:
            return None, "no such table"
        if sql == self.gold_sql:
            return self.gold_rows, ""
        if "bad" in sql.lower():
            return None, "syntax error"
        if "other" in sql.lower():
            return [["99"]], ""
        return [["42"]], ""

    @staticmethod
    def _rows_key(rows: list[list[str]]) -> list[list[str]]:
        return sorted(rows)


class FakeProc:
    def __init__(self) -> None:
        self.waited = False
        self.killed = False
        self._poll = 0

    def poll(self):
        self._poll += 1
        return None

    def wait(self, timeout=None):
        self.waited = True
        return 0


# --------------------------------------------------------------------------
# 关联网
# --------------------------------------------------------------------------
def test_go_offline_closes_two_capability_groups():
    act = FakeActions()
    out = ex.go_offline("O", actions_mod=act)
    assert out["offline"] is True
    assert ("O", "MCP 远端工具", False) in act.calls
    assert ("O", "联网能力", False) in act.calls
    assert act.restored == 1
    assert "LLM API" in out["note"]


def test_allow_online_does_not_touch_switches():
    act = FakeActions()
    out = ex.go_offline("O", allow_online=True, actions_mod=act)
    assert out["offline"] is False
    assert act.calls == []


# --------------------------------------------------------------------------
# 白盒派发：学习侧零 gold
# --------------------------------------------------------------------------
def _whitebox_file(tmp_path: Path, n: int = 3) -> Path:
    p = tmp_path / "white200.json"
    p.write_text(json.dumps([
        {"qid": str(100 + i), "db_id": "card_games",
         "difficulty": "moderate", "question": f"known question {i}",
         "gold_sql": f"SELECT {i}", "gold_rows": "[['1']]"}
        for i in range(n)], ensure_ascii=False), encoding="utf-8")
    return p


def test_dispatch_isolated_req_id_and_no_gold_leak(tmp_path: Path):
    wb = _whitebox_file(tmp_path, 3)
    seen: list[tuple[str, str, str]] = []
    act = FakeActions()

    def runner(question: str, scene: str, req_id: str) -> dict:
        seen.append((question, scene, req_id))
        return {"status": "learned",
                "execution": {"sql": "SELECT 42 FROM t"},
                "retrieval": {"retrieve_ms": 12.5, "retrieved_n": 2},
                "e2e_ms": 1500.0}

    out = ex.dispatch_whitebox(
        scene="O", whitebox_path=wb, answers_path=tmp_path / "answers.jsonl",
        state_path=tmp_path / "state.json", trace_path=tmp_path / "trace.jsonl",
        runner=runner, actions_mod=act)

    assert out["dispatched"] == 3
    assert len({r[2] for r in seen}) == 3, "每题必须独立 req_id"
    assert all(s == "O" for _, s, _ in seen)
    rows = ex._jsonl(tmp_path / "answers.jsonl")
    assert len(rows) == 3
    for row in rows:
        for bad in ex.FORBIDDEN_IN_ANSWERS:
            assert bad not in row, f"学习侧泄漏 {bad}"
        assert row["learner_sqls"] == ["SELECT 42 FROM t"]
        assert row["retrieve_ms"] == 12.5
        assert row["e2e_ms"] == 1500.0
    st = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert st["baseline_trace_lines"] == 0
    assert st["trace_target"] == 300
    assert st["whitebox_dispatched"] == 3
    assert st["offline"] is True
    assert ("O", "联网能力", False) in act.calls


def test_dispatch_limit_and_runner_failure_is_recorded(tmp_path: Path):
    wb = _whitebox_file(tmp_path, 5)

    def runner(question: str, scene: str, req_id: str) -> dict:
        if "1" in question:
            raise RuntimeError("boom")
        return {"status": "learned", "execution": {"sql": "SELECT 1"}}

    out = ex.dispatch_whitebox(
        scene="O", whitebox_path=wb, answers_path=tmp_path / "a.jsonl",
        state_path=tmp_path / "s.json", trace_path=tmp_path / "t.jsonl",
        limit=2, runner=runner, actions_mod=FakeActions())
    assert out["dispatched"] == 2
    rows = ex._jsonl(tmp_path / "a.jsonl")
    assert rows[1]["status"] == "failed" and "boom" in rows[1]["why"]


def test_learner_sqls_extracts_execution_and_final_code():
    result = {
        "execution": {"sql": "SELECT a FROM t;"},
        "phase2": {"final_code": 'x = "SELECT b FROM u"; print(x)'},
        "milestone_skill": {"session_code": "WITH c AS (SELECT 1) SELECT * FROM c"},
        "skills": {"added": [{"rollout_sql": "SELECT d FROM v"}]},
    }
    sqls = ex._learner_sqls(result, cap=10)
    assert "SELECT a FROM t" in sqls
    assert any(s.startswith("SELECT b") for s in sqls)
    assert any(s.lower().startswith("with c") for s in sqls)
    assert "SELECT d FROM v" in sqls


# --------------------------------------------------------------------------
# 异步批改
# --------------------------------------------------------------------------
def _answer(qid: str = "349", sqls: list[str] | None = None,
            question: str = "known question") -> dict:
    return {"phase": "whitebox", "run_id": f"comp13-wb-{qid}",
            "qid": qid, "question": question, "scene": "O",
            "learner_sqls": sqls if sqls is not None else ["SELECT 1"],
            "retrieve_ms": 8.0, "e2e_ms": 900.0}


def test_grade_verdicts(tmp_path: Path):
    g = FakeGold(gold_sql="GOLD_SQL", gold_rows=[["42"]])
    # correct
    v = ex.grade_one(_answer(sqls=["SELECT something"]), "O", g)
    assert v["verdict"] == "correct" and v["score"] == 1
    assert v["source"] == "gold_sql" and v["observer"] is False
    assert v["qid"] == "349" and v["run_id"] == "comp13-wb-349"
    assert v["e2e_ms"] == 900.0
    # wrong
    v = ex.grade_one(_answer(sqls=["SELECT other"]), "O", g)
    assert v["verdict"] == "wrong" and v["score"] == 0
    # no_answer（候选都跑不出结果集）
    v = ex.grade_one(_answer(sqls=["SELECT bad"]), "O", g)
    assert v["verdict"] == "no_answer" and v["learner_sql_tried"] == 0
    # 没交出任何 SQL
    v = ex.grade_one(_answer(sqls=[]), "O", g)
    assert v["verdict"] == "no_answer"
    # skip
    v = ex.grade_one(_answer(question="unknown question"), "O", g)
    assert v["verdict"] == "skip"
    # gold_error
    g.fail_gold = True
    v = ex.grade_one(_answer(), "O", g)
    assert v["verdict"] == "gold_error"


def test_grade_one_never_writes_learning_state(tmp_path: Path):
    """批改只产出 view，绝不碰 result / skill_store / referee 学习状态。"""
    g = FakeGold(gold_sql="GOLD_SQL")
    row = _answer()
    before = json.dumps(row, sort_keys=True)
    view = ex.grade_one(row, "O", g)
    assert json.dumps(row, sort_keys=True) == before
    assert "verdict" in view and "phase1_passed" not in view


def test_grade_answers_writes_compatible_ledger_and_summary(tmp_path: Path):
    answers = tmp_path / "answers.jsonl"
    for r in (_answer("1", ["SELECT 1"]), _answer("2", ["SELECT other"]),
              _answer("3", []), _answer("4", [], question="unknown q")):
        ex._append_jsonl(answers, r)
    g = FakeGold(gold_sql="GOLD_SQL")
    summary = ex.grade_answers(
        scene="O", answers_path=answers, graded_path=tmp_path / "graded.jsonl",
        summary_path=tmp_path / "summary.json",
        state_path=tmp_path / "state.json", gold_api=g)
    assert summary["answers"] == 4
    assert summary["by_verdict"] == {"correct": 1, "wrong": 1,
                                     "no_answer": 1, "skip": 1}
    assert summary["execution_accuracy"] == 1 / 3
    views = ex._jsonl(tmp_path / "graded.jsonl")
    assert len(views) == 4
    # gold_view 兼容字段（mcp_gold_server._observe_record）
    for key in ("ts", "topic_id", "question", "scene", "db_id", "difficulty",
                "verdict", "score", "why", "gold_rows_n", "gold_sample",
                "learner_sql_tried", "source"):
        assert key in views[0], key


# --------------------------------------------------------------------------
# 轨迹停止信号
# --------------------------------------------------------------------------
def test_set_stop_requested_preserves_other_fields(tmp_path: Path):
    p = tmp_path / "pilot_state.json"
    ex._atomic_json(p, {"running": True, "pid": 4115159, "why": "运行中",
                        "stop_requested": False, "child_pid": None})
    cur = ex.set_stop_requested(p, True, why="轨迹达 300")
    assert cur["pid"] == 4115159 and cur["running"] is True
    assert cur["stop_requested"] is True
    assert json.loads(p.read_text(encoding="utf-8"))["stop_requested"] is True


def test_run_free_stops_at_trace_target_and_never_kills(tmp_path: Path):
    trace = tmp_path / "learn_trace.jsonl"
    pilot = tmp_path / "pilot_state.json"
    state = tmp_path / "state.json"
    ex._atomic_json(state, {"baseline_trace_lines": 0, "trace_target": 300})
    ex._atomic_json(pilot, {"running": True, "pid": 7,
                            "stop_requested": False, "why": "运行中"})
    trace.write_text("" * 1, encoding="utf-8")  # 0 有效行
    proc = FakeProc()
    clock = {"t": 0.0}

    def now() -> float:
        return clock["t"]

    def sleeper(_s: float) -> None:
        # 模拟自由学每轮写一行轨迹
        with open(trace, "a", encoding="utf-8") as f:
            f.write(json.dumps({"scene": "O"}) + "\n")
        clock["t"] += 1.0

    launched: list[list[str]] = []

    def popen(cmd, **kw):
        launched.append(cmd)
        return proc

    out = ex.run_free(
        scene="O", trace_path=trace, pilot_state_path=pilot, state_path=state,
        trace_target=300, free_budget=100, poll_interval=0.01,
        wait_timeout=1000.0, actions_mod=FakeActions(),
        popen=popen, sleeper=sleeper, now=now)

    assert out["stop_signal_sent"] is True
    assert out["target_abs"] == 300
    assert out["trace_lines_now"] >= 300
    assert out["offline"] is True
    assert proc.waited is True and proc.killed is False, "协作式停，不硬杀"
    cur = json.loads(pilot.read_text(encoding="utf-8"))
    assert cur["stop_requested"] is True
    assert cur["pid"] == 7, "不能覆盖 pilot_state 其余字段"
    assert "--curriculum" in launched[0] and "auto" in launched[0]
    assert "--max-iterations" in launched[0] and "100" in launched[0]


def test_run_free_ends_early_when_loop_exits(tmp_path: Path):
    class EarlyProc:
        def __init__(self) -> None:
            self.waited = False

        def poll(self):
            return 0

        def wait(self, timeout=None):
            self.waited = True

    trace = tmp_path / "t.jsonl"
    pilot = tmp_path / "p.json"
    state = tmp_path / "s.json"
    ex._atomic_json(state, {"baseline_trace_lines": 0})
    out = ex.run_free(
        scene="O", trace_path=trace, pilot_state_path=pilot,
        state_path=state, trace_target=300, actions_mod=FakeActions(),
        popen=lambda cmd, **kw: EarlyProc(), sleeper=lambda s: None,
        now=lambda: 0.0)
    assert out["stop_signal_sent"] is False
    assert "先退出" in out["reason"]


# --------------------------------------------------------------------------
# 报告 & 端到端
# --------------------------------------------------------------------------
def test_build_report_passes_graded_ledger_to_existing_aggregator(tmp_path: Path):
    captured: dict = {}

    def run(cmd, **kw):
        captured["cmd"] = cmd
        class R:
            returncode = 0
            stdout = "ok"
            stderr = ""
        return R()

    out = ex.build_report(
        scene="O", trace_path=tmp_path / "t.jsonl",
        graded_path=tmp_path / "graded.jsonl",
        skills_path=tmp_path / "s.json",
        report_json=tmp_path / "r.json", report_md=tmp_path / "r.md",
        run=run)
    assert out["returncode"] == 0
    assert "competition13_metrics.py" in " ".join(captured["cmd"])
    assert str(tmp_path / "graded.jsonl") in captured["cmd"]
    assert "--markdown-output" in captured["cmd"]


def test_end_to_end_pipeline_is_fully_mockable(tmp_path: Path):
    """dispatch → grade → free 串起来，全程无网络、无真库、无 LLM。"""
    wb = _whitebox_file(tmp_path, 2)
    trace = tmp_path / "trace.jsonl"
    answers = tmp_path / "answers.jsonl"
    state = tmp_path / "state.json"
    pilot = tmp_path / "pilot.json"
    graded = tmp_path / "graded.jsonl"

    def runner(question, scene, req_id):
        # 学习侧顺手写一行轨迹（同 learn_orchestrate._record -> learn_trace）
        ex._append_jsonl(trace, {"scene": scene, "question": question})
        return {"status": "learned", "execution": {"sql": "SELECT 1"},
                "retrieval": {"retrieve_ms": 5.0, "retrieved_n": 1},
                "e2e_ms": 800.0}

    ex.dispatch_whitebox(
        scene="O", whitebox_path=wb, answers_path=answers, state_path=state,
        trace_path=trace, runner=runner, actions_mod=FakeActions())
    # 派发阶段答案快照之外，轨迹已经写了 2 行 → baseline 记的是派发前 0 行
    assert ex._count_lines(trace) == 2
    summary = ex.grade_answers(
        scene="O", answers_path=answers, graded_path=graded,
        summary_path=tmp_path / "summary.json", state_path=state,
        gold_api=FakeGold(gold_sql="GOLD_SQL"))
    assert summary["answers"] == 2
    assert summary["by_verdict"] == {"correct": 2}
    # 模拟补齐到 300 行后自由学应在目标上停
    with open(trace, "a", encoding="utf-8") as f:
        for _ in range(298):
            f.write(json.dumps({"scene": "O"}) + "\n")
    proc = FakeProc()
    ex._atomic_json(pilot, {"running": True, "pid": 9,
                            "stop_requested": False})
    out = ex.run_free(
        scene="O", trace_path=trace, pilot_state_path=pilot, state_path=state,
        trace_target=300, actions_mod=FakeActions(),
        popen=lambda cmd, **kw: proc, sleeper=lambda s: None,
        now=lambda: 0.0)
    assert out["stop_signal_sent"] is True
    assert out["trace_lines_now"] == 300
    assert json.loads(pilot.read_text(encoding="utf-8"))["pid"] == 9


# --------------------------------------------------------------------------
# 自指污染预检：100 题由 MVE 自己出，启动前必须干净
# --------------------------------------------------------------------------
class FakeAgent:
    def __init__(self, *, grounded=False, observation=None,
                 completed=None, failed=None):
        self._grounded = grounded
        self._obs = observation if observation is not None else {
            "biome": "数据源: 这个场景自己的 SQL 库（只读）",
            "chests": "已学会的技能（可复用配方）: 0 条",
            "nearby_blocks": "表 Country（11 行）：id, name",
            "completed_tasks": "Completed tasks so far: None",
            "failed_tasks": "Failed tasks that are too hard: None",
        }
        self.completed_tasks = completed or []
        self.failed_tasks = failed or []

    def _is_grounded(self):
        return self._grounded

    def render_observation(self):
        return self._obs


class FakeCurriculum:
    def __init__(self, agent):
        self._agent = agent

    def agent_for(self, scene):
        return self._agent


class FakeScenes:
    def __init__(self, decl=None):
        self._decl = decl or {"id": "O", "data_source": "bird60.sqlite"}

    def get_scene(self, scene):
        return self._decl


class FakeRegistry:
    def __init__(self, questions=None):
        self._q = questions or []

    def list_reqs(self, scene):
        return [{"question": q} for q in self._q]


def test_preflight_clean_sql_scene_passes():
    r = ex.preflight_self_reference(
        "O", scenes_mod=FakeScenes(), curriculum_mod=FakeCurriculum(FakeAgent()),
        registry_mod=FakeRegistry())
    assert r["clean"] is True
    assert all(r["checks"].values())
    assert r["is_grounded"] is False
    assert r["observation_hits"] == []


def test_preflight_rejects_self_ref_observation():
    obs = {"biome": "环境：一个真实代码仓库（原机）。",
           "chests": "整场只有一个目标：B ⊆ A，证明 B ≠ A。"}
    import pytest
    with pytest.raises(RuntimeError, match="自指污染预检未通过"):
        ex.preflight_self_reference(
            "O", scenes_mod=FakeScenes(),
            curriculum_mod=FakeCurriculum(FakeAgent(observation=obs)),
            registry_mod=FakeRegistry())


def test_preflight_rejects_grounded_verify_claim_scene():
    import pytest
    with pytest.raises(RuntimeError, match="自指污染预检未通过"):
        ex.preflight_self_reference(
            "S", scenes_mod=FakeScenes({"id": "S", "verify_claim": True}),
            curriculum_mod=FakeCurriculum(FakeAgent(grounded=True)),
            registry_mod=FakeRegistry())


def test_preflight_rejects_polluted_history():
    import pytest
    with pytest.raises(RuntimeError, match="自指污染预检未通过"):
        ex.preflight_self_reference(
            "O", scenes_mod=FakeScenes(),
            curriculum_mod=FakeCurriculum(FakeAgent(
                completed=["证明仓库的声明与真实行为不一致"])),
            registry_mod=FakeRegistry(["写一个函数证明 B≠A"]))


def test_cmd_run_calls_preflight_before_dispatch(tmp_path: Path):
    """预检必须在派发之前跑，且不干净时整条流水线不启动。"""
    import pytest
    calls: list[str] = []

    class Args:
        scene = "O"
        whitebox = _whitebox_file(tmp_path, 1)
        answers = tmp_path / "answers.jsonl"
        state = tmp_path / "state.json"
        trace = tmp_path / "trace.jsonl"
        pilot_state = tmp_path / "pilot.json"
        graded = tmp_path / "graded.jsonl"
        summary = tmp_path / "summary.json"
        skills = tmp_path / "skills.json"
        report_json = tmp_path / "r.json"
        report_md = tmp_path / "r.md"
        trace_target = 300
        free_budget = 100
        limit = 1
        poll_interval = 0.0
        wait_timeout = 10.0
        baseline = 0
        allow_online = False

    def boom(scene):
        calls.append("preflight")
        raise RuntimeError("自指污染预检未通过")

    with pytest.raises(RuntimeError, match="自指污染预检未通过"):
        ex.cmd_run(Args(), preflight_fn=boom)
    assert calls == ["preflight"]
    assert not Args.answers.exists()
