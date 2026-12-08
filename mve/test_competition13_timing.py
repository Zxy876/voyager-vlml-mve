import json
import sys
import time
import types

import learn_trace
import skill_store


def test_retrieve_records_wall_clock_and_hit_fields(monkeypatch):
    monkeypatch.setattr(skill_store, "_load_raw", lambda: {"skills": {}})
    monkeypatch.setattr(skill_store, "_load_embs", lambda: {})
    timing = {}

    got = skill_store.retrieve("", "count alerts", scene_id="O", timing=timing)

    assert got == []
    assert timing["retrieve_ms"] >= 0
    assert timing["retrieved_n"] == 0
    assert timing["retrieved_keys"] == []
    assert timing["retrieval_backend"] == "lexical"


def test_retrieve_records_timing_even_on_failure(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("retriever failed")

    monkeypatch.setattr(skill_store, "_retrieve_impl", boom)
    timing = {}
    try:
        skill_store.retrieve("", "q", timing=timing)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected retriever failure")
    assert timing["retrieve_ms"] >= 0


def test_learn_trace_reuses_existing_timing_and_skill_counts(monkeypatch):
    monkeypatch.setattr(skill_store, "stats", lambda: {"skills": 17})
    monkeypatch.setattr(skill_store, "scene_skill_count", lambda scene: 9)
    result = {
        "scene_id": "O",
        "question": "count alerts",
        "status": "learned",
        "execution": {"rows": 1},
        "started_at": 1000.0,
        "finished_at": 1002.5,
        "retrieval": {
            "retrieve_ms": 12.345,
            "retrieved_n": 2,
            "retrieved_keys": ["a", "b"],
            "retrieval_backend": "lexical",
        },
        "skills": {"added": ["a"]},
    }

    row, fetched = learn_trace.row_from_result(result)

    assert fetched is True
    assert row["e2e_ms"] == 2500.0
    assert row["retrieve_ms"] == 12.345
    assert row["retrieved_n"] == 2
    assert row["skills_total"] == 17
    assert row["scene_skills_total"] == 9
    assert row["skills_added"] == 1


def test_record_uses_monotonic_clock_for_e2e(monkeypatch):
    import learn_orchestrate

    fake_trace = types.ModuleType("learn_trace")
    fake_trace.row_from_result = lambda result: ({}, False)
    fake_trace.append = lambda row: None
    monkeypatch.setitem(sys.modules, "learn_trace", fake_trace)
    for name in ("run_log", "causal_timeline"):
        fake = types.ModuleType(name)
        fake.append = lambda *args, **kwargs: None
        monkeypatch.setitem(sys.modules, name, fake)
    monkeypatch.setattr(learn_orchestrate, "_LAST", [])
    monkeypatch.setattr(learn_orchestrate, "_LAST_MAX", 10)
    started = time.perf_counter() - 0.01

    learn_orchestrate._record({
        "scene_id": "O", "question": "q", "status": "learned",
        "started_perf": started,
    })

    written = learn_orchestrate._LAST[0]
    assert 5 <= written["e2e_ms"] < 1000


def test_metrics_aggregate_competition_thresholds(tmp_path):
    trace = tmp_path / "trace.jsonl"
    gold = tmp_path / "gold.jsonl"
    skills = tmp_path / "skills.json"
    trace.write_text("\n".join(json.dumps(r) for r in [
        {"scene": "O", "question": "count alerts", "retrieved_n": 1,
         "retrieve_ms": 20, "e2e_ms": 2500, "retrieval_backend": "lexical"},
        {"scene": "O", "question": "list users", "retrieved_n": 0,
         "retrieve_ms": 40, "e2e_ms": 21000, "retrieval_backend": "lexical"},
    ]) + "\n", encoding="utf-8")
    gold.write_text(json.dumps({"scene": "O", "question": "count alerts",
                                "verdict": "correct"}) + "\n", encoding="utf-8")
    skills.write_text(json.dumps({"skills": {
        "a": {"source_scene": "O"}, "b": {"source_scene": "W"},
    }}), encoding="utf-8")

    from competition13_metrics import aggregate
    report = aggregate(trace, gold, skills, "O")

    assert report["template_hit"]["rate"] == 0.5
    assert report["retrieval_latency"]["p95_ms"] == 40
    assert report["e2e_hit_latency"]["p95_ms"] == 2500
    assert report["e2e_all_latency"]["p95_ms"] == 21000
    assert report["timing_penalty_cases"] == {"gt_4s": 1, "gt_6s": 1}
    assert report["gold"]["execution_accuracy"] == 1.0
    assert report["templates"]["scene"] == 1
    assert report["competition_compliance"]["bm25_only"] is True
