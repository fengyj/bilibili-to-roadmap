#!/usr/bin/env python3
"""shots_vision.py — 给 snap/*.jpg 生成“旅行规划可用”的画面描述。

写入：
  snap/shots.jsonl   每条增加 vision: {description, value, confidence, uncertain, ...}
  snap/shots.md      人读索引（含价值、描述、完整解读）

幂等键：(image_sha256, model, prompt_version)。已有且一致 → 跳过。

用法：
  uv run python tools/shots_vision.py --sample 20 --dry-run
  uv run python tools/shots_vision.py --sample 20
  uv run python tools/shots_vision.py --all --concurrency 6
  uv run python tools/shots_vision.py --dir "subtitles/.../某视频" --force

只处理 shots.jsonl 里引用且文件存在的图片；孤儿图片不动。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"
DEFAULT_KEY_ENV = "OPENCODE_GO_API_KEY"
PROMPT_VERSION = "shot-vision-v1"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"

# 价格（美元/百万 token），仅用于 API 没返回 cost 时估算
PRICES = {
    "gpt-6-luna": (0.10, 0.50),
    "deepseek-v4.1-flash": (0.15, 0.60),
    "qwen3.8-flash": (0.15, 0.47),
}

PROMPT = """你是旅行规划资料提取器。只根据画面中可见的内容，写一段 300-600 字的中文描述，供旅行规划 agent 检索使用。

要求：
1. 第一句说明画面类型和主体：哪个景区/城市，是地图、表格、政策、路线图还是口播画面。
2. 写清对规划有用的信息：地点、路线顺序、时长、交通方式、价格、开放时间、限制条件、适合人群（仅画面明确写的）。
3. 表格要写清有哪几列/几行、关键内容和数字，不要只写“对比表”。
4. 地图要写方向、站点、路线顺序、距离或车程、图例。
5. 保留画面中的关键原文词：地名、景点名、价格、时间、表头。
6. 不写“这张图展示了”“可以看出”等废话；不补画面外的知识。
7. 看不到或模糊的信息写进 uncertain，不要猜。
8. 不要输出 summary、key_points、visible_text。

只输出严格 JSON：
{"description":"...","value":0,"confidence":0.0,"uncertain":["..."]}
value 取值：0=纯风景/转场/无信息，1=口播带地名，2=有参考价值的清单/地图，3=可直接用于排行程的表格/价格/政策/路线图。"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_key(name: str) -> str:
    key = os.environ.get(name, "")
    if key:
        return key
    for p in (Path.home() / ".hermes/.env", Path.home() / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_image_b64(path: Path, max_side: int = 1920, quality: int = 88) -> tuple[str, str, int, int]:
    """返回 (base64, mime, width, height)。过大时等比缩到 max_side。"""
    from PIL import Image
    img = Image.open(path)
    w, h = img.size
    resized = False
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        w, h = img.size
        resized = True
    if resized or path.suffix.lower() not in (".jpg", ".jpeg"):
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=quality)
        data = buf.getvalue()
    else:
        data = path.read_bytes()
    return base64.b64encode(data).decode(), "image/jpeg", w, h


def parse_json(text: str) -> dict:
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no json object")
    obj = json.loads(s[i:j + 1])
    desc = obj.get("description")
    if not isinstance(desc, str) or len(desc.strip()) < 60:
        raise ValueError("description too short")
    obj["description"] = re.sub(r"\s+", " ", desc).strip()
    v = int(obj.get("value", -1))
    if not 0 <= v <= 3:
        raise ValueError("bad value")
    obj["value"] = v
    try:
        obj["confidence"] = max(0.0, min(1.0, float(obj.get("confidence", 0.5))))
    except Exception:
        obj["confidence"] = 0.5
    unc = obj.get("uncertain") or []
    obj["uncertain"] = [str(x).strip() for x in unc if str(x).strip()][:10]
    return obj


def call_vision(endpoint: str, key: str, model: str, b64: str, mime: str,
                max_tokens: int) -> tuple[dict, dict, float]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]}],
        "max_tokens": max_tokens,
        "reasoning_effort": "low",
    }
    last = None
    for attempt in range(5):
        req = urllib.request.Request(
            endpoint, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                     "User-Agent": UA, "x-opencode-session": str(uuid.uuid4())},
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=240) as r:
                d = json.loads(r.read())
            txt = d["choices"][0]["message"].get("content") or ""
            obj = parse_json(txt)
            return obj, d.get("usage") or {}, time.time() - t0
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 529) or attempt == 4:
                raise
            wait = min(90, 5 * (2 ** attempt))
            print(f"    ⚠ HTTP {e.code}，{wait}s 后重试（{attempt + 1}/4）", flush=True)
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 4:
                raise
            wait = min(30, 3 * (2 ** attempt))
            print(f"    ⚠ {type(e).__name__}，{wait}s 后重试（{attempt + 1}/4）", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"vision 失败：{last}")


