#!/usr/bin/env python3
"""按 ct-punc 的段末判定收敛 LLM 标点结果（只去掉不该有的段末「。？！」）。

用法: python tools/trim_tail.py --root <项目根>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repunct_llm as R  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    a = ap.parse_args()
    total = 0
    for vdir in sorted(Path(a.root).glob("subtitles/*/*/*")):
        gp = vdir / "_audit" / "repunct_ctpunc.json"
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        if not (gp.exists() and srt):
            continue
        rows = R.load_rows(srt)
        guard = json.loads(gp.read_text(encoding="utf-8"))
        if len(rows) != len(guard):
            print(f"  {vdir.name[:30]:32s} 行数不一致（{len(rows)}/{len(guard)}），跳过")
            continue
        n = 0
        for i, r in enumerate(rows):
            if r["text"][-1:] in R.KEEP_TAIL and not (guard[i] and guard[i] in R.KEEP_TAIL):
                r["text"] = r["text"][:-1].rstrip()
                n += 1
        if n:
            with srt.open("w", encoding="utf-8") as f:
                for i, r in enumerate(rows, 1):
                    f.write(f"{i}\n{R.srt_ts(r['start'])} --> {R.srt_ts(r['end'])}\n{r['text']}\n\n")
            meta = json.loads((vdir / "metadata.json").read_text(encoding="utf-8"))
            bvid = meta.get("bvid") or ""
            jp = vdir / f"{srt.stem}.jsonl"
            with jp.open("w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps({**r, "t": int(r["start"]),
                                        "url": f"https://www.bilibili.com/video/{bvid}?t={int(r['start'])}" if bvid else ""},
                                       ensure_ascii=False) + "\n")
        total += n
        print(f"  {vdir.name[:30]:32s} 去掉段末硬标点 {n} 处")
    print(f"合计 {total} 处")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
