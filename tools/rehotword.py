#!/usr/bin/env python3
"""rehotword.py — 给已处理过的视频按"自己的"标题/简介/tags 重新生成热词表。

为什么需要：bili_subs 的 auto_hotwords() 曾把结果写回 args.hotwords，而它的"是否已有热词"
守卫也读同一个字段 → 单进程跑合集时只有第一条生成，后续全部沿用（实测 82 条共用一个云南词表）。

本脚本只做两件事，**不下载视频、不重跑 ASR**：
  1 用 yt-dlp --dump-json 取该视频的 description/tags（1 次轻量请求，可 --cache 复用）
  2 调 hotwords_gen.py 生成该视频专属热词 → _audit/hotwords.txt，并回写 metadata.json

用法：
    python tools/rehotword.py --root 'subtitles/开元心旅行/国内景区点评' --only-stale
    python tools/rehotword.py --dir <单个视频目录>
    python tools/rehotword.py --root ... --dry-run     # 只列出要处理谁
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
META_CACHE = Path(__file__).resolve().parents[1] / "subtitles" / ".cache" / "video_meta.json"


def load_cache() -> dict:
    try:
        d = json.loads(META_CACHE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_cache(c: dict) -> None:
    META_CACHE.parent.mkdir(parents=True, exist_ok=True)
    META_CACHE.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")


def fetch_desc_tags(url: str, cache: dict, log, cookies: str) -> tuple[str, list[str]]:
    bvid = re.search(r"(BV[0-9A-Za-z]{10})", url or "")
    bvid = bvid.group(1) if bvid else ""
    hit = cache.get(bvid) or {}
    if hit.get("desc") is not None:
        return hit.get("desc") or "", list(hit.get("tags") or [])
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress", "--dump-json",
           "--skip-download"]
    if cookies and Path(os.path.expanduser(cookies)).exists():
        cmd += ["--cookies", os.path.expanduser(cookies)]
    cmd.append(url)
    rc, out, err = (lambda p: (p.returncode, p.stdout, p.stderr))(
        subprocess.run(cmd, capture_output=True, text=True, timeout=180))
    if rc != 0 or not out.strip():
        log(f"    元数据失败：{(err or out).strip()[-160:]}")
        return "", []
    try:
        d = json.loads(out)
    except Exception:
        return "", []
    desc = d.get("description") or ""
    tags = list(d.get("tags") or [])
    if bvid:
        cache[bvid] = {**hit, "title": d.get("title"), "duration": d.get("duration"),
                       "upload_date": d.get("upload_date"), "desc": desc, "tags": tags,
                       "ts": hit.get("ts") or time.time(), "meta_ts": time.time()}
        save_cache(cache)
    return desc, tags


def gen_hotwords(title: str, desc: str, tags: list[str], up: str, coll: str, out: Path,
                 log, model: str) -> list[str]:
    cmd = [sys.executable, str(TOOLS / "hotwords_gen.py"), "--title", title, "--desc", desc,
           "--tags", ",".join(tags), "--up", up, "--collection", coll, "--out", str(out),
           "--model", model]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not out.exists():
        log(f"    热词生成失败：{(r.stderr or r.stdout).strip()[-200:]}")
        return []
    words = [l.strip() for l in out.read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.strip().startswith("#")]
    m = re.search(r"in (\d+) / out (\d+) token", r.stdout or "")
    log(f"    热词 {len(words)} 个" + (f"（token in {m.group(1)} / out {m.group(2)}）" if m else ""))
    return words


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", help="合集目录（其下每个子目录是一个视频）")
    ap.add_argument("--dir", help="单个视频目录")
    ap.add_argument("--only-stale", action="store_true",
                    help="只处理 hotwords 与合集内出现次数最多的那套完全相同的（被污染的）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--cookies", default="~/.cookies/bilibili.txt")
    ap.add_argument("--sleep", type=float, default=1.0)
    a = ap.parse_args()

    dirs: list[Path] = []
    if a.dir:
        dirs = [Path(a.dir)]
    elif a.root:
        dirs = sorted(p.parent for p in Path(a.root).rglob("metadata.json"))
    else:
        ap.error("要给 --root 或 --dir")
    metas = {}
    for d in dirs:
        try:
            metas[d] = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        except Exception:
            pass
    dirs = [d for d in dirs if d in metas]

    # 找出被污染的：与出现次数最多的那套热词完全相同的 dir
    from collections import Counter
    cnt = Counter(tuple(m.get("hotwords") or []) for m in metas.values())
    top = cnt.most_common(1)[0] if cnt else ((), 0)
    stale = {d for d, m in metas.items() if tuple(m.get("hotwords") or []) == top[0]}
    if a.only_stale and top[1] > 1:
        dirs = [d for d in dirs if d in stale]
        print(f"共用同一套热词的 {top[1]} 条里，本次处理 {len(dirs)} 条")
    print(f"待处理 {len(dirs)} 条")
    if a.dry_run:
        for d in dirs[:20]:
            print("  ", d.name[:50], "|", len(metas[d].get("hotwords") or []), "词")
        return 0

    cache = load_cache()
    ok = fail = 0
    for i, d in enumerate(dirs, 1):
        m = metas[d]
        title = m.get("title") or d.name
        print(f"[{i}/{len(dirs)}] {title[:40]}", flush=True)
        desc, tags = fetch_desc_tags(m.get("url") or f"https://www.bilibili.com/video/{m.get('bvid')}",
                                     cache, print, a.cookies)
        if not (desc or tags):
            print("    跳过：拿不到简介/标签")
            fail += 1
            continue
        out = d / "_audit" / "hotwords.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        words = gen_hotwords(title, desc, tags, m.get("uploader") or "", m.get("collection") or "",
                             out, print, a.model)
        if not words:
            fail += 1
            continue
        m["hotwords"] = words
        m["hotwords_source"] = "llm:title+desc+tags（rehotword 重生成）"
        m["hotwords_regenerated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        (d / "metadata.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
        ok += 1
        time.sleep(a.sleep)
    print(f"完成：成功 {ok} / 失败 {fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