def load_rows(vdir: Path) -> list[dict]:
    p = vdir / "snap" / "shots.jsonl"
    rows = []
    if not p.exists():
        return rows
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def save_rows(vdir: Path, rows: list[dict]) -> None:
    p = vdir / "snap" / "shots.jsonl"
    tmp = p.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(p)


def _fmt_t(t: float) -> str:
    t = int(t or 0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def write_md(vdir: Path, rows: list[dict]) -> None:
    rows = sorted(rows, key=lambda r: float(r.get("t") or 0))
    lines = ["# 截图索引", "",
             "| # | 时间 | 来源 | 类型 | 字数 | 价值 | 描述 | 文件 |",
             "|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        mm_ss = _fmt_t(r.get("t") or 0)
        link = f"[{mm_ss}]({r['url']})" if r.get("url") else mm_ss
        src = "cue" if str(r.get("kind", "")).startswith("cue") else "ocr"
        vis = r.get("vision") or {}
        val = vis.get("value")
        desc = (vis.get("description") or "").replace("|", "／")
        short = desc[:70] + ("…" if len(desc) > 70 else "")
        lines.append(f"| {i} | {link} | {src} | {r.get('kind','')} | {r.get('chars',0)} | "
                     f"{'' if val is None else val} | {short} | {r.get('file','')} |")
    detail = []
    for r in rows:
        vis = r.get("vision") or {}
        if not vis.get("description"):
            continue
        detail += ["", f"### {r.get('file','')} · {_fmt_t(r.get('t') or 0)} · 价值 {vis.get('value')}"]
        detail.append("")
        detail.append(vis["description"])
        if vis.get("uncertain"):
            detail.append("")
            detail.append("- 不确定：" + "；".join(vis["uncertain"]))
    if detail:
        lines += ["", "## 画面解读"] + detail
    lines.append("")
    (vdir / "snap" / "shots.md").write_text("\n".join(lines), encoding="utf-8")


def select_sample(rows: list[dict], n: int) -> list[dict]:
    """按类型配额 + 目录均匀取样，覆盖不同视频和画面类型。"""
    buckets: dict[str, list[dict]] = {"card-table": [], "card-text": [], "other": []}
    for r in rows:
        k = str(r.get("kind") or "")
        buckets["card-table" if k == "card-table" else
                "card-text" if k == "card-text" else "other"].append(r)

    quotas = {
        "card-table": max(1, round(n * 0.4)),
        "card-text": max(1, round(n * 0.5)),
    }
    quotas["other"] = max(0, n - sum(quotas.values()))

    def pick(bucket: list[dict], k: int) -> list[dict]:
        by_dir: dict[str, list[dict]] = {}
        for r in bucket:
            by_dir.setdefault(r.get("_dir", ""), []).append(r)
        dirs = sorted(by_dir)
        if not dirs or k <= 0:
            return []
        if len(dirs) <= k:
            chosen = dirs
        else:
            chosen = [dirs[round(i * (len(dirs) - 1) / (k - 1))] for i in range(k)]
        return [by_dir[d][0] for d in chosen if by_dir[d]]

    out: list[dict] = []
    seen: set[str] = set()
    for name in ("card-table", "card-text", "other"):
        for r in pick(buckets[name], quotas[name]):
            key = r.get("_dir", "") + "/" + str(r.get("file"))
            if key not in seen:
                seen.add(key)
                out.append(r)
    # 不足时从剩余行补齐
    if len(out) < n:
        for r in rows:
            key = r.get("_dir", "") + "/" + str(r.get("file"))
            if key not in seen:
                seen.add(key)
                out.append(r)
            if len(out) >= n:
                break
    return out[:n]


def main() -> int:
    ap = argparse.ArgumentParser(description="给截图生成旅行规划描述")
    ap.add_argument("--root", default="subtitles")
    ap.add_argument("--dir", default=None, help="只处理一个视频目录")
    ap.add_argument("--all", action="store_true", help="处理 root 下全部")
    ap.add_argument("--sample", type=int, default=0, help="跨视频抽样 N 张（验收用）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 张")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    ap.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--max-tokens", type=int, default=1400)
    ap.add_argument("--max-side", type=int, default=1920)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not args.dir and not args.all and not args.sample:
        ap.error("指定 --dir / --all / --sample")

    root = Path(args.root).resolve()
    if args.dir:
        vdirs = [Path(args.dir).resolve()]
    else:
        vdirs = sorted({p.parent.parent for p in root.rglob("snap/shots.jsonl")})

    tasks = []
    skipped = 0
    for vdir in vdirs:
        rows = load_rows(vdir)
        for idx, r in enumerate(rows):
            fp = vdir / "snap" / str(r.get("file") or "")
            if not fp.exists():
                continue
            sh = sha256_file(fp)
            old = r.get("vision") or {}
            if (not args.force and old.get("image_sha256") == sh
                    and old.get("model") == args.model
                    and old.get("prompt_version") == PROMPT_VERSION
                    and old.get("description")):
                skipped += 1
                continue
            r["_dir"] = str(vdir)
            r["_idx"] = idx
            r["_path"] = str(fp)
            r["_sha"] = sh
            tasks.append(r)

    if args.sample:
        tasks = select_sample(tasks, args.sample)
    elif args.limit:
        tasks = tasks[:args.limit]

    print(f"待处理 {len(tasks)} 张；跳过已完成 {skipped} 张；模型 {args.model}")
    if args.dry_run:
        for t in tasks[:10]:
            print("  ", t["_dir"] + "/" + t["file"])
        return 0

    key = read_key(args.key_env)
    if not key:
        print(f"✗ 没有 {args.key_env}")
        return 2

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    logdir = Path("logs/shots").resolve()
    logdir.mkdir(parents=True, exist_ok=True)
    logfh = (logdir / f"run-{run_id}.log").open("a", encoding="utf-8")
    manfh = (logdir / "manifest.jsonl").open("a", encoding="utf-8")

    def log(msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        logfh.write(line + "\n")
        logfh.flush()

    total_cost = 0.0
    ok = fail = 0
    t0 = time.time()
    pending: dict[str, int] = {}
    grouped: dict[str, list[dict]] = {}
    for t in tasks:
        pending[t["_dir"]] = pending.get(t["_dir"], 0) + 1

    def work(t: dict) -> tuple[dict, dict, dict]:
        b64, mime, w, h = load_image_b64(Path(t["_path"]), args.max_side)
        obj, usage, dt = call_vision(args.endpoint, key, args.model, b64, mime, args.max_tokens)
        inp = int(usage.get("prompt_tokens") or 0)
        out = int(usage.get("completion_tokens") or 0)
        cost = float(usage.get("cost") or 0)
        if not cost:
            pin, pout = PRICES.get(args.model, (0.0, 0.0))
            cost = inp / 1e6 * pin + out / 1e6 * pout
        vis = {
            **obj,
            "model": args.model,
            "prompt_version": PROMPT_VERSION,
            "image_sha256": t["_sha"],
            "image_wh": [w, h],
            "tokens": {"input": inp, "output": out},
            "cost": round(cost, 8),
            "created_at": now(),
            "latency_s": round(dt, 1),
        }
        return t, vis, usage

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
            futs = {ex.submit(work, t): t for t in tasks}
            for fut in as_completed(futs):
                t = futs[fut]
                try:
                    tt, vis, usage = fut.result()
                    rows = grouped.setdefault(tt["_dir"], load_rows(Path(tt["_dir"])))
                    rows[tt["_idx"]]["vision"] = vis
                    total_cost += vis["cost"]
                    ok += 1
                    log(f"  ✓ {Path(tt['_dir']).name[:32]}/{tt['file']} value={vis['value']} "
                        f"{vis['tokens']['input']}+{vis['tokens']['output']} ${vis['cost']:.6f}")
                    manfh.write(json.dumps({"at": now(), "dir": tt["_dir"], "file": tt["file"],
                                            "status": "ok", "value": vis["value"],
                                            "cost": vis["cost"], **vis["tokens"]},
                                           ensure_ascii=False) + "\n")
                    manfh.flush()
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    log(f"  ✗ {Path(t['_dir']).name[:32]}/{t['file']} {type(e).__name__}: {e}")
                    manfh.write(json.dumps({"at": now(), "dir": t["_dir"], "file": t["file"],
                                            "status": "failed", "error": str(e)},
                                           ensure_ascii=False) + "\n")
                    manfh.flush()
                finally:
                    d = t["_dir"]
                    pending[d] -= 1
                    if pending[d] == 0 and d in grouped:
                        save_rows(Path(d), grouped.pop(d))
                        write_md(Path(d), load_rows(Path(d)))
    finally:
        for d, rows in grouped.items():
            save_rows(Path(d), rows)
            write_md(Path(d), rows)

    log(f"完成：ok {ok} / failed {fail} / skipped {skipped} / 成本 ${total_cost:.4f} / {time.time()-t0:.0f}s")
    logfh.close()
    manfh.close()
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
