#!/usr/bin/env python3
"""kb_eval.py — 用固定标注集对比不同检索配置。

用法：
  uv run python tools/kb_eval.py --cases tools/eval_queries_labeled.json --k 20
  uv run python tools/kb_eval.py --systems fts_jieba,fts_bigram,vector:qwen3-embedding-8b:1024

指标体系：Recall@k / P@5 / MRR / graded nDCG@5/10 / top1。
标注集默认读 tools/eval_queries.json；labeled 集含 graded 分数。
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402

DEFAULT_DB = "knowledge/knowledge.db"

# query -> 相关 passage_uid（人工标注，可继续扩充）
CASES: list[dict] = [
    {"q": "罗平油菜花什么时候开", "rel": ["BILI:BV1hw411E7Lr:s001-p001"]},
    {"q": "腾冲为什么适合泡温泉", "rel": ["BILI:BV1z34y1A7Kv:s001-p001"]},
    {"q": "玉龙雪山有几条索道", "rel": ["BILI:BV1Z6y6BpEBR:s001-p001"]},
    {"q": "梅里雪山日照金山什么时候概率大", "rel": ["BILI:BV1UG4y137E4:s001-p001"]},
    {"q": "西双版纳什么时候进入旱季", "rel": ["BILI:BV1e84y1B7ei:s001-p001"]},
    {"q": "伊春五花山最佳时间", "rel": ["BILI:BV1NVKa6jEcb:s001-p001"]},
    {"q": "乌兰哈达火山要门票吗", "rel": ["BILI:BV1JXZ3YJErU:s001-p001"]},
    {"q": "九寨沟包车价格", "rel": ["BILI:BV1boxD64E1Y:s008-p001"]},
    {"q": "扎尕那门票", "rel": ["BILI:BV1X7JJz3EXq:s002-p001"]},
    {"q": "九寨沟高铁站", "rel": ["BILI:BV1nMJ96KEjY:s011-p001"]},
    {"q": "甘南最佳季节", "rel": ["BILI:BV1cwEizYEZJ:s007-p001"]},
    {"q": "大海道雅丹", "rel": ["BILI:BV1WZ421N71G:s008-p001"]},
    {"q": "哈尔滨冰雪大世界", "rel": ["BILI:BV1oUkJYFEjt:s004-p001"]},
    {"q": "反向旅游是什么", "rel": ["BILI:BV1gnNw6KEu2:s001-p001"]},
]

SYSTEMS = [
    "fts_jieba",
    "fts_bigram",
    "vector:qwen3-embedding-8b:1024",
    "vector:qwen3-embedding-8b:512",
    "vector:gemini-embedding-2:1024",
]


def rrf(a: list[tuple[str, float]], b: list[tuple[str, float]], k: int = 60) -> list[tuple[str, float]]:
    rr: dict[str, float] = {}
    for rank, (uid, _) in enumerate(a, 1):
        rr[uid] = rr.get(uid, 0.0) + 1.0 / (k + rank)
    for rank, (uid, _) in enumerate(b, 1):
        rr[uid] = rr.get(uid, 0.0) + 1.0 / (k + rank)
    return sorted(rr.items(), key=lambda x: -x[1])


def ndcg(ids: list[str], rel: set[str], k: int,
         grades: dict[str, int] | None = None) -> float:
    """graded nDCG；没有 graded 时退化为二值。

    只把 rel 里的段落当作相关；graded 里 >=2 的也纳入理想排序，
    避免 IDCG 漏掉池化标注带来的高价值段落。
    """
    if not grades:
        dcg = sum(1.0 / math.log2(i + 1) for i, uid in enumerate(ids[:k], 1) if uid in rel)
        ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(rel), k) + 1))
        return dcg / ideal if ideal else 0.0
    g: dict[str, float] = {u: max(2.0, float(grades.get(u, 2))) for u in rel}
    for u, s in grades.items():
        if s >= 2:
            g[u] = max(g.get(u, 0.0), float(s))
    dcg = sum(g.get(uid, 0.0) / math.log2(i + 1) for i, uid in enumerate(ids[:k], 1))
    ideal_gains = sorted(g.values(), reverse=True)[:k]
    idcg = sum(x / math.log2(i + 1) for i, x in enumerate(ideal_gains, 1))
    return min(1.0, dcg / idcg) if idcg else 0.0


def run_system(con, spec: str, query: str, k: int, key: str) -> list[str]:
    if spec == "fts_jieba":
        kb.load_jieba_terms(con)
        return [u for u, _ in kb.search_fts(con, "fts_jieba", query, k)]
    if spec == "fts_bigram":
        return [u for u, _ in kb.search_fts(con, "fts_bigram", query, k)]
    if spec.startswith("vector:"):
        _, model, dim = spec.split(":", 2)
        return [u for u, _ in kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, key,
                                               model, int(dim), query, k)]
    if spec.startswith("local:"):
        model, dim = spec.rsplit(":", 1)
        return [u for u, _ in kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, "",
                                               model, int(dim), query, k)]
    if spec.startswith("hybrid_bigram:") or spec.startswith("hybrid_jieba:") or spec.startswith("hybrid:"):
        if spec.startswith("hybrid_bigram:"):
            _, model, dim = spec.split(":", 2)
            fts = "fts_bigram"
        elif spec.startswith("hybrid_jieba:"):
            _, model, dim = spec.split(":", 2)
            fts = "fts_jieba"
            kb.load_jieba_terms(con)
        else:
            _, model, dim = spec.split(":", 2)
            fts = "fts_bigram"  # 生产默认：bigram
        a = kb.search_fts(con, fts, query, max(50, k * 5))
        b = kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, key, model, int(dim),
                             query, max(50, k * 5))
        return [u for u, _ in rrf(a, b)[:k]]
    raise ValueError(f"未知 system: {spec}")


def load_cases(path: str | None) -> list[dict]:
    here = Path(__file__).resolve().parent
    if path:
        p = Path(path)
    else:
        p = here / "eval_queries_v2_labeled.json"
        if not p.exists():
            p = here / "eval_queries.json"
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        out = []
        for c in data:
            q = c.get("query") or c.get("q")
            rel = c.get("rel") or []
            if q and rel:
                out.append({"q": q, "rel": rel, "graded": c.get("graded") or {}})
        if out:
            return out
    return CASES


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cases", default=None, help="标注集 JSON；默认 tools/eval_queries.json")
    ap.add_argument("--systems", default=",".join(SYSTEMS))
    ap.add_argument("--k", type=int, default=20)
    args = ap.parse_args()

    con = kb.connect(Path(args.db).resolve())
    key = kb.read_key(kb.DEFAULT_KEY_ENV)
    specs = [s.strip() for s in args.systems.split(",") if s.strip()]
    cases = load_cases(args.cases)
    rows: list[tuple[str, float, float, float]] = []

    for spec in specs:
        need_key = not spec.startswith("local:")
        if need_key and not key:
            print(f"跳过 {spec}: 没有 {kb.DEFAULT_KEY_ENV}")
            continue
        rec5 = rec10 = rec20 = p5 = mrr = nd5 = nd10 = top1 = 0.0
        for case in cases:
            rel = set(case["rel"])
            grades = case.get("graded") or {}
            got = run_system(con, spec, case["q"], args.k, key)
            rec5 += len(rel & set(got[:5])) / len(rel)
            rec10 += len(rel & set(got[:10])) / len(rel)
            rec20 += len(rel & set(got[:20])) / len(rel)
            p5 += len(rel & set(got[:5])) / 5
            rr = next((1.0 / i for i, uid in enumerate(got[:10], 1) if uid in rel), 0.0)
            mrr += rr
            nd5 += ndcg(got, rel, 5, grades)
            nd10 += ndcg(got, rel, 10, grades)
            if got:
                top1 += float(grades.get(got[0], 1 if got[0] in rel else 0))
        n = len(cases)
        rows.append((spec, rec5 / n, rec10 / n, mrr / n))
        print(f"{spec:45s} R@5={rec5/n:.3f} R@10={rec10/n:.3f} R@20={rec20/n:.3f} "
              f"P@5={p5/n:.3f} MRR@10={mrr/n:.3f} nDCG@5={nd5/n:.3f} "
              f"nDCG@10={nd10/n:.3f} top1={top1/n:.2f}")

    print(f"\n{len(cases)} 条标注 query；宏平均；top1=第一条的平均相关度(0-3)")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
