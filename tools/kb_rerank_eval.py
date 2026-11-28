#!/usr/bin/env python3
"""kb_rerank_eval.py — 对比 RRF 与 rerank（LLM listwise / JEV / cross-encoder）。

用法：
  uv run python tools/kb_rerank_eval.py --method llm --model gpt-6-luna --topk 20 --keep 8
  uv run python tools/kb_rerank_eval.py --method jev --topk 10 --jev-candidates 10
  ~/.venvs/kb-emb/bin/python tools/kb_rerank_eval.py --method cross --topk 20

只做评估，不写库。检索候选来自 hybrid（jieba + qwen3-embedding-8b@1024）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402
import kb_eval as ke  # noqa: E402

DEFAULT_ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"
JEV_ENDPOINT = "https://opencode.ai/inference/go/systemone/v1/systemone"
DEFAULT_KEY_ENV = "OPENCODE_GO_API_KEY"


def read_key(name: str) -> str:
    key = os.environ.get(name, "")
    if key:
        return key
    for p in (Path.home() / ".hermes/.env", Path.home() / ".env"):
        if p.exists():
            for line in p.read_text().splitlines():
                if line.strip().startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def fetch_texts(con, uids: list[str]) -> dict[str, str]:
    marks = ",".join("?" * len(uids))
    rows = con.execute(f"SELECT passage_uid, text FROM passages WHERE passage_uid IN ({marks})", uids).fetchall()
    return {r[0]: r[1] for r in rows}


def llm_rerank(endpoint: str, key: str, model: str, query: str,
               uids: list[str], texts: dict[str, str], keep: int) -> list[str]:
    lines = [f"[{i}] {texts.get(uid, '')[:300].replace(chr(10), ' ')}"
             for i, uid in enumerate(uids, 1)]
    prompt = ("你是旅行规划检索结果的重排器。\n"
              f"用户问题：{query}\n\n候选段落：\n" + "\n".join(lines) +
              f"\n\n请只保留最能回答问题的 {keep} 条，按相关性从高到低排序。\n"
              '只输出 JSON：{"order":[1,5,3]}，不要解释。')
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 300, "temperature": 0}
    req = urllib.request.Request(
        endpoint, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 "User-Agent": kb.UA, "x-opencode-session": str(uuid.uuid4())},
        method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.loads(r.read())
    txt = d["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return uids
    try:
        order = json.loads(m.group(0)).get("order") or []
    except Exception:
        return uids
    out, seen = [], set()
    for x in order:
        try:
            i = int(x)
        except Exception:
            continue
        if 1 <= i <= len(uids):
            uid = uids[i - 1]
            if uid not in seen:
                seen.add(uid)
                out.append(uid)
    for uid in uids:
        if uid not in seen:
            out.append(uid)
    return out


def jev_score(endpoint: str, key: str, model: str, query: str, text: str) -> tuple[float, dict]:
    body = {
        "model": model,
        "state": f"用户问题：{query}\n候选段落：{text[:1500]}",
        "questions": {"relevance": {
            "type": "score",
            "instructions": "这段内容能在多大程度上回答用户的旅行规划问题？",
            "criteria": ["完全无关", "只沾边", "有参考价值", "能直接回答"],
        }},
    }
    for attempt in range(4):
        req = urllib.request.Request(
            endpoint, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                     "User-Agent": kb.UA, "x-opencode-session": str(uuid.uuid4())},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                d = json.loads(r.read())
            ans = (d.get("answers") or {}).get("relevance") or {}
            return float(ans.get("score", 0)), d.get("usage") or {}
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 529) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError("jev failed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=kb.DEFAULT_DB)
    ap.add_argument("--model", default="gpt-6-luna")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    ap.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    ap.add_argument("--topk", type=int, default=20)
    ap.add_argument("--fts-mode", choices=["fts_bigram", "fts_jieba"], default="fts_bigram")
    ap.add_argument("--keep", type=int, default=8)
    ap.add_argument("--method", choices=["llm", "cross", "jev"], default="llm")
    ap.add_argument("--reranker", default=str(Path.home() / ".cache/bge-reranker-v2-m3"))
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--jev-endpoint", default=JEV_ENDPOINT)
    ap.add_argument("--jev-model", default="jev-1.14")
    ap.add_argument("--jev-workers", type=int, default=8)
    ap.add_argument("--jev-candidates", type=int, default=20,
                    help="只对前 N 条候选做 JEV 打分，其余保持原顺序")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--cases", default=None)
    args = ap.parse_args()

    key = read_key(args.key_env)
    if not key:
        print(f"✗ 没有 {args.key_env}")
        return 2
    con = kb.connect(Path(args.db).resolve())
    if args.fts_mode == "fts_jieba":
        kb.load_jieba_terms(con)
    cases = ke.load_cases(args.cases)

    tasks = []
    for case in cases:
        q = case["q"]
        a = kb.search_fts(con, args.fts_mode, q, max(50, args.topk * 3))
        b = kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, key,
                             "qwen3-embedding-8b", 1024, q, max(50, args.topk * 3))
        fused = [u for u, _ in ke.rrf(a, b)[:args.topk]]
        tasks.append({"q": q, "rel": case["rel"], "graded": case.get("graded") or {},
                      "base": fused, "texts": fetch_texts(con, fused)})
    con.close()

    def work(t: dict) -> dict:
        reranked = llm_rerank(args.endpoint, key, args.model, t["q"],
                              t["base"], t["texts"], args.keep)
        return {"q": t["q"], "rel": t["rel"], "graded": t["graded"],
                "base": t["base"], "rerank": reranked}

    rows = []
    if args.method == "cross":
        from sentence_transformers import CrossEncoder
        ce = CrossEncoder(args.reranker, device=args.device, max_length=512)
        for i, t in enumerate(tasks, 1):
            pairs = [(t["q"], t["texts"].get(u, "")[:1200]) for u in t["base"]]
            scores = ce.predict(pairs, batch_size=args.batch, show_progress_bar=False)
            order = sorted(range(len(t["base"])), key=lambda j: -float(scores[j]))
            reranked = [t["base"][j] for j in order]
            rows.append({"q": t["q"], "rel": t["rel"], "graded": t["graded"],
                         "base": t["base"], "rerank": reranked})
            if i % 5 == 0 or i == len(tasks):
                print(f"  cross {i}/{len(tasks)}", flush=True)
    elif args.method == "jev":
        total_list_cost = 0.0
        for i, t in enumerate(tasks, 1):
            d = min(args.jev_candidates, len(t["base"]))
            def one(u: str):
                return jev_score(args.jev_endpoint, key, args.jev_model, t["q"],
                                 t["texts"].get(u, ""))
            with ThreadPoolExecutor(max_workers=args.jev_workers) as ex:
                res = list(ex.map(one, t["base"][:d]))
            scores = [x[0] for x in res]
            for x in res:
                total_list_cost += float((x[1].get("opencode") or {}).get("list_cost") or 0)
            order = sorted(range(d), key=lambda j: -scores[j])
            reranked = [t["base"][j] for j in order] + t["base"][d:]
            rows.append({"q": t["q"], "rel": t["rel"], "graded": t["graded"],
                         "base": t["base"], "rerank": reranked,
                         "jev_scores": scores + [None] * (len(t["base"]) - d)})
            if i % 5 == 0 or i == len(tasks):
                print(f"  jev {i}/{len(tasks)}", flush=True)
        print(f"JEV list_cost ${total_list_cost:.4f}")
    else:
        with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
            futs = [ex.submit(work, t) for t in tasks]
            for f in as_completed(futs):
                try:
                    rows.append(f.result())
                except Exception as e:  # noqa: BLE001
                    print("  ✗", type(e).__name__, e)

    def score(rows: list[dict], field: str) -> tuple[float, float, float, float, float, float, float]:
        r5 = r10 = r20 = p5 = mrr = nd5 = nd10 = top1 = 0.0
        for r in rows:
            rel = set(r["rel"])
            grades = r.get("graded") or {}
            got = r[field]
            r5 += len(rel & set(got[:5])) / len(rel)
            r10 += len(rel & set(got[:10])) / len(rel)
            r20 += len(rel & set(got[:20])) / len(rel)
            p5 += len(rel & set(got[:5])) / 5
            mrr += next((1.0 / i for i, u in enumerate(got[:10], 1) if u in rel), 0.0)
            nd5 += ke.ndcg(got, rel, 5, grades)
            nd10 += ke.ndcg(got, rel, 10, grades)
            if got:
                top1 += float(grades.get(got[0], 1 if got[0] in rel else 0))
        n = len(rows)
        return r5 / n, r10 / n, r20 / n, p5 / n, mrr / n, nd5 / n, nd10 / n, top1 / n

    b = score(rows, "base")
    r = score(rows, "rerank")
    print(f"cases {len(rows)} / topk {args.topk} / keep {args.keep} / model {args.model}")
    for name, x in (("base", b), ("rerank", r)):
        print(f"{name:8s} R@5={x[0]:.3f} R@10={x[1]:.3f} R@20={x[2]:.3f} P@5={x[3]:.3f} "
              f"MRR@10={x[4]:.3f} nDCG@5={x[5]:.3f} nDCG@10={x[6]:.3f} top1={x[7]:.2f}")
    out = Path("/tmp/opencode/rerank_eval.json")
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("明细", out)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
