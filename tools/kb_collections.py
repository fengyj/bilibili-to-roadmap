#!/usr/bin/env python3
"""collections.py — 已下载合集台账 + 新视频检查。

台账来自 `subtitles/index.json`（每个合集记了 source_url 与 bvid_list），不另存副本。

用法：
  uv run python tools/collections.py list          # 打印台账
  uv run python tools/collections.py list --md     # 同时写 subtitles/collections.md
  uv run python tools/collections.py check         # 逐个合集问 B 站：有没有新视频
  uv run python tools/collections.py check --no-probe   # 只比 BV 号，不查发布日期

check 只发「每合集 1 次」列表请求；发现新增时才逐条补发布日期（受 3 年规则影响）。
退出码：0=没有新增；1=有新增（方便挂定时任务）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "subtitles" / "index.json"
COOKIE = Path.home() / ".cookies/bilibili.txt"
MAX_AGE_YEARS = 3.0


def log(msg: str) -> None:
    print(msg, flush=True)


def load_index() -> dict:
    if not INDEX.exists():
        raise SystemExit(f"✗ 找不到 {INDEX}；先正常跑一遍 bili_subs.py")
    return json.loads(INDEX.read_text(encoding="utf-8"))


def collection_dir(key: str) -> Path:
    return ROOT / "subtitles" / key


def collect_stats(key: str) -> tuple[int, int, float, str]:
    """返回 (视频数, 截图数, 目录 MB, 最后处理日期)。"""
    d = collection_dir(key)
    metas = list(d.glob("*/metadata.json")) if d.exists() else []
    shots = 0
    last = ""
    for p in metas:
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        shots += int(m.get("shots") or 0)
        ts = (m.get("fetched_at") or "")[:10]
        last = max(last, ts)
    size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1048576 if d.exists() else 0.0
    return len(metas), shots, size, last


def cmd_list(args) -> int:
    idx = load_index()
    cols = idx.get("collections") or {}
    rows = []
    for key, c in sorted(cols.items()):
        n, shots, size, last = collect_stats(key)
        rows.append((c.get("uploader", ""), c.get("collection", ""), n, shots,
                     size, last, c.get("source_url") or ""))
    if args.md:
        lines = ["# 已下载合集台账", "",
                 f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}；"
                 f"共 {len(rows)} 个合集 / {sum(r[2] for r in rows)} 条视频 / "
                 f"{sum(r[3] for r in rows)} 张截图。", "",
                 "| UP | 合集 | 视频 | 截图 | 大小 | 最后处理 | 来源 |",
                 "|---|---|---:|---:|---:|---|---|"]
        for up, coll, n, shots, size, last, url in rows:
            link = f"[列表]({url})" if url else "—"
            lines.append(f"| {up} | {coll} | {n} | {shots} | {size:.1f} MB | {last or '—'} | {link} |")
        lines += ["", "检查有没有新视频：", "",
                  "```bash", "uv run python tools/collections.py check", "```", ""]
        out = ROOT / "subtitles" / "collections.md"
        out.write_text("\n".join(lines), encoding="utf-8")
        log(f"写入 {out.relative_to(ROOT)}")

    log(f"{'UP':<10} {'合集':<24} {'视频':>4} {'截图':>5} {'大小':>8}  最后处理")
    for up, coll, n, shots, size, last, url in rows:
        log(f"{up:<10} {coll[:24]:<24} {n:>4} {shots:>5} {size:>7.1f}M  {last or '—'}"
            + ("" if url else "  (无来源链接)"))
    log(f"合计：{len(rows)} 个合集 / {sum(r[2] for r in rows)} 条 / {sum(r[3] for r in rows)} 张")
    return 0


def yt_dlp_base(ck: Path) -> list[str]:
    return [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress",
            "--cookies", str(ck)]


def list_bvids(url: str, ck: Path) -> list[dict]:
    """flat-playlist 枚举一个合集（1 次请求），返回 [{id,title}]。"""
    cmd = yt_dlp_base(ck) + ["--flat-playlist", "-J", url]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip().splitlines()[-1][:160] if p.stderr else "yt-dlp 失败")
    d = json.loads(p.stdout)
    out = []
    for e in d.get("entries") or []:
        bv = e.get("id") or ""
        if str(bv).startswith("BV"):
            out.append({"id": bv, "title": e.get("title") or ""})
    return out


def probe_upload_date(bvid: str, ck: Path) -> str:
    cmd = yt_dlp_base(ck) + ["--skip-download", "--dump-json",
                             f"https://www.bilibili.com/video/{bvid}"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0 or not p.stdout.strip():
        return ""
    try:
        return (json.loads(p.stdout).get("upload_date") or "")
    except Exception:  # noqa: BLE001
        return ""


def too_old(upload_date: str, years: float = MAX_AGE_YEARS) -> bool:
    if not upload_date:
        return False
    try:
        d = datetime.strptime(upload_date, "%Y%m%d").date()
    except ValueError:
        return False
    return (date.today() - d).days > years * 365.25


def local_bvids(key: str, c: dict) -> set[str]:
    """本地已处理的 BV：以磁盘 metadata.json 为准，再并上索引里的 bvid_list（索引可能滞后）。"""
    s = {b for b in (c.get("bvid_list") or []) if b}
    d = collection_dir(key)
    if d.exists():
        for p in d.glob("*/metadata.json"):
            try:
                b = json.loads(p.read_text(encoding="utf-8")).get("bvid") or ""
            except Exception:  # noqa: BLE001
                continue
            if b:
                s.add(b)
    return s


def cmd_check(args) -> int:
    idx = load_index()
    cols = idx.get("collections") or {}
    if not COOKIE.exists():
        raise SystemExit(f"✗ 没有 cookie：{COOKIE}")
    tmpdir = Path(tempfile.mkdtemp(prefix="bili_ck_"))
    ck = tmpdir / "ck.txt"
    shutil.copy2(COOKIE, ck)          # 只给 yt-dlp 用副本
    total_new = 0
    actionable: list[str] = []
    try:
        for key, c in sorted(cols.items()):
            if args.only and args.only not in key:
                continue
            url = c.get("source_url") or ""
            if not url:
                log(f"{key}：无来源链接，跳过")
                continue
            try:
                remote = list_bvids(url, ck)
            except Exception as exc:  # noqa: BLE001
                log(f"{key}：✗ 枚举失败 {type(exc).__name__}: {exc}")
                time.sleep(3)
                continue
            local = local_bvids(key, c)
            new = [e for e in remote if e["id"] not in local]
            gone = len(local - {e["id"] for e in remote})
            extra = ""
            if new and not args.no_probe:
                fresh = []
                for e in new:
                    ud = probe_upload_date(e["id"], ck)
                    if ud and too_old(ud):
                        extra += f"\n    - 超 3 年跳过 {e['id']} {ud}"
                    else:
                        fresh.append((e["id"], ud))
                    time.sleep(1.0)
                new = [{"id": b, "title": t} for b, t in fresh] if fresh else []
                if new:
                    extra = f"（近 3 年 {len(new)} 条）" + extra
            n_new = len(new)
            total_new += n_new
            log(f"{key}：列表 {len(remote)} / 已处理 {len(local)} / 新增 {n_new}"
                + (f" / 列表里消失 {gone}" if gone else "") + extra)
            for e in new[:10]:
                actionable.append(f"{e['id']} {e['title'][:40]}")
            time.sleep(args.sleep)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if actionable:
        log("\n可加入待处理：")
        for line in actionable:
            log("  " + line)
        log("\n处理方式：uv run python tools/bili_subs.py \"<合集链接>\"")
    else:
        log("\n没有发现新视频。")
    return 1 if total_new else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="合集台账 / 新视频检查")
    sub = ap.add_subparsers(dest="cmd")
    p_list = sub.add_parser("list", help="打印台账")
    p_list.add_argument("--md", action="store_true", help="同时写 subtitles/collections.md")
    p_check = sub.add_parser("check", help="检查每个合集有没有新视频")
    p_check.add_argument("--no-probe", action="store_true", help="不查发布日期（更快，但分不清是否超 3 年）")
    p_check.add_argument("--only", default="", help="只检查合集名包含该串的条目")
    p_check.add_argument("--sleep", type=float, default=5.0, help="合集之间的等待秒数")
    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd is None:
        args.md = False
    return cmd_list(args)


if __name__ == "__main__":
    raise SystemExit(main())
