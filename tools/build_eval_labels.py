#!/usr/bin/env python3
"""build_eval_labels.py — 用 LLM 对池化候选做相关性标注。

输入：tools/eval_queries.json（query + 初始 rel）
输出：tools/eval_queries_labeled.json（rel = LLM 判为 2/3 的段落）

只用于评估，不写知识库。LLM 标注有噪声，抽样人工复核。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402
import kb_eval as ke  # noqa: E402

ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"
KEY_ENV = "OPENCODE_GO_API_KEY"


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


def call(model: str, key: str, prompt: str) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1600, "reasoning_effort": "low"}
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 "User-Agent": kb.UA, "x-opencode-session": str(uuid.uuid4())},
        method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.loads(r.read())
    txt = d["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return {}
    return json.loads(m.group(0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--pool", type=int, default=40)
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--min-score", type=int, default=2)
    args = ap.parse_args()

    key = read_key(KEY_ENV)
    if not key:
        print(f"✗ 没有 {KEY_ENV}")
        return 2
    cases = ke.load_cases(None)
    con = kb.connect(Path(kb.DEFAULT_DB).resolve())
    kb.load_jieba_terms(con)

    tasks = []
    for case in cases:
        q = case["q"]
        lists = [
            kb.search_fts(con, "fts_jieba", q, 20),
            kb.search_fts(con, "fts_bigram", q, 20),
            kb.search_vector(con, kb.DEFAULT_EMBED_ENDPOINT, key, "qwen3-embedding-8b", 1024, q, 20),
        ]
        fused = [u for u, _ in ke.rrf(lists[0], lists[1])[:20]]
        uids = []
        for u in list(case["rel"]) + fused + [u for a in lists for u, _ in a]:
            if u not in uids:
                uids.append(u)
        uids = uids[:args.pool]
        marks = ",".join("?" * len(uids))
        rows = con.execute(f"SELECT passage_uid, text FROM passages WHERE passage_uid IN ({marks})", uids).fetchall()
        texts = {r[0]: r[1] for r in rows}
        batches = [uids[i:i + args.batch] for i in range(0, len(uids), args.batch)]
        tasks.append({"q": q, "rel0": case["rel"], "uids": uids, "texts": texts, "batches": batches})
    con.close()

    def judge(t: dict, batch: list[str]) -> dict:
        lines = [f"[{j}] {t['texts'].get(u, '')[:600].replace(chr(10), ' ')}"
                 for j, u in enumerate(batch, 1)]
        prompt = ("你是旅行规划检索评估员。\n"
                  f"用户问题：{t['q']}\n\n"
                  "对每个候选段落打分：\n"
                  "0=完全无关或只提到地名；1=沾边但不能回答；2=有参考价值、能部分回答；3=能直接回答。\n"
                  "只输出 JSON：{\"scores\":{\"1\":3,\"2\":1}}\n\n" + "\n".join(lines))
        obj = call(args.model, key, prompt)
        scores = obj.get("scores") or {}
        return {u: int(scores.get(str(j), 0)) for j, u in enumerate(batch, 1)}

    def work(t: dict) -> dict:
        graded = {}
        for b in t["batches"]:
            graded.update(judge(t, b))
        rel = [u for u in t["uids"] if graded.get(u, 0) >= args.min_score]
        for u in t["rel0"]:
            if u not in rel:
                rel.append(u)
        return {"query": t["q"], "rel": rel, "graded": graded}

    out = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(work, t): t for t in tasks}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                out.append(f.result())
            except Exception as e:  # noqa: BLE001
                print("  ✗", type(e).__name__, e)
            if i % 5 == 0:
                print(f"  judged {i}/{len(tasks)}", flush=True)

    out.sort(key=lambda x: x["query"])
    Path("tools/eval_queries_labeled.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完成 {len(out)} 条 → tools/eval_queries_labeled.json")
    for r in out[:5]:
        print(r["query"], "rel", len(r["rel"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
