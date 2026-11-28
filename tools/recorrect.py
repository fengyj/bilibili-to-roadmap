#!/usr/bin/env python3
"""recorrect.py — 热词表修正后，重跑一次纠错链（**不重跑 ASR、不下载视频**）。

背景：llm_pass 的硬校验只认"热词表里的写法"，而热词曾经被整条合集共用（82 条共用一套云南词表），
所以很多正确的专名纠错被拒。热词修正后重跑一遍 llm_pass + correct_apply 可以捞出这些。

安全措施：
- 每个视频先存快照 `_audit/snapre2_<ts>.srt/.jsonl`，回滚只认快照
- 只应用 valid 且 level ≥ M 的 ops（沿用 correct_apply 全部硬闸）
- 逐条写 stats 到 logs/recorrect.tsv（改动行数 / 应用条数），改动突然变多的视频可人工复核

用法：
    python tools/recorrect.py --root 'subtitles/开元心旅行/国内景区点评'
    python tools/recorrect.py --root ... --limit 3      # 先试 3 条
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
PROJ = TOOLS.parent


def srt_rows(p: Path) -> list[str]:
    out = []
    for blk in re.split(r"\n\s*\n", p.read_text(encoding="utf-8").strip()):
        ls = blk.strip().splitlines()
        if len(ls) >= 3 and "-->" in ls[1]:
            out.append(" ".join(ls[2:]))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=2.0)
    ap.add_argument("--stats", default=str(PROJ / "logs" / "recorrect.tsv"))
    a = ap.parse_args()

    dirs = sorted(p.parent for p in Path(a.root).rglob("metadata.json"))
    if a.limit:
        dirs = dirs[:a.limit]
    st = Path(a.stats)
    if not st.exists():
        st.write_text("time\tbvid\trows_before\tafter\tchanged\tops\tsec\n", encoding="utf-8")
    print(f"待处理 {len(dirs)} 条", flush=True)

    for i, d in enumerate(dirs, 1):
        m = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        srt = next((p for p in d.glob("*.srt") if "ai-en" not in p.name), None)
        hw = d / "_audit" / "hotwords.txt"
        if not srt:
            print(f"[{i}/{len(dirs)}] 跳过（无字幕）{d.name[:30]}", flush=True)
            continue
        ts = time.strftime("%Y%m%d-%H%M%S")
        before = srt_rows(srt)
        shutil.copy2(srt, d / "_audit" / f"snapre2_{ts}.srt")
        jl = next((p for p in d.glob("*.jsonl")), None)
        if jl:
            shutil.copy2(jl, d / "_audit" / f"snapre2_{ts}.jsonl")
        print(f"[{i}/{len(dirs)}] {m.get('title','')[:34]}", flush=True)
        t0 = time.time()
        cmd = [sys.executable, str(TOOLS / "llm_pass.py"), "--dir", str(d)]
        if hw.exists():
            cmd += ["--hotwords-file", str(hw)]
        r1 = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        ops = d / "_audit" / "llm" / "llm_corrections.json"
        n_ops = 0
        if ops.exists():
            try:
                n_ops = len(json.loads(ops.read_text(encoding="utf-8")).get("ops") or [])
            except Exception:
                n_ops = 0
        r2 = subprocess.run([sys.executable, str(TOOLS / "correct_apply.py"), "--dir", str(d),
                             "--ops", str(ops), "--min-level", "M"],
                            capture_output=True, text=True, timeout=900)
        after = srt_rows(srt) if srt.exists() else []
        changed = sum(1 for x, y in zip(before, after) if x != y) + abs(len(before) - len(after))
        sec = time.time() - t0
        tail = (r2.stdout or "").strip().splitlines()
        mark = next((l for l in tail if "候选" in l), "")
        print(f"    改 {changed} 行 / ops {n_ops} / {sec:.0f}s {mark[:60]}", flush=True)
        with st.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')}\t{m.get('bvid')}\t{len(before)}\t{len(after)}\t"
                    f"{changed}\t{n_ops}\t{sec:.0f}\n")
        time.sleep(a.sleep)
    print("完成", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
