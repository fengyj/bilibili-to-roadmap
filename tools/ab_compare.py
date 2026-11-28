#!/usr/bin/env python3
"""ab_compare.py — 对齐两个引擎的转写，找出“分歧窗口”，给融合/纠错做定位。

用法：
    python3 tools/ab_compare.py --a A.paraformer.jsonl --b B.whisper.jsonl \
        [--ai-en subtitle.ai-en.srt] [--window 8] [--out ab_report.md]

输入支持两种格式：
  - bili_subs 的 jsonl：每行 {"start","end","text",...}
  - asr_funasr.py 的 json：{"segments":[{"start","end","text"}]}

输出：一份 markdown 报告（一致/小异/分歧计数 + 分歧窗口明细，附同时间窗的 ai-en）。
一致度 ≥0.85 视为一致（不进 LLM），0.6–0.85 小异，<0.6 分歧。
分歧窗口才是值得让模型/OCR 看的少数地方，其它不用花 token。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
from pathlib import Path

PUNCT = re.compile(r"[\s，。、？！；：,.?!;:\"'“”‘’（）()《》\-—…~·]+")


def norm(s: str) -> str:
    return PUNCT.sub("", s or "")


def load(path: Path) -> list[tuple[float, float, str]]:
    raw = path.read_text(encoding="utf-8").strip()
    # 先试单个 JSON（asr_funasr.py 的输出），失败再按 jsonl 逐行读
    try:
        d = json.loads(raw)
        segs = d.get("segments") or []
        return [(float(s["start"]), float(s["end"]), s.get("text", "")) for s in segs]
    except json.JSONDecodeError:
        out = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            out.append((float(r["start"]), float(r["end"]), r.get("text", "")))
        return out


def load_srt(path: Path) -> list[tuple[float, float, str]]:
    out = []
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace").strip())
    for blk in blocks:
        lines = [x for x in blk.strip().splitlines() if x.strip()]
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        a, b = [x.strip() for x in lines[1].split("-->")]

        def sec(t: str) -> float:
            t = t.replace(".", ",")
            h, m, rest = t.split(":")
            s, ms = rest.split(",")
            return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

        out.append((sec(a), sec(b), " ".join(lines[2:]).strip()))
    return out


def window_text(segs, t0: float, t1: float) -> str:
    """按时间重叠比例截取段内文字。

    paraformer 的段可以横跨 10–15 秒，直接整段塞进每个窗口会造成重复文本、
    把相似度算虚高；这里按时间占比切字符（近似，但足够做“一致性”判断）。
    """
    out = []
    for s, e, t in segs:
        ov = min(e, t1) - max(s, t0)
        if ov <= 0:
            continue
        if e - s <= 0.01:
            out.append(t)
            continue
        a = (max(s, t0) - s) / (e - s)
        b = (min(e, t1) - s) / (e - s)
        i, j = int(len(t) * a), int(len(t) * b)
        j = max(j, i + 1)
        out.append(t[i:j])
    return "".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True, help="引擎 A（建议 paraformer）")
    ap.add_argument("--b", required=True, help="引擎 B（建议 whisper）")
    ap.add_argument("--ai-en", default=None)
    ap.add_argument("--window", type=float, default=8.0)
    ap.add_argument("--out", default="ab_report.md")
    ap.add_argument("--max-list", type=int, default=60, help="报告里最多列多少个分歧窗口")
    args = ap.parse_args()

    A, B = load(Path(args.a)), load(Path(args.b))
    EN = load_srt(Path(args.ai_en)) if args.ai_en else []
    total = max([e for _, e, _ in A + B] or [0])
    windows = []
    t = 0.0
    while t < total:
        t1 = t + args.window
        ta, tb = norm(window_text(A, t, t1)), norm(window_text(B, t, t1))
        if not ta and not tb:
            t = t1
            continue
        ratio = difflib.SequenceMatcher(None, ta, tb).ratio() if ta and tb else 0.0
        kind = "agree" if ratio >= 0.85 else ("minor" if ratio >= 0.6 else "disagree")
        windows.append({
            "t0": round(t, 1), "t1": round(t1, 1), "ratio": round(ratio, 2), "kind": kind,
            "a": window_text(A, t, t1), "b": window_text(B, t, t1),
            "en": window_text(EN, t - 2, t1 + 2) if EN else "",
        })
        t = t1

    cnt = {k: sum(1 for w in windows if w["kind"] == k) for k in ("agree", "minor", "disagree")}
    lines = ["# A/B 引擎一致性报告", "",
             f"- A：`{Path(args.a).name}`（{len(A)} 段）",
             f"- B：`{Path(args.b).name}`（{len(B)} 段）",
             f"- 时间窗 {args.window:.0f}s，共 {len(windows)} 窗",
             f"- 一致 {cnt['agree']}（{cnt['agree']/max(1,len(windows))*100:.0f}%）· "
             f"小异 {cnt['minor']} · **分歧 {cnt['disagree']}**"
             + ("· 有 ai-en 参考" if EN else "· 无 ai-en"),
             "", "分歧窗口（这些才值得交给模型裁决/OCR）：", ""]
    shown = 0
    for w in windows:
        if w["kind"] == "agree":
            continue
        if shown >= args.max_list:
            break
        shown += 1
        mm, ss = divmod(int(w["t0"]), 60)
        lines += [f"### {mm:02d}:{ss:02d}–{int(w['t1'])//60:02d}:{int(w['t1'])%60:02d} 相似度 {w['ratio']}（{w['kind']}）",
                  f"- A(paraformer)：{w['a']}",
                  f"- B(whisper)   ：{w['b']}"]
        if w["en"]:
            lines.append(f"- ai-en         ：{w['en'][:200]}")
        lines.append("")
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")

    keep = Path(args.out).with_suffix(".json")
    keep.write_text(json.dumps({"summary": cnt, "windows": windows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[ab] 一致 {cnt['agree']} / 小异 {cnt['minor']} / 分歧 {cnt['disagree']} → {args.out}")
    print(f"     明细 JSON：{keep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
