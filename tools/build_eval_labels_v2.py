#!/usr/bin/env python3
"""build_eval_labels_v2.py — 多模型 pooling + 0–3 标注。

输入：tools/eval_queries_v2_seed.json
输出：tools/eval_queries_v2_labeled.json

三个标注模型：deepseek-v4.1-flash / glm-5.3-flash / mimo-v2.6-flash。
每个候选取三模型分数的中位数；>=2 票为相关。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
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

ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"
KEY_ENV = "OPENCODE_GO_API_KEY"
MODELS = ["deepseek-v4.1-flash", "glm-5.3-flash", "mimo-v2.6-flash"]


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


def call(model: str, key: str, prompt: str, max_tokens: int) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "reasoning_effort": "low"}
    for attempt in range(3):
        req = urllib.request.Request(
            ENDPOINT, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                     "User-Agent": kb.UA, "x-opencode-session": str(uuid.uuid4())},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                d = json.loads(r.read())
            txt = d["choices"][0]["message"].get("content") or ""
            m = re.search(r"\{.*\}", txt, re.S)
            if not m:
                raise ValueError("no json")
            return json.loads(m.group(0))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 529) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except Exception:
            if attempt < 2:
                time.sleep(1)
                continue
            raise
    raise RuntimeError("label failed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", default="tools/eval_queries_v2_seed.json")
    ap.add_argument("--out", default="tools/eval_queries_v2_labeled.json")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--pool", type=int, default=20)
    ap.add_argument("--batch", type=int, default=10)
    args = ap.parse_args()

    key = read_key(KEY_ENV)
    if not key:
        print(f"✗ 没有 {KEY_ENV}")
        return 2
    seed = json.loads(Path(args.seed).read_text(encoding="utf-8"))
    con = kb.connect(Path(kb.DEFAULT_DB).resolve())
    kb.load_jieba_terms(con)

    tasks = []
    for i, c in enumerate(seed, 1):
        q = c["query"]
        rel0 = c.get("rel") or (c.get("puids") or "").split("|")
        a = kb.search_fts(con, "fts_jieba", q, 10)
        b = kb.search_fts(con, "fts_bigram", q, 10)
        v = kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, key,
                             "qwen3-embedding-8b", 1024, q, 10)
        fused = [u for u, _ in ke.rrf(a, b)[:10]]
        uids = []
        for u in list(rel0) + fused + [u for x in (a, b, v) for u, _ in x]:
            if u and u not in uids:
                uids.append(u)
        uids = uids[:args.pool]
        marks = ",".join("?" * len(uids))
        rows = con.execute(f"SELECT passage_uid, text FROM passages WHERE passage_uid IN ({marks})", uids).fetchall()
        texts = {r[0]: r[1] for r in rows}
        tasks.append({"case": c, "q": q, "rel0": rel0, "uids": uids, "texts": texts,
                      "batches": [uids[j:j + args.batch] for j in range(0, len(uids), args.batch)]})
        if i % 20 == 0:
            print(f"  pool {i}/{len(seed)}", flush=True)
    con.close()

    def judge(task: dict, model: str, batch: list[str]) -> dict:
        lines = [f"[{j}] {task['texts'].get(u, '')[:600].replace(chr(10), ' ')}"
                 for j, u in enumerate(batch, 1)]
        prompt = ("你是旅行规划检索评估员。\n"
                  f"用户问题：{task['q']}\n\n"
                  "对每个候选段落打分：\n"
                  "0=完全无关或只提到地名；1=沾边但不能回答；2=有参考价值、能部分回答；3=能直接回答。\n"
                  "只输出 JSON：{\"scores\":{\"1\":3,\"2\":1}}\n\n" + "\n".join(lines))
        obj = call(model, key, prompt, 3000 if model.startswith("deepseek") else 800)
        scores = obj.get("scores") or {}
        return {u: int(scores.get(str(j), 0)) for j, u in enumerate(batch, 1)}

    def work(task: dict) -> dict:
        per_model = {m: {} for m in MODELS}
        for m in MODELS:
            for b in task["batches"]:
                try:
                    per_model[m].update(judge(task, m, b))
                except Exception as e:  # noqa: BLE001
                    print(f"  ✗ {m} {type(e).__name__}: {e}", flush=True)
        graded, rel = {}, []
        for u in task["uids"]:
            vals = [per_model[m].get(u) for m in MODELS if u in per_model[m]]
            if not vals:
                continue
            med = float(statistics.median(vals))
            graded[u] = med
            if sum(1 for x in vals if x >= 2) >= 2 or u in task["rel0"]:
                rel.append(u)
                if graded[u] < 2:
                    graded[u] = 2.0
        full = [u for u in task["uids"] if len([m for m in MODELS if u in per_model[m]]) == len(MODELS)]
        exact = sum(1 for u in full if len({per_model[m][u] for m in MODELS}) == 1)
        within1 = sum(1 for u in full if max(per_model[m][u] for m in MODELS) - min(per_model[m][u] for m in MODELS) <= 1)
        conflict = sum(1 for u in full if max(per_model[m][u] for m in MODELS) - min(per_model[m][u] for m in MODELS) >= 2)
        return {
            "query": task["q"],
            "rel": rel,
            "graded": graded,
            "scores": per_model,
            "type": task["case"].get("type"),
            "section_uid": task["case"].get("section_uid"),
            "generator": task["case"].get("generator"),
            "agreement": {
                "n_full": len(full),
                "exact": exact / len(full) if full else 0,
                "within1": within1 / len(full) if full else 0,
                "conflict": conflict / len(full) if full else 0,
            },
        }

    out = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = [ex.submit(work, t) for t in tasks]
        for i, f in enumerate(as_completed(futs), 1):
            try:
                out.append(f.result())
            except Exception as e:  # noqa: BLE001
                print("  ✗ task", type(e).__name__, e)
            if i % 20 == 0:
                print(f"  label {i}/{len(tasks)}", flush=True)

    out.sort(key=lambda x: x["query"])
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    exs = [r["agreement"]["exact"] for r in out]
    w1 = [r["agreement"]["within1"] for r in out]
    cf = [r["agreement"]["conflict"] for r in out]
    print(f"完成 {len(out)} 条 → {args.out}")
    print(f"agreement exact={statistics.mean(exs):.3f} within1={statistics.mean(w1):.3f} conflict={statistics.mean(cf):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
