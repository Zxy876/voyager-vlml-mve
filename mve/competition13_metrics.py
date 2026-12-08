#!/usr/bin/env python3
"""Aggregate competition-13 diagnostics from MVE's existing ledgers.

This script is read-only. It does not create a second business ledger: hit
counts come from learn_trace/skill_store, SQL verdicts come from gold_view,
and template count comes from skill_store.json.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Iterable


def _jsonl(path: Path) -> Iterable[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                yield row


def _num(value: Any) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    # nearest-rank percentile, stable for small competition samples
    rank = max(1, math.ceil(pct * len(ordered)))
    return ordered[rank - 1]


def _summary(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50_ms": _percentile(values, 0.50),
        "p95_ms": _percentile(values, 0.95),
        "max_ms": max(values) if values else None,
    }


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 6) if den else None


def _norm_question(value: Any) -> str:
    return " ".join(str(value or "").split()).strip().lower()


def _same_question(a: Any, b: Any) -> bool:
    aa, bb = _norm_question(a), _norm_question(b)
    return bool(aa and bb and (aa == bb or aa.startswith(bb) or bb.startswith(aa)))


def aggregate(trace_path: Path, gold_path: Path, skills_path: Path,
              scene: str) -> dict[str, Any]:
    traces = [r for r in _jsonl(trace_path)
              if str(r.get("scene") or "") == scene]
    golds = [r for r in _jsonl(gold_path)
             if str(r.get("scene") or "") == scene]

    retrieval_ms = [n for r in traces if (n := _num(r.get("retrieve_ms"))) is not None]
    e2e_all = [n for r in traces if (n := _num(r.get("e2e_ms"))) is not None]
    hit_rows = [r for r in traces if int(r.get("retrieved_n") or 0) > 0]
    e2e_hit = [n for r in hit_rows if (n := _num(r.get("e2e_ms"))) is not None]

    verdicts: dict[str, int] = {}
    for row in golds:
        verdict = str(row.get("verdict") or "unknown")
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
    graded = sum(verdicts.get(k, 0) for k in ("correct", "wrong", "no_answer"))

    skills_data: dict[str, Any] = {}
    if skills_path.exists():
        try:
            loaded = json.loads(skills_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                skills_data = loaded
        except Exception:
            skills_data = {}
    all_skills = skills_data.get("skills") or {}
    scene_skills = [s for s in all_skills.values()
                    if isinstance(s, dict)
                    and str(s.get("source_scene") or "default") == scene]

    # Join is diagnostic only; the official metric remains the gold ledger verdict.
    joined = 0
    hit_joined = 0
    for trow in traces:
        match = next((g for g in golds
                      if _same_question(trow.get("question"), g.get("question"))), None)
        if match:
            joined += 1
            if int(trow.get("retrieved_n") or 0) > 0:
                hit_joined += 1

    retriever_backends = sorted({str(r.get("retrieval_backend") or "unknown")
                                 for r in traces})
    return {
        "scene": scene,
        "runs": len(traces),
        "template_hit": {
            "hits": len(hit_rows),
            "rate": _rate(len(hit_rows), len(traces)),
        },
        "retrieval_latency": _summary(retrieval_ms),
        "retrieval_within_200ms_rate": _rate(
            sum(1 for n in retrieval_ms if n <= 200), len(retrieval_ms)),
        "e2e_hit_latency": _summary(e2e_hit),
        "e2e_hit_within_3s_rate": _rate(
            sum(1 for n in e2e_hit if n <= 3000), len(e2e_hit)),
        "e2e_all_latency": _summary(e2e_all),
        "e2e_all_within_20s_rate": _rate(
            sum(1 for n in e2e_all if n <= 20000), len(e2e_all)),
        "timing_penalty_cases": {
            "gt_4s": sum(1 for n in e2e_all if n > 4000),
            "gt_6s": sum(1 for n in e2e_all if n > 6000),
        },
        "gold": {
            "by_verdict": verdicts,
            "execution_accuracy": _rate(verdicts.get("correct", 0), graded),
        },
        "templates": {
            "all": len(all_skills),
            "scene": len(scene_skills),
            "target": 150,
        },
        "diagnostic_join": {
            "matched_runs": joined,
            "matched_hit_runs": hit_joined,
        },
        "retrieval_backends": retriever_backends,
        "competition_compliance": {
            "bm25_only": bool(retriever_backends) and all(
                b in ("bm25", "lexical") for b in retriever_backends),
            "note": ("Current MVE vector retrieval is not competition-compliant; "
                     "use a BM25/lexical backend before submission."
                     if "vector" in retriever_backends else ""),
        },
    }


def _ms(value: Any) -> str:
    return "—" if value is None else f"{float(value):.1f}"


def _pct(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:.1f}%"


def render_markdown(report: dict[str, Any]) -> str:
    hit = report["template_hit"]
    ret = report["retrieval_latency"]
    eh = report["e2e_hit_latency"]
    ea = report["e2e_all_latency"]
    gold = report["gold"]
    templates = report["templates"]
    lines = [
        f"# 决赛 13 计时诊断 · Scene {report['scene']}",
        "",
        "> 只读聚合现有 learn_trace / gold_view / skill_store，不新增业务账本。",
        "",
        "| 指标 | 结果 | 竞赛口径 |",
        "|---|---:|---:|",
        f"| 运行轮数 | {report['runs']} | — |",
        f"| 模板检索命中率 | {_pct(hit['rate'])} ({hit['hits']}/{report['runs']}) | ≥80% |",
        f"| 检索耗时 P50 / P95 / Max | {_ms(ret['p50_ms'])} / {_ms(ret['p95_ms'])} / {_ms(ret['max_ms'])} ms | 单题 ≤200ms |",
        f"| 检索 ≤200ms 比例 | {_pct(report['retrieval_within_200ms_rate'])} | 100% |",
        f"| 命中题 E2E P50 / P95 / Max | {_ms(eh['p50_ms'])} / {_ms(eh['p95_ms'])} / {_ms(eh['max_ms'])} ms | ≤3s |",
        f"| 命中题 E2E ≤3s 比例 | {_pct(report['e2e_hit_within_3s_rate'])} | 100% |",
        f"| 全体 E2E P95 | {_ms(ea['p95_ms'])} ms | ≤20s |",
        f"| 全体 E2E ≤20s 比例 | {_pct(report['e2e_all_within_20s_rate'])} | ≥95% |",
        f"| >4s / >6s 扣分轮数 | {report['timing_penalty_cases']['gt_4s']} / {report['timing_penalty_cases']['gt_6s']} | -1 / -3 |",
        f"| Gold 执行准确率 | {_pct(gold['execution_accuracy'])} | 诊断项 |",
        f"| 模板数（全库 / 场景） | {templates['all']} / {templates['scene']} | 目标 150 |",
        "",
        "## Gold 判定分布",
        "",
    ]
    for verdict, count in sorted(gold["by_verdict"].items()):
        lines.append(f"- `{verdict}`: {count}")
    lines += [
        "",
        "## 合规提示",
        "",
        f"- 检索后端：`{', '.join(report['retrieval_backends']) or 'unknown'}`",
        f"- BM25-only：{'是' if report['competition_compliance']['bm25_only'] else '否'}",
    ]
    note = report["competition_compliance"]["note"]
    if note:
        lines.append(f"- {note}")
    return "\n".join(lines) + "\n"


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, default=root / "mve" / "learn_trace.jsonl")
    parser.add_argument("--gold", type=Path, default=root / "logs" / "gold_view.jsonl")
    parser.add_argument("--skills", type=Path, default=root / "mve" / "skill_store.json")
    parser.add_argument("--scene", default="O")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--markdown-output", type=Path)
    args = parser.parse_args()
    report = aggregate(args.trace, args.gold, args.skills, args.scene)
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(render_markdown(report), encoding="utf-8")
    print(payload, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
