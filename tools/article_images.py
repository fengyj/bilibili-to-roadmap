#!/usr/bin/env python3
"""article_images.py — 下载专栏图片并用视觉模型生成旅行规划描述。

产物（每篇文章目录）：
  images/001.jpg ...
  article_images.jsonl   # 每行 media_id/description/value/confidence/...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shots_vision as SV  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"
REFERER = "https://www.bilibili.com/"


def log(msg: str) -> None:
    print(msg, flush=True)


def download(url: str, dest: Path) -> None:
    url = url.replace("http://", "https://", 1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):
        p = subprocess.run(
            ["curl", "-sL", "--max-time", "60", "-A", UA, "-H", f"Referer: {REFERER}",
             "-o", str(dest), url], capture_output=True)
        if p.returncode == 0 and dest.exists() and dest.stat().st_size > 1000:
            return
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"下载失败：{url}")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="articles/开元心旅行")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    key = SV.read_key(SV.DEFAULT_KEY_ENV)
    if not key:
        print(f"✗ 没有 {SV.DEFAULT_KEY_ENV}")
        return 2

    dirs = sorted([p.parent for p in Path(args.root).glob("*/metadata.json")])
    tasks = []
    for d in dirs:
        meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        urls = json.loads((d / "image_urls.json").read_text(encoding="utf-8")) if (d / "image_urls.json").exists() else []
        if not urls:
            continue
        out = d / "article_images.jsonl"
        old = {}
        if out.exists() and not args.force:
            for line in out.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    old[r.get("index")] = r
        for idx, url in enumerate(urls, 1):
            if idx in old and not args.force:
                continue
            tasks.append((d, meta, idx, url))
    if args.limit:
        tasks = tasks[:args.limit]
    log(f"待处理 {len(tasks)} 张图片")

    def work(task):
        d, meta, idx, url = task
        suffix = ".png" if ".png" in url.lower() else ".jpg"
        local = d / "images" / f"{idx:03d}{suffix}"
        if args.force or not local.exists():
            download(url, local)
        sh = sha256(local)
        b64, mime, w, h = SV.load_image_b64(local, max_side=1600)
        obj, usage, dt = SV.call_vision(SV.DEFAULT_ENDPOINT, key, SV.DEFAULT_MODEL,
                                        b64, mime, 1400)
        cost = float(usage.get("cost") or 0)
        return {
            "index": idx,
            "media_id": f"BILI:article:{meta['id']}:img:{idx:03d}",
            "source_id": f"BILI:article:{meta['id']}",
            "url": meta.get("url") or meta.get("opus_url") or "",
            "image_url": url,
            "local_path": str(local.resolve().relative_to(Path.cwd().resolve())),
            "description": obj["description"],
            "value": obj["value"],
            "confidence": obj["confidence"],
            "uncertain": obj.get("uncertain") or [],
            "image_sha256": sh,
            "image_wh": [w, h],
            "model": SV.DEFAULT_MODEL,
            "prompt_version": "article-image-v1",
            "tokens": {"input": int(usage.get("prompt_tokens") or 0),
                       "output": int(usage.get("completion_tokens") or 0)},
            "cost": cost,
            "created_at": SV.now(),
            "latency_s": round(dt, 1),
        }

    results = {}
    cost = 0.0
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {ex.submit(work, t): t for t in tasks}
        for i, f in enumerate(as_completed(futs), 1):
            d, meta, idx, url = futs[f]
            try:
                r = f.result()
                results.setdefault(d, {})[idx] = r
                cost += r["cost"]
                log(f"  ✓ {d.name[:28]}/{idx:03d} value={r['value']} ${r['cost']:.6f}")
            except Exception as e:  # noqa: BLE001
                log(f"  ✗ {d.name[:28]}/{idx:03d} {type(e).__name__}: {e}")
            if i % 10 == 0:
                log(f"  {i}/{len(tasks)}")

    for d, by_idx in results.items():
        out = d / "article_images.jsonl"
        existing = {}
        if out.exists():
            for line in out.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    existing[r.get("index")] = r
        existing.update(by_idx)
        with out.open("w", encoding="utf-8") as f:
            for idx in sorted(existing):
                f.write(json.dumps(existing[idx], ensure_ascii=False) + "\n")
    log(f"完成：{sum(len(v) for v in results.values())} 张，成本 ${cost:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
