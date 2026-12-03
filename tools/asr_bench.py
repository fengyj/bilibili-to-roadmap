#!/usr/bin/env python3
"""asr_bench.py — 用已有 ai-zh 字幕当参考，对比各 ASR 引擎的 CER。

用法：
  uv run python tools/asr_bench.py --sample 10 --engines paraformer,sensevoice
  uv run python tools/asr_bench.py --bvids BV1xx,BV1yy --engines paraformer,qwen3-asr-0.6b

只下载音频（不下视频），跑完删除；需要 cookie（有 ai-zh 的视频一般也需要登录才拿得到，
这里只是为了能正常取流）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COOKIE = Path.home() / ".cookies/bilibili.txt"
PUNCT = re.compile(r"[\s，。、；：？！“”‘’（）《》【】—…·,.;:?!\"'()\[\]<>/\\|~`@#$%^&*_+=－-]+")
CACHE = Path(tempfile.gettempdir()) / "asr_bench_cache"

DEFAULT_ENGINES = "paraformer,nano"


def log(m: str) -> None:
    print(m, flush=True)


def norm(s: str) -> str:
    return PUNCT.sub("", s).lower()


def lev(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def srt_text(p: Path) -> str:
    out = []
    for blk in p.read_text(encoding="utf-8", errors="replace").split("\n\n"):
        lines = [x for x in blk.strip().splitlines() if x.strip()]
        if len(lines) >= 3 and "-->" in lines[1]:
            out.append(" ".join(lines[2:]))
    return " ".join(out)


def pick_videos(index: dict, n: int, minutes: tuple[int, int]) -> list[dict]:
    lo, hi = minutes[0] * 60, minutes[1] * 60
    cands = [v for v in index["videos"].values()
             if v.get("subtitle_source") == "ai-zh" and lo <= (v.get("duration_s") or 0) <= hi]
    # 按 UP 轮转取样，避免全是一个人的口音
    by_up: dict[str, list[dict]] = {}
    for v in cands:
        by_up.setdefault(v.get("uploader") or "", []).append(v)
    for lst in by_up.values():
        lst.sort(key=lambda x: x["bvid"])
    out, ups = [], sorted(by_up)
    i = 0
    while len(out) < n and any(by_up.values()):
        up = ups[i % len(ups)]
        i += 1
        if by_up[up]:
            out.append(by_up[up].pop(0))
    return out


def download_audio(bvid: str, work: Path, log_fn) -> Path | None:
    ck = work / "ck.txt"
    if not ck.exists():
        shutil.copy2(COOKIE, ck)
    out_tpl = str(work / "audio.%(ext)s")
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress",
           "--cookies", str(ck), "-f", "ba", "-o", out_tpl,
           f"https://www.bilibili.com/video/{bvid}"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        log_fn(f"    ✗ 下载失败：{(p.stderr or '').strip().splitlines()[-1][:120]}")
        return None
    files = [f for f in work.glob("audio.*") if f.suffix.lower() != ".wav"]
    return files[0] if files else None


def run_engine(py: str, wav: Path, engine: str, threads: int, out: Path) -> dict | None:
    cmd = [py, str(ROOT / "tools/asr_engine.py"), "--audio", str(wav),
           "--engine", engine, "--threads", str(threads), "--out", str(out)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()
        log(f"    ✗ {engine}: {tail[-1][:140] if tail else 'failed'}")
        return None
    return json.loads(out.read_text())


def main() -> int:
    ap = argparse.ArgumentParser(description="ASR 引擎 CER 对比（参考 = 已有 ai-zh 字幕）")
    ap.add_argument("--bvids", default="", help="逗号分隔的 BV 号；不给则自动取样")
    ap.add_argument("--sample", type=int, default=10, help="自动取样条数")
    ap.add_argument("--minutes", default="2-8", help="取样时长范围（分钟）")
    ap.add_argument("--engines", default=DEFAULT_ENGINES)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--funasr-python",
                    default=os.environ.get("FUNASR_PYTHON", str(Path.home() / ".venvs/asr-test/bin/python")))
    args = ap.parse_args()

    index = json.loads((ROOT / "subtitles/index.json").read_text(encoding="utf-8"))
    if args.bvids:
        picks = [index["videos"][b.strip()] for b in args.bvids.split(",") if b.strip()]
    else:
        lo, hi = (int(x) for x in args.minutes.split("-"))
        picks = pick_videos(index, args.sample, (lo, hi))
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    log(f"{len(picks)} 条视频 / 引擎 {engines}")

    results: dict[str, list[dict]] = {e: [] for e in engines}
    for i, v in enumerate(picks, 1):
        vdir = ROOT / "subtitles" / v["path"]
        srts = [p for p in vdir.glob("*.srt") if "ai-en" not in p.name]
        if not srts:
            log(f"  [{i}/{len(picks)}] 跳过（没有参考字幕）：{v['title'][:30]}")
            continue
        ref = norm(srt_text(srts[0]))
        dur = v.get("duration_s") or 0
        log(f"  [{i}/{len(picks)}] {v['bvid']} {dur:.0f}s {v['title'][:30]}")
        work = CACHE / v["bvid"]
        work.mkdir(parents=True, exist_ok=True)
        audio = next((f for f in work.glob("audio.*") if f.suffix.lower() != ".wav"), None)
        if audio is None:
            audio = download_audio(v["bvid"], work, log)
        if audio is None:
            continue
        wav = work / "asr16k.wav"
        if not wav.exists():
            sys.path.insert(0, str(ROOT / "tools"))
            import bili_subs as kb  # noqa: PLC0415
            wav = kb.to_wav16k(audio, work, lambda m: None)
        for eng in engines:
            out = work / f"{eng}.json"
            if out.exists():
                d = json.loads(out.read_text())
            else:
                d = run_engine(args.funasr_python, wav, eng, args.threads, out)
            if not d:
                continue
            cer = lev(ref, norm(d["text"])) / max(1, len(ref))
            rtf = (d["elapsed_s"] / dur) if dur else 0
            results[eng].append({"bvid": v["bvid"], "cer": cer, "rtf": rtf,
                                 "chars": len(norm(d["text"])), "ref_chars": len(ref)})
            log(f"      {eng:<18} CER {cer*100:5.2f}%  {rtf:4.2f}x")
        time.sleep(1)

    log("\n=== 汇总 ===")
    log(f"{'engine':<20}{'条数':>4}{'CER 中位':>10}{'CER 均值':>10}{'RTF 均值':>10}")
    for eng, rows in results.items():
        if not rows:
            log(f"{eng:<20}{0:>4}   （无结果）")
            continue
        cers = [r["cer"] for r in rows]
        log(f"{eng:<20}{len(rows):>4}{statistics.median(cers)*100:>9.2f}%"
            f"{statistics.mean(cers)*100:>9.2f}%"
            f"{statistics.mean(r['rtf'] for r in rows):>9.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
