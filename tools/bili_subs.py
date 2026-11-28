#!/usr/bin/env python3
"""bili_subs.py — B 站视频/合集 → 带时间码的字幕（RAG 用）

设计目标（为什么长这样）：
1. **编号即来源**：只产出字幕 + 元数据，媒体文件处理完立刻删除，不占磁盘。
2. **RAG 友好**：每条字幕段落都带 start/end + 该秒数的视频深链，能反查"这句话在视频哪一秒"。
3. **听不准就补 OCR/硬字幕**：没有 AI 字幕时走本地 ASR；低清全帧 OCR 默认关（--ocr 才开），
   画面文字证据优先用 720p 烧录字幕；没有硬字幕时才按需下一份 480p 做截图检测。
4. **省带宽**：有 AI 字幕就只下字幕（不下视频）；要 ASR 时默认只下音频轨（不合并、不转码），
   视频按需且最多一份（有硬字幕=720p，无=480p 仅截图检测），处理完即删。
5. **不依赖 ffmpeg**：视频轨和音频轨分开下，ASR 用音频轨、OCR 用视频轨（PyAV 直接解码）。

用法：
    uv run python tools/bili_subs.py <合集或视频链接> [更多链接...]
        [--out subtitles]           输出根目录（默认仓库下 subtitles/）
        [--cookies ~/.cookies/bilibili.txt]
        [--height 480]              无烧录字幕时那份视频的高度（只服务截图检测；ASR 用音频轨）
        [--model small]             faster-whisper 模型（small/medium）
        [--ocr]                     低清全帧抽帧 OCR（默认关；画面文字证据用 720p 烧录字幕）
        [--ocr-step 60]             抽帧间隔（秒）
        [--txt]                     额外输出纯文本（去时间码，按段合并）
        [--force]                   已存在也重做
        [--dry-run]                 只枚举、打印将要做什么
        [--sleep-min 10 --sleep-max 20]
        [--keep-media]              保留下载的视频/音频（调试用）

产物结构：
    subtitles/<up主>/<合集>/<视频标题>/metadata.json                 # 唯一元数据
    subtitles/<up主>/<合集>/<视频标题>/<视频标题>.srt                # RAG 字幕
    subtitles/<up主>/<合集>/<视频标题>/<视频标题>.jsonl               # RAG 分段 {start,end,text,t,url}
    subtitles/<up主>/<合集>/<视频标题>/snap/*.jpg + shots.jsonl|md    # RAG 截图 + 索引
    subtitles/<up主>/<合集>/<视频标题>/_audit/…                       # 审计/中间产物（ai-en、ocr、llm、调试）
    subtitles/<up主>/<视频标题>/...                         # 单视频链接走这层
    <项目根>/logs/download/<run>.log, manifest.jsonl  # 与 --out 无关，gitignore
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone

try:                       # 中文数字 → 阿拉伯数字（用户口径：尽量用阿拉伯数字）
    from num_norm import normalize as num_normalize
except Exception:          # 文件缺失时不影响主流程
    def num_normalize(x, _ch=None):   # type: ignore
        return x
from pathlib import Path

DEEP_LINK = "https://www.bilibili.com/video/{bvid}?t={t}"
SUB_LANGS = "ai-zh,zh-Hans,zh-CN,zh"
ILLEGAL = r'[\\/:*?"<>|\r\n\t]'


# ---------------------------------------------------------------- utilities
class Log:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = path.open("a", encoding="utf-8")

    def __call__(self, msg: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        self.fh.write(line + "\n")
        self.fh.flush()


def safe_name(s: str, limit: int = 80) -> str:
    s = (s or "").strip()
    s = re.sub(ILLEGAL, "_", s)
    s = re.sub(r"\s+", " ", s)
    s = s.strip(" .")
    if len(s) > limit:
        s = s[:limit].rstrip(" ._")
    return s or "untitled"


def run(cmd: list[str], timeout: int = 600, cwd: str | None = None):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


BLOCK_PAT = re.compile(r"(HTTP Error 412|412 Precondition|风控|访问频繁|請求過於頻繁|Too Many Requests|403 Forbidden)", re.I)


def sanitize_sys_path() -> None:
    """去掉外部注入的 site-packages（例如被 agent 宿主 venv 的 PYTHONPATH 污染），
    否则 PIL/av 会从别的 Python 版本那里 import，报 `cannot import name '_imaging'`。"""
    prefix = str(Path(sys.prefix)).lower()
    keep = []
    for p in sys.path:
        low = p.lower()
        if not p:
            continue
        if prefix and low.startswith(prefix):
            keep.append(p)
            continue
        polluted = ("hermes/installs" in low) or ("/installs/" in low and ("site-packages" in low or "dist-packages" in low))
        if polluted:
            continue
        keep.append(p)
    sys.path[:] = keep


def acquire_run_lock(out_root: Path, log) -> "object | None":
    """同一输出目录同时只允许一个进程跑（另一个 agent 并发跑会重复下载、
    互相覆盖 index.json，并且更容易触发风控）。返回的文件句柄要一直持有。"""
    out_root.mkdir(parents=True, exist_ok=True)
    lock_path = out_root / ".run.lock"
    fh = lock_path.open("w")
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (ImportError, OSError):
        fh.close()
        return None
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


# ---------------------------------------------------------------- index
class Index:
    """subtitles/index.json + index.md：记录处理过哪些视频（以 BV 号为主键）。

    用途：合集有更新时重跑同一条命令，只处理新增条目；已处理的直接跳过。
    index.json 丢了也能从各视频目录的 metadata.json 重建（--reindex）。
    """

    def __init__(self, out_root: Path):
        self.root = out_root
        self.path = out_root / "index.json"
        self.md_path = out_root / "index.md"
        self.videos: dict[str, dict] = {}
        self.collections: dict[str, dict] = {}
        if self.path.exists():
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
                self.videos = d.get("videos", {}) or {}
                self.collections = d.get("collections", {}) or {}
            except Exception:
                pass
        if not self.videos:
            self.rescan()

    def rescan(self, rebuild_collections: bool = False) -> int:
        """从磁盘上的 metadata.json 重建索引（不依赖旧 index.json）。

        rebuild_collections=True 时同时按 metadata 里的 uploader/collection 重建合集分组；
        source_url / last_checked 只能从旧索引沿用，索引丢失时无法恢复（保留空值）。
        """
        old_collections = self.collections
        self.videos = {}
        for mf in sorted(self.root.rglob("metadata.json")):
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            bvid = m.get("bvid")
            if not bvid:
                continue
            vdir = mf.parent
            coll = m.get("collection")
            rel = vdir.relative_to(self.root).as_posix()
            self.videos[bvid] = {
                "bvid": bvid,
                "url": m.get("url"),
                "title": m.get("title"),
                "uploader": m.get("uploader"),
                "collection": coll,
                "duration_s": m.get("duration_s"),
                "subtitle_source": m.get("subtitle_source"),
                "segments": m.get("segment_count"),
                "ocr_frames": m.get("ocr_frames_with_text"),
                "path": rel,
                "processed_at": m.get("fetched_at"),
                "llm_usage": m.get("llm_usage"),
            }
        if rebuild_collections:
            groups: dict[str, dict] = {}
            for bvid, v in self.videos.items():
                up = v.get("uploader") or ""
                coll = v.get("collection")
                if not coll:
                    continue
                key = f"{safe_name(up)}/{safe_name(coll)}"
                old = old_collections.get(key) or {}
                g = groups.setdefault(key, {
                    "key": key,
                    "uploader": up,
                    "collection": coll,
                    "source_url": old.get("source_url") or "",
                    "video_count": 0,
                    "bvid_list": [],
                    "last_checked": old.get("last_checked"),
                })
                g["bvid_list"].append(bvid)
            for g in groups.values():
                g["bvid_list"].sort()
                g["video_count"] = len(g["bvid_list"])
            self.collections = groups
        return len(self.videos)

    def has(self, bvid: str, out_root: Path) -> bool:
        rec = self.videos.get(bvid)
        if not rec:
            return False
        return (out_root / (rec.get("path") or "")).is_dir()

    def upsert(self, rec: dict) -> None:
        self.videos[rec["bvid"]] = rec
        self.save()

    def note_collection(self, up: str, coll: str | None, url: str, bvids: list[str]) -> None:
        if not coll:
            return
        key = f"{safe_name(up)}/{safe_name(coll)}"
        self.collections[key] = {
            "key": key,
            "uploader": up,
            "collection": coll,
            "source_url": url,
            "video_count": len(bvids),
            "bvid_list": bvids,
            "last_checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.save()

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "video_count": len(self.videos),
            "videos": dict(sorted(self.videos.items())),
            "collections": dict(sorted(self.collections.items())),
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        # 人读版：按 up/合集分组
        groups: dict[tuple, list[dict]] = {}
        for r in self.videos.values():
            groups.setdefault((r.get("uploader") or "-", r.get("collection") or "-"), []).append(r)
        lines = ["# 字幕索引", "",
                 f"共 {len(self.videos)} 个视频 / {len(groups)} 个分组；"
                 f"机器可读版见 `index.json`（主键 BV 号）。重跑同一合集只会处理新增条目。", ""]
        for (up, coll), rows in sorted(groups.items()):
            lines.append(f"## {up} / {coll}")
            info = self.collections.get(f"{safe_name(up)}/{safe_name(coll)}") if coll != "-" else None
            if info:
                lines.append(f"来源合集：{info.get('source_url') or '-'} "
                             f"（{info['video_count']} 条，最近枚举 {info.get('last_checked') or '-'}）")
            lines += ["", "| 标题 | 时长 | 段数 | 来源 | 处理时间 | 链接 |", "|---|---|---|---|---|---|"]
            for r in sorted(rows, key=lambda x: x.get("title") or ""):
                dur = int(r.get("duration_s") or 0)
                lines.append(
                    f"| {r.get('title')} | {dur // 60}:{dur % 60:02d} | {r.get('segments') or ''} | "
                    f"{r.get('subtitle_source') or ''} | {(r.get('processed_at') or '')[:10]} | {r.get('url')} |")
            lines.append("")
        self.md_path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- resolve
@dataclass
class Job:
    bvid: str
    url: str
    title: str
    duration: float | None
    up: str
    collection: str | None
    video_dir: str
    part: str | None = None
    upload_date: str | None = None
    uploader_id: str | None = None
    desc: str = ""            # 简介（yt-dlp description），用于自动生成热词
    tags: list[str] = field(default_factory=list)   # 标签，同上
    source: str = ""  # 输入的链接（合集页/单视频页），写进索引里的 collections


def yt_dlp_base(args) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress"]
    ck = cookie_copy(args)
    if ck:
        cmd += ["--cookies", str(ck)]
    return cmd


_CK_COPY: Path | None = None


def _shred_unlink(p: Path) -> None:
    """覆写后删除（cookie 属于凭据，不留可恢复碎片）。"""
    try:
        if p.exists():
            size = p.stat().st_size
            with p.open("r+b") as f:
                f.write(b"\0" * max(1, size))
                f.flush()
            p.unlink()
    except Exception:
        try:
            p.unlink()
        except Exception:
            pass


def _cleanup_cookie() -> None:
    global _CK_COPY
    if _CK_COPY is not None:
        _shred_unlink(_CK_COPY)
        _CK_COPY = None


def cookie_copy(args) -> Path | None:
    """整轮进程只用一个 cookie 副本，退出时自动覆写删除。

    yt-dlp 退出时会回写 cookie jar，直接给它主文件有把 SESSDATA 写没的风险；
    但副本本身也是凭据，绝不能留在 /tmp。
    """
    global _CK_COPY
    src = Path(os.path.expanduser(args.cookies))
    if not src.exists():
        return None
    if _CK_COPY is None:
        _CK_COPY = Path(tempfile.gettempdir()) / f"bili_ck_{os.getpid()}.txt"
        shutil.copy2(src, _CK_COPY)
        os.chmod(_CK_COPY, 0o600)
        atexit.register(_cleanup_cookie)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                signal.signal(sig, lambda *_: sys.exit(143))
            except Exception:
                pass
    return _CK_COPY


def prune_temp(max_age_h: float = 6) -> int:
    """清掉上次异常退出（kill -9 / 断电）留下的临时文件：cookie 副本、OCR 图、工作目录。"""
    td = Path(tempfile.gettempdir())
    now = time.time()
    n = 0
    for pat in ("bili_ck_*.txt", "ocr_*.jpg"):
        for p in td.glob(pat):
            try:
                if p.name == f"bili_ck_{os.getpid()}.txt":
                    continue
                if now - p.stat().st_mtime > max_age_h * 3600:
                    _shred_unlink(p)
                    n += 1
            except Exception:
                pass
    for d in td.glob("bili_*"):
        try:
            if d.is_dir() and now - d.stat().st_mtime > max_age_h * 3600:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except Exception:
            pass
    return n


def probe(url: str, args, log) -> dict:
    cmd = yt_dlp_base(args) + ["--dump-single-json", "--flat-playlist", "--skip-download", url]
    for attempt in range(3):
        rc, out, err = run(cmd, timeout=240)
        if rc == 0 and out.strip():
            return json.loads(out)
        if BLOCK_PAT.search(err) or BLOCK_PAT.search(out):
            raise RuntimeError(f"被风控/需要重新登录，已停止：{err.strip()[:300]}")
        log(f"  枚举失败（第 {attempt + 1} 次）：{err.strip()[:200]}")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"无法枚举：{url}")


META_CACHE_TTL = 7 * 86400          # 标题/时长基本不变；超过 7 天才重新取
_META_CACHE: dict[str, dict] = {}


def meta_cache_path(args) -> Path:
    return Path(os.path.expanduser(args.out)) / ".cache" / "video_meta.json"


def load_meta_cache(args, index: "Index | None" = None) -> dict:
    """读缓存，并用 index 里的标题/时长兜底（已处理过的视频不用再问 B 站）。"""
    global _META_CACHE
    data: dict[str, dict] = {}
    p = meta_cache_path(args)
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                data = d
    except Exception:
        data = {}
    if index is not None:
        for bvid, v in index.videos.items():
            if bvid in data and data[bvid].get("title"):
                continue
            if v.get("title"):
                data[bvid] = {"title": v.get("title"), "duration": v.get("duration_s"),
                              "upload_date": None, "ts": 0}
    _META_CACHE = data
    return data


def save_meta_cache(args) -> None:
    p = meta_cache_path(args)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(_META_CACHE, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _bvid_of(url: str) -> str:
    m = re.search(r"(BV[0-9A-Za-z]{10})", url or "")
    return m.group(1) if m else ""


def probe_video(url: str, args, log, thin_ok: bool = False) -> dict | None:
    """单个视频的完整元数据（合集枚举常常只给 BV 号，不给标题/时长）。"""
    bvid = _bvid_of(url)
    hit = _META_CACHE.get(bvid) or {}
    # thin_ok 只给"补标题"用：那里只需要 title/duration。
    # 真正处理视频时（要字幕轨/清晰度列表）必须拿完整元数据，不能吃薄缓存。
    if thin_ok and hit.get("title") and (time.time() - float(hit.get("ts") or 0) < META_CACHE_TTL):
        return {"title": hit.get("title"), "duration": hit.get("duration"),
                "upload_date": hit.get("upload_date"), "cached": True}
    cmd = yt_dlp_base(args) + ["--dump-json", "--skip-download", url]
    for attempt in range(2):
        rc, out, err = run(cmd, timeout=180)
        if rc == 0 and out.strip():
            try:
                meta = json.loads(out)
                if bvid:
                    _META_CACHE[bvid] = {"title": meta.get("title"),
                                         "duration": meta.get("duration"),
                                         "upload_date": meta.get("upload_date"),
                                         "ts": time.time()}
                    save_meta_cache(args)
                return meta
            except Exception:
                pass
        if BLOCK_PAT.search(err):
            raise RuntimeError(f"补元数据时被风控：{err.strip()[:200]}")
        log(f"    元数据失败（第 {attempt + 1} 次）：{err.strip()[-160:]}")
        time.sleep(3)
    return None


def filter_by_age(jobs: list["Job"], args, log) -> list["Job"]:
    """只保留最近 N 年发布的视频（0=不限）。合集条目不带日期，逐条补一次元数据。"""
    years = float(getattr(args, "max_age_years", 0) or 0)
    if not years or not jobs:
        return jobs
    keep: list[Job] = []
    old = unknown = 0
    for j in jobs:
        if not j.upload_date:
            meta = probe_video(j.url, args, log, thin_ok=True)
            if meta:
                j.upload_date = meta.get("upload_date") or j.upload_date
            time.sleep(0.3)
        d = None
        if j.upload_date:
            try:
                d = datetime.strptime(str(j.upload_date), "%Y%m%d").date()
            except ValueError:
                d = None
        if d is None:                     # 日期拿不到：宁可保留，避免误删
            unknown += 1
            keep.append(j)
        elif (datetime.now(timezone.utc).date() - d).days > years * 365.25:
            old += 1
            log(f"  - 跳过（{j.upload_date}，超过 {years:g} 年）：{j.title[:40]}")
        else:
            keep.append(j)
    log(f"时间过滤（近 {years:g} 年）：保留 {len(keep)} / 跳过 {old}"
        + (f" / 日期未知保留 {unknown}" if unknown else ""))
    return keep


def resolve(url: str, args, log) -> list[Job]:
    d = probe(url, args, log)
    entries = d.get("entries")
    up = d.get("uploader") or d.get("channel") or d.get("uploader_id") or "unknown_up"
    up_dir = safe_name(up)

    # 多 P：同一个 BV，标题是视频标题，entries 是分 P
    if entries and str(d.get("id", "")).startswith("BV"):
        jobs = []
        for i, e in enumerate(entries, 1):
            p_title = e.get("title") or f"P{i}"
            jobs.append(Job(
                bvid=d["id"], url=f"https://www.bilibili.com/video/{d['id']}?p={i}",
                title=f"P{i}-{p_title}", duration=e.get("duration"),
                up=up, collection=safe_name(d.get("title") or d["id"]),
                video_dir=safe_name(f"P{i}-{p_title}"), part=f"P{i}",
                upload_date=d.get("upload_date"), uploader_id=str(d.get("uploader_id") or ""),
                desc=d.get("description") or "", tags=list(d.get("tags") or []), source=url))
        return jobs

    # 合集 / 系列
    if entries:
        coll = safe_name(re.sub(r"^(合集|系列)[·:：]\s*", "", d.get("title") or d.get("id") or "collection"))
        jobs = []
        for e in entries:
            bvid = e.get("id") or ""
            if not bvid.startswith("BV"):
                continue
            title = e.get("title") or bvid
            jobs.append(Job(
                bvid=bvid, url=e.get("url") or f"https://www.bilibili.com/video/{bvid}",
                title=title, duration=e.get("duration"), up=up, collection=coll,
                video_dir=safe_name(title), upload_date=e.get("upload_date"),
                uploader_id=str(d.get("uploader_id") or ""), source=url))
        if args.probe and any(j.title == j.bvid for j in jobs):
            miss = sum(1 for j in jobs if j.title == j.bvid
                       and not (_META_CACHE.get(j.bvid, {}) or {}).get("title"))
            log(f"  合集条目没有标题：{len(jobs)} 条待补，缓存命中 {len(jobs) - miss}，"
                f"需要请求 B 站 {miss} 次（缓存 {meta_cache_path(args).relative_to(Path(os.path.expanduser(args.out)).parent)}）")
            for j in jobs:
                if j.title != j.bvid:
                    continue
                meta = probe_video(j.url, args, log, thin_ok=True)
                if meta:
                    j.title = meta.get("title") or j.title
                    j.duration = meta.get("duration") or j.duration
                    j.upload_date = meta.get("upload_date") or j.upload_date
                    j.video_dir = safe_name(j.title)
                    log(f"    {j.bvid} → {j.title[:50]}")
                time.sleep(1.0)
        return jobs

    # 单视频
    bvid = d.get("id") or ""
    title = d.get("title") or bvid
    return [Job(bvid=bvid, url=url, title=title, duration=d.get("duration"),
                up=up, collection=None, video_dir=safe_name(title),
                upload_date=d.get("upload_date"), uploader_id=str(d.get("uploader_id") or ""),
                desc=d.get("description") or "", tags=list(d.get("tags") or []), source=url)]


# ---------------------------------------------------------------- subtitle
def try_subtitle(job: Job, workdir: Path, args, log) -> tuple[Path | None, Path | None]:
    """返回 (中文字幕路径 or None, ai-en 参考字幕路径 or None)。"""
    cmd = yt_dlp_base(args) + ["--write-subs", "--sub-langs", SUB_LANGS, "--skip-download",
                              "-o", str(workdir / "sub.%(ext)s"), job.url]
    rc, out, err = run(cmd, timeout=300)
    if BLOCK_PAT.search(err):
        raise RuntimeError(f"字幕请求被风控：{err.strip()[:200]}")
    cands = sorted(workdir.glob("sub*.srt")) + sorted(workdir.glob("sub*.vtt"))
    if cands:
        return cands[0], None

    # 没有中文字幕：ai-en 虽然是英文，但专有名词/顺序很值钱，留作校对参考
    run(yt_dlp_base(args) + ["--write-subs", "--sub-langs", "ai-en", "--skip-download",
                             "-o", str(workdir / "en.%(ext)s"), job.url], timeout=300)
    en = sorted(workdir.glob("en*.srt"))
    if en:
        log("  只有 ai-en 英文字幕：留作地名校对，仍需 ASR")
        return None, en[0]
    log(f"  无可用字幕（{err.strip().splitlines()[-1][:120] if err.strip() else 'no subs'}）")
    return None, None


def _download_with_heartbeat(cmd: list[str], workdir: Path, log, timeout: int = 1800,
                             label: str = "") -> tuple[int, str, str]:
    """跑 yt-dlp 下载，并在下载期间每 20 秒往日志写一行进度。

    为什么需要：下载阶段以前日志完全静默（--no-progress + 捕获输出），
    从日志看不出"在跑还是卡死"，实测一次慢速下载 10 分钟没有任何输出。
    """
    import subprocess
    import threading

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stop = threading.Event()

    def _beat():
        last = -1
        while not stop.wait(20):
            tot = 0
            for f in list(workdir.glob("*.part")) + list(workdir.glob("audio.*")) + list(workdir.glob("video*.*")):
                try:
                    tot += f.stat().st_size
                except Exception:
                    pass
            mb = tot / 1048576
            if mb > last + 0.05:
                log(f"    {label or '下载'}-中 {mb:.1f} MB" + ("" if last < 0 else f"（+{mb - last:.1f}）"))
                last = mb

    th = threading.Thread(target=_beat, daemon=True)
    th.start()
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        stop.set()
        raise RuntimeError(f"下载超时（{timeout}s）")
    finally:
        stop.set()
    return proc.returncode, out or "", err or ""


def download_audio(job: Job, workdir: Path, args, log) -> Path:
    """只下音频轨（ASR 用）：无字幕视频的 ASR 只需要这个。"""
    rc, out, err = _download_with_heartbeat(
        yt_dlp_base(args) + ["-f", "ba/bestaudio/30280", "-o", str(workdir / "audio.%(ext)s"), job.url],
        workdir, log, timeout=1800, label="音频")
    auds = [p for p in workdir.glob("audio.*") if p.stat().st_size > 100_000]
    if not auds:
        raise RuntimeError(f"音频下载失败：{err.strip()[-300:]}")
    log(f"  音频：{auds[0].name} {auds[0].stat().st_size // 1024}KB")
    return auds[0]


def download_video(job: Job, workdir: Path, height: int, args, log, tag: str = "") -> Path:
    """按指定高度下一份视频（探测/烧录OCR/截图检测共用同一份）。"""
    fmt = f"bv*[height<={height}]/bv*/b"
    name = f"video{('-' + tag) if tag else ''}.%(ext)s"
    rc, out, err = _download_with_heartbeat(
        yt_dlp_base(args) + ["-f", fmt, "-o", str(workdir / name), job.url],
        workdir, log, timeout=2400, label=f"视频{height}p")
    vids = [p for p in workdir.glob(f"video{('-' + tag) if tag else ''}.*")
            if p.suffix.lower() in (".mp4", ".flv", ".mkv", ".webm")]
    if not vids or vids[0].stat().st_size < 200_000:
        raise RuntimeError(f"视频下载失败（{height}p）：{err.strip()[-300:]}")
    log(f"  视频 {height}p：{vids[0].name} {vids[0].stat().st_size // 1024}KB")
    return vids[0]


def probe_hardsub_stream(job: Job, workdir: Path, args, log) -> bool:
    """流式探测画面里有没有烧录字幕：480p 直链抓 8 帧，不下整片（约 3–5MB、10–20 秒）。"""
    hs = Path(__file__).with_name("hardsub.py")
    cmd = [sys.executable, str(hs), "--video", job.bvid, "--dir", str(workdir / "probe"),
           "--probe", job.bvid, "--probe-only"]
    rc, out, err = run(cmd, timeout=600)
    line = next((x for x in (out or "").splitlines() if x.startswith("[probe]")), "")
    for l in [x for x in (out or "").splitlines() if x.strip().startswith("低清探测") or "判定" in x][:3]:
        log("  " + l.strip())
    if rc != 0 or not line:
        log(f"  ⚠ 烧录字幕探测失败（{rc}）：{(err or out or '').strip()[-160:]}（按“没有”处理）")
        return False
    has = "has_hardsub=yes" in line
    log(f"  烧录字幕探测：{'有' if has else '没有'}（480p 流式抓帧，未下整片）")
    return has


def download_media(job: Job, workdir: Path, args, log) -> tuple[Path, Path | None]:
    """分开下：v4 只有视频轨（OCR 用），音频轨单独下（ASR 用），不依赖 ffmpeg。"""
    vfmt = f"bv*[height<={args.height}]/bv*/b"
    rc, out, err = run(yt_dlp_base(args) + ["-f", vfmt, "-o", str(workdir / "media.%(ext)s"), job.url], timeout=1800)
    vids = [p for p in workdir.glob("media.*") if p.suffix.lower() in (".mp4", ".flv", ".mkv", ".webm")]
    if not vids or vids[0].stat().st_size < 200_000:
        raise RuntimeError(f"视频下载失败（文件缺失或过小）：{err.strip()[-300:]}")
    video = vids[0]
    rc, out, err = run(yt_dlp_base(args) + ["-f", "ba/bestaudio/30280", "-o", str(workdir / "audio.%(ext)s"), job.url], timeout=900)
    auds = [p for p in workdir.glob("audio.*") if p.stat().st_size > 100_000]
    audio = auds[0] if auds else video  # 音频轨拿不到时让 whisper 直接吃视频容器
    log(f"  媒体：{video.name} {video.stat().st_size // 1024}KB / {audio.name} {audio.stat().st_size // 1024}KB")
    return video, audio


# ---------------------------------------------------------------- ASR / OCR
def srt_ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcribe(audio: Path, model_name: str, log, threads: int = 8) -> list[dict]:
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    from faster_whisper import WhisperModel
    t0 = time.time()
    log(f"  ASR(whisper {model_name}, {threads} 线程) 加载模型 …")
    model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=threads,
                         download_root=os.path.expanduser(os.environ.get("FW_CACHE_DIR", "~/.cache/fw")))
    # initial_prompt：不加时 whisper 有概率整篇输出繁体；用普通话提示词把输出锁成简体
    segs, info = model.transcribe(str(audio), language="zh", beam_size=5, vad_filter=True,
                                 initial_prompt="以下是普通话的句子，请用简体中文转写。",
                                 vad_parameters=dict(min_silence_duration_ms=300))
    rows = []
    for s in segs:
        txt = (s.text or "").strip()
        if txt:
            rows.append({"start": round(float(s.start), 2), "end": round(float(s.end), 2), "text": txt})
            if len(rows) % 100 == 0:
                log(f"  … 已转写 {len(rows)} 段（进度 {s.end / max(1.0, info.duration) * 100:.0f}%）")
    log(f"  ASR 完成：{len(rows)} 段 / {info.duration:.0f}s（{time.time() - t0:.0f}s）")
    return rows


def to_wav16k(audio: Path, work: Path, log) -> Path:
    """funasr/soundfile 读不了 m4a，用 PyAV 转 16k 单声道 wav。"""
    try:
        import av
        import numpy as np
        import wave
    except Exception as exc:
        log(f"  PyAV 不可用，直接把原文件交给 paraformer：{exc}")
        return audio
    dst = work / "asr16k.wav"
    if dst.exists():
        return dst
    with av.open(str(audio)) as c:
        res = av.AudioResampler(format="s16", layout="mono", rate=16000)
        chunks = []
        for fr in c.decode(c.streams.audio[0]):
            for r in res.resample(fr):
                chunks.append(r.to_ndarray().reshape(-1))
    data = np.concatenate(chunks) if chunks else np.zeros(1, dtype="int16")
    with wave.open(str(dst), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(data.tobytes())
    return dst


DEDUP_PROTECT_CH = set("0123456789一二三四五六七八九十百千万亿零两"
                       "慢渐悄好常仅白刚偏看想试走说问找聊转拍念谢爸妈哥弟姐妹星娃宝天年处人家个种层阵块片条朵座"
                       "微稍略隐默静匆纷深远高多小久长短紧牢稳满空哈呵嗯哦啊啊的了是在有和就都也很更最不没我你他她它这那谁什么")
DEDUP_PROTECT_WORDS = ("心心", "念念", "点点", "逛逛", "乖乖", "山山", "九九", "前前", "后后",
                       "满满", "渐渐", "悄悄", "默默", "静静", "匆匆", "纷纷", "仅仅", "常常")


def dedup_flagged(rows: list[dict], allowed_lines: set[int]) -> tuple[int, list[dict]]:
    """合并 ASR 重复吐字，但**只在模型标了「漏字多字」的行**上做（证据驱动，不瞎改）。

    为什么这么保守：无脑合并会把正常叠词/数字打死——实测踩过：
    心心念念→心念念、一点点→一点、前前后后→前后、岷山山脉→岷山脉、一九九五年→一九五年。
    """
    n, log = 0, []
    for idx, r in enumerate(rows, 1):
        if idx not in allowed_lines:
            continue
        t = r["text"]
        out, i = [], 0
        while i < len(t):
            ch = t[i]
            j = i + 1
            while j < len(t) and t[j] == ch:
                j += 1
            run = j - i
            if run >= 2 and ch not in DEDUP_PROTECT_CH and not any(
                    ch * 2 in w and w in t for w in DEDUP_PROTECT_WORDS):
                out.append(ch)
                log.append({"line": idx, "t": r["start"], "was": t[i:j], "now": ch,
                            "ctx": t[max(0, i - 4):j + 4]})
                n += run - 1
            else:
                out.append(t[i:j])
            i = j
        r["text"] = "".join(out)
    return n, log


LATIN_RUN = re.compile(r"[A-Za-z][A-Za-z'’.,!?:;\- ]*[A-Za-z.]")


def latin_run_kind(seg: str) -> str:
    """判断一段拉丁串是「真实英文」还是「ASR 语言误判的粘连垃圾」。

    判据（不靠模型，可解释）：
    - 含空格 → 真实英文词句（中文 ASR 输出英文时不带空格，这是最可靠的信号）
    - 字母 <8 → 正常缩写/术语（OK、GDP、Wi-Fi、SUV、GoPro、Tesla）
    - 驼峰单名（Instagram、Bilibili、WeChat）→ 专名，保留
    - 其余（无空格、≥8 字母、含句点或全小写长串）→ 粘连误判，删
    """
    body = seg.strip()
    letters = sum(c.isalpha() for c in body)
    if " " in body:
        # 有空格通常是真英文，但 “G ogo go” 这种碎片（平均词长 <3）仍是误判碎片
        toks = [t for t in re.split(r"\s+", body) if t]
        avg = sum(len(t) for t in toks) / max(1, len(toks))
        if letters >= 6 and avg < 3:
            return "strip-glued"
        return "keep-english"
    if letters < 8:
        return "keep-short"
    if re.fullmatch(r"[A-Z][a-z]{2,}", body):
        return "keep-name"
    return "strip-glued"


def clean_latin_runs(rows: list[dict], min_cjk: int = 5) -> tuple[int, list[dict], list[dict]]:
    """按 latin_run_kind 处理段落里的拉丁串：粘连误判删掉，真实英文原样保留（进 review）。

    只处理「中文 ≥5 字」的段落；整段英文（如真的英文口播）不动。
    """
    removed, kept = [], []
    for r in rows:
        text = r["text"]
        if len(re.findall(r"[\u4e00-\u9fff]", text)) < min_cjk:
            continue
        for m in LATIN_RUN.finditer(text):
            seg = m.group(0)
            kind = latin_run_kind(seg)
            if kind == "strip-glued":
                text = text.replace(seg, " ")
                removed.append({"t": r["start"], "removed": seg.strip(), "why": kind})
            elif kind.startswith("keep"):
                kept.append({"t": r["start"], "kept": seg.strip(), "why": kind})
        r["text"] = re.sub(r"\s{2,}", " ", text).strip()
    return len(removed), removed, kept


def strip_trailing_period(rows: list[dict]) -> int:
    """去掉段末的**软标点**（，、；：,;），保留「。？！」。

    标点现在是**整篇一次**打的（asr_funasr.redistribute_punc + 段尾非句末标点自动并段），
    所以段末的「。」就是真的句子结束，不能无脑剥；只有被切开处的「，」才该去掉。
    `--strip-hard-period` 可退回“段末句号一律剥掉”的老行为。
    """
    n = 0
    for r in rows:
        t = r["text"].rstrip()
        if len(t) > 1 and t[-1] in "，、；：,;":
            r["text"] = t[:-1].rstrip()
            n += 1
    return n


def auto_hotwords(job: Job, work: Path, args, log) -> Path | None:
    """用标题/简介/tags 让模型生成这条视频的热词表（一次调用，约 400 in / 220 out token）。

    paraformer 的 hotword 只命中表内词，adjudicate 的硬校验也认表内词，所以词表要对口。
    生成结果写到工作目录，稍后由 write_outputs 复制进 _audit/hotwords.txt。
    """
    if (not getattr(args, "hotwords_auto", False)
            or not getattr(args, "llm_auto", True)
            or getattr(args, "hotwords_user", "") or args.hotwords_file):
        return None
    if not (job.desc or job.tags):  # 合集枚举常常不给简介/标签 → 补一次元数据
        meta = probe_video(job.url, args, log)
        if meta:
            job.desc = meta.get("description") or job.desc
            job.tags = list(meta.get("tags") or job.tags)
            job.title = job.title or (meta.get("title") or "")
    if not (job.desc or job.tags):
        log("  自动热词跳过：没有简介也没有标签")
        return None
    out = work / "hotwords.auto.txt"
    cmd = [sys.executable, str(Path(__file__).with_name("hotwords_gen.py")),
           "--title", job.title, "--desc", job.desc or "",
           "--tags", ",".join(job.tags or []), "--up", job.up or "",
           "--collection", job.collection or "", "--out", str(out)]
    rc, o, e = run(cmd, timeout=300)
    if rc != 0 or not out.exists():
        log(f"  自动热词失败（{rc}），本次不带热词：{(e or o).strip()[-200:]}")
        return None
    stats = getattr(args, "_stats", None)
    if stats is not None:  # run 级汇总：热词条数 + token
        stats["hw_videos"] += 1
        m = re.search(r"in (\d+) / out (\d+) token", o or "")
        if m:
            stats["hw_in"] += int(m.group(1))
            stats["hw_out"] += int(m.group(2))
            log(f"  自动热词 token：in {m.group(1)} / out {m.group(2)}")
    words = [l.strip() for l in out.read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.strip().startswith("#")]
    if not words:
        return None
    args.hotwords = " ".join(words)  # 传给 paraformer / 写进 metadata
    log(f"  自动热词 {len(words)} 个（标题+简介+tags）")
    return out


def run_paraformer(audio: Path, work: Path, args, log) -> list[dict]:
    """调独立 venv 里的 FunASR 脚本（主 venv 不装 torch）。"""
    script = Path(__file__).with_name("asr_funasr.py")
    py = os.path.expanduser(args.funasr_python)
    if not Path(py).exists() and py not in ("python3", "python"):
        raise RuntimeError(f"funasr 解释器不存在：{py}（用 --funasr-python 指定，或 --engine whisper）")
    wav = to_wav16k(audio, work, log)
    out = work / "paraformer.json"
    cmd = [py, str(script), "--audio", str(wav), "--out", str(out), "--threads", str(args.threads),
           "--max-gap", str(args.max_gap)]
    if args.hotwords:
        cmd += ["--hotwords", args.hotwords]
    if args.punc:
        cmd += ["--punc"]
    # 看门狗：按音频时长算预算（实测 16–23×实时，给 3× 已经很宽），超时/失败就降线程重试。
    # 踩过的坑：FunASR 偶发死锁（0% CPU、RSS 近 900MB、挂了 2 小时不返回），
    # 之前 --asr-timeout 默认 7200 让它一直等下去，整条合集停摆。
    dur = max(60, int(wav.stat().st_size / 32000))
    budget = min(args.asr_timeout, max(180, int(dur * 0.6)))   # 实测 14–23×实时，0.6× 已是 20 倍余量
    t0 = time.time()
    last_err = ""
    for threads in (args.threads, max(1, args.threads // 4), 1):
        c = [x for x in cmd]
        i = c.index("--threads")
        c[i + 1] = str(threads)
        if out.exists():
            out.unlink()
        try:
            rc, o, e = run(c, timeout=budget)
        except subprocess.TimeoutExpired:
            last_err = f"超时 {budget}s（threads={threads}）"
            log(f"  ASR 超时 {budget}s（threads={threads}），降线程重试")
            continue
        if rc == 0 and out.exists():
            break
        last_err = f"失败（{rc}, threads={threads}）：{(e or o).strip()[-200:]}"
        log(f"  ASR {last_err}，重试")
    else:
        raise RuntimeError(f"paraformer {last_err}")
    d = json.loads(out.read_text(encoding="utf-8"))
    rows = [{"start": s["start"], "end": s["end"], "text": s["text"]} for s in d["segments"]]
    log(f"  ASR(paraformer) {len(rows)} 段 / {d['audio_s']}s，耗时 {d['elapsed_s']}s"
        f"（{d['rtf']}x），热词 {len(d['hotwords'])} 个，总 {time.time() - t0:.0f}s")
    return rows


def transcribe_engines(audio: Path, work: Path, args, log) -> tuple[list[dict], dict[str, list[dict]]]:
    """按 --engine 跑一个或两个引擎，返回 (主结果, 各引擎结果)。"""
    results: dict[str, list[dict]] = {}
    if args.engine in ("paraformer", "both"):
        try:
            results["paraformer"] = run_paraformer(audio, work, args, log)
        except Exception as exc:
            log(f"  paraformer 不可用，回退 whisper：{exc}")
    if args.engine in ("whisper", "both") or not results:
        results["whisper"] = transcribe(audio, args.model, log, threads=args.threads)
    primary = results.get("paraformer") or results.get("whisper") or []
    return primary, results


def ocr_frames(video: Path, step: float, log) -> list[tuple[float, str]]:
    """抽帧 + 全帧 OCR。只取有文字的帧，用来纠 ASR 的地名。"""
    try:
        import av
        from rapidocr_onnxruntime import RapidOCR
    except Exception as e:
        log(f"  OCR 依赖缺失，跳过：{e}")
        return []
    eng = RapidOCR()
    out = []
    tmp = Path(tempfile.gettempdir()) / f"ocr_{os.getpid()}.jpg"
    try:
        cap = av.open(str(video))
        dur = float(cap.duration) / av.time_base if cap.duration else 0
        cap.close()
        t, n = 0.0, 0
        while dur and t < dur:
            with av.open(str(video)) as cap2:
                cap2.seek(int(t * 1e6))
                frame = None
                for fr in cap2.decode(video=0):
                    if fr.time is not None and fr.time >= t:
                        frame = fr
                        break
                if frame is None:
                    break
                img = frame.to_image()
            img.save(tmp, "JPEG", quality=85)
            res, _ = eng(str(tmp))
            lines = [it[1].strip() for it in (res or []) if len(it) > 1 and it[1].strip()]
            lines = [x for x in lines if not re.search(r"bilibili|开元心旅行|_?--", x, re.I)]
            if lines:
                out.append((round(t, 1), " | ".join(lines)))
                n += 1
            t += step
        log(f"  OCR 抽帧 {int(dur // step) + 1} 帧，{n} 帧有文字")
    except Exception as e:
        log(f"  OCR 失败（不影响字幕）：{e}")
    finally:
        try:
            tmp.unlink(missing_ok=True)  # 抽帧临时图别留在临时目录
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- writer
# 视频目录布局（硬约定，RAG 只扫根目录 + snap/）：
#   <视频>/metadata.json                    元数据
#   <视频>/<标题>.srt / <标题>.jsonl         RAG 字幕（时间码 + 深链）
#   <视频>/snap/*.jpg + shots.jsonl|md      RAG 截图 + 索引
#   <视频>/_audit/…                         审计/中间产物（ai-en、ocr、llm、调试），RAG 忽略
SNAP_DIR = "snap"
AUDIT_DIR = "_audit"


def audit_dir(vdir: Path) -> Path:
    d = vdir / AUDIT_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def collect_llm_usage(vdir: Path) -> dict:
    """收集这条视频的 LLM token/成本：自动热词 + llm_pass 纠错。"""
    out = {
        "hotwords": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0},
        "correction": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0},
        "total": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0},
    }
    hw = audit_dir(vdir) / "hotwords.txt"
    if hw.exists():
        m = re.search(r"#\s*token：in (\d+) / out (\d+)", hw.read_text(encoding="utf-8", errors="ignore"))
        if m:
            out["hotwords"].update({
                "calls": 1, "prompt_tokens": int(m.group(1)),
                "completion_tokens": int(m.group(2)),
                "total_tokens": int(m.group(1)) + int(m.group(2)),
            })
    raw = audit_dir(vdir) / "llm" / "llm_pass.raw.json"
    if raw.exists():
        try:
            d = json.loads(raw.read_text(encoding="utf-8"))
            for ch in d.get("chunks") or []:
                u = ch.get("usage") or {}
                out["correction"]["calls"] += 1
                out["correction"]["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                out["correction"]["completion_tokens"] += int(u.get("completion_tokens") or 0)
                out["correction"]["total_tokens"] += int(u.get("total_tokens") or 0)
                out["correction"]["cost"] += float((u.get("opencode") or {}).get("list_cost")
                                                   or u.get("cost") or 0)
        except Exception:
            pass
    for part in ("hotwords", "correction"):
        for k in ("calls", "prompt_tokens", "completion_tokens", "total_tokens"):
            out["total"][k] += out[part][k]
        out["total"]["cost"] += out[part]["cost"]
    out["total"]["cost"] = round(out["total"]["cost"], 8)
    return out


def list_files(vdir: Path) -> list[str]:
    """metadata.files：视频目录下所有文件的相对路径（含 snap/、_audit/ 子目录）。"""
    return sorted(p.relative_to(vdir).as_posix() for p in vdir.rglob("*") if p.is_file())


def dump_jsonl(path: Path, rows: list[dict], job: Job) -> None:
    """RAG 友好的逐段 JSONL：带秒数深链，便于反查原视频。"""
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({
                **r, "t": int(r["start"]),
                "url": DEEP_LINK.format(bvid=job.bvid, t=int(r["start"])),
            }, ensure_ascii=False) + "\n")


def write_outputs(job: Job, out_root: Path, rows: list[dict], meta: dict, ocr_rows, args, log) -> Path:
    parts = [out_root, safe_name(job.up)]
    if job.collection:
        parts.append(safe_name(job.collection))
    parts.append(job.video_dir)
    vdir = Path(*parts)
    # 同名不同视频（标题被截断 80 字后撞车、或合集里真有两条同名）→ 加 BV 尾号区分
    if vdir.exists():
        try:
            old = json.loads((vdir / "metadata.json").read_text(encoding="utf-8"))
        except Exception:
            old = {}
        if old.get("bvid") and old.get("bvid") != job.bvid:
            vdir = Path(f"{vdir} [{job.bvid[-4:]}]")
            log(f"  目录名冲突（同名不同视频），改存为 {vdir.name}")
    vdir.mkdir(parents=True, exist_ok=True)
    if getattr(args, "num_norm", True):
        changes: list = []
        for r in rows:
            new = num_normalize(r["text"], changes)
            if new != r["text"]:
                r["text"] = new
        if changes:
            adir0 = audit_dir(vdir)
            adir0.mkdir(parents=True, exist_ok=True)
            with (adir0 / "num_norm.jsonl").open("w", encoding="utf-8") as f:
                for x in changes:
                    f.write(json.dumps(x, ensure_ascii=False) + "\n")
            log(f"  数字规范：{len(changes)} 处中文数字 → 阿拉伯数字（明细 _audit/num_norm.jsonl）")
    base = vdir / job.video_dir

    with (vdir / f"{safe_name(job.title, 100)}.srt").open("w", encoding="utf-8") as f:
        for i, r in enumerate(rows, 1):
            f.write(f"{i}\n{srt_ts(r['start'])} --> {srt_ts(r['end'])}\n{r['text']}\n\n")

    with (vdir / f"{safe_name(job.title, 100)}.jsonl").open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({
                **r, "t": int(r["start"]),
                "url": DEEP_LINK.format(bvid=job.bvid, t=int(r["start"])),
            }, ensure_ascii=False) + "\n")
    if args.txt:
        with (audit_dir(vdir) / f"{safe_name(job.title, 100)}.txt").open("w", encoding="utf-8") as f:
            f.write("\n".join(r["text"] for r in rows))

    if ocr_rows:
        with (audit_dir(vdir) / "ocr.txt").open("w", encoding="utf-8") as f:
            for t, txt in ocr_rows:
                f.write(f"[{int(t)//60:02d}:{int(t)%60:02d}] {txt}\n")

    meta = dict(meta)
    meta["files"] = list_files(vdir)
    (vdir / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return vdir


def record_index(index: "Index | None", out_root: Path, job: Job, vdir: Path, source: str,
                 segments: int, ocr_frames: int | None) -> None:
    if index is None:
        return
    usage = {}
    mf = vdir / "metadata.json"
    if mf.exists():
        try:
            usage = json.loads(mf.read_text(encoding="utf-8")).get("llm_usage") or {}
        except Exception:
            usage = {}
    index.upsert({
        "bvid": job.bvid, "url": f"https://www.bilibili.com/video/{job.bvid}",
        "title": job.title, "uploader": job.up, "collection": job.collection,
        "duration_s": job.duration, "subtitle_source": source, "segments": segments,
        "ocr_frames": ocr_frames, "path": vdir.relative_to(out_root).as_posix(),
        "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "llm_usage": usage,
    })


def probe_stream_size(url: str, log) -> tuple[int, int] | None:
    """读直链视频流的真实宽高（判断源到底是 1080P 还是 480P）。"""
    try:
        import av
        opts = {"headers": "User-Agent: Mozilla/5.0\r\nReferer: https://www.bilibili.com/\r\n"}
        with av.open(url, options=opts) as c:
            st = c.streams.video[0]
            return int(st.width), int(st.height)
    except Exception as exc:
        log(f"    （读取流尺寸失败：{type(exc).__name__}）")
        return None


def describe_cookie_file(ck: Path, log) -> None:
    """不联网地检查 cookie 文件本身：字段是否齐、SESSDATA 形状对不对。

    经验：真 SESSDATA 一定含 URL 编码的逗号 `%2C`，常见还以 `*01` 之类结尾；
    缺 DedeUserID 时 B 站更容易判成未登录。这些比“文件里写的过期时间”可靠得多。
    """
    try:
        lines = [l for l in ck.read_text(encoding="utf-8", errors="ignore").splitlines()
                 if l.strip() and (l.startswith("#HttpOnly_") or not l.startswith("#"))]
    except Exception:
        return
    got = {}
    for l in lines:
        # Netscape 格式里 HttpOnly cookie 以 `#HttpOnly_` 开头（SESSDATA 就是），
        # 但它仍是有效数据行，不能当成注释跳过
        if l.startswith("#HttpOnly_"):
            l = l[len("#HttpOnly_"):]
        elif l.startswith("#"):
            continue
        f = l.split("\t")
        if len(f) >= 7:
            got[f[5]] = f[6]
    need = ["SESSDATA", "bili_jct", "DedeUserID", "buvid3"]
    miss = [n for n in need if n not in got]
    sd = got.get("SESSDATA", "")
    log(f"  cookie 文件：{len(got)} 个字段（{', '.join(sorted(got)) or '空'}）")
    if miss:
        log(f"  ⚠ 缺字段 {', '.join(miss)}：导出时没选全，B 站容易判未登录")
    if sd:
        shape = f"长度 {len(sd)}"
        if "%2C" not in sd.upper():
            log(f"  ⚠ SESSDATA 形状可疑（{shape}，不含 %2C）：真值一般形如 `xxxx%2C1757…%2Cxxx*01`，"
                "多半是复制时被截断/解码了")
        else:
            log(f"  SESSDATA 形状正常（{shape}，含 %2C）")


def check_cookie_login(args, log) -> bool | None:
    """用 nav 接口确认 cookie 是否登录：未登录 = 只有 480P 且拿不到 AI 字幕。

    返回 True/False；网络失败时返回 None（无法确认，不能当成 cookie 失效）。
    注意：cookie 文件里写的过期时间（常见是导出工具写死的 2036 年）不算数，
    SESSDATA 的真实有效期在服务端，退出登录/改密/风控都会立刻吊销。
    """
    ck = Path(os.path.expanduser(args.cookies))
    if ck.exists():
        describe_cookie_file(ck, log)
    if not ck.exists():
        return False  # 没有 cookie 文件 = 确定未登录，不是网络未知
    try:
        import http.cookiejar
        import urllib.request
        jar = http.cookiejar.MozillaCookieJar(str(ck))
        jar.load(ignore_discard=True, ignore_expires=True)
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        op.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"),
                         ("Referer", "https://www.bilibili.com/")]
        d = json.load(op.open("https://api.bilibili.com/x/web-interface/nav", timeout=15))
        u = d.get("data") or {}
        if u.get("isLogin"):
            log(f"  cookie 登录状态：已登录 {u.get('uname')}"
                + ("（大会员）" if u.get("vipStatus") else ""))
            return True
        else:
            log("  ⚠ cookie 未登录（%s %s）：拿不到 AI 字幕，视频最高只有 480P，"
                "截图会糊；请重新导出 ~/.cookies/bilibili.txt" % (d.get("code"), d.get("message")))
            return False
    except Exception as exc:
        # 网络抖动 ≠ cookie 失效：URLError/超时重试 3 次，仍失败就按"未知"处理继续跑
        # （实测只因一次 URLError 就把整批 19 条停掉，代价太大）
        import time as _t
        for i in range(3):
            _t.sleep(3 * (i + 1))
            try:
                d = json.load(op.open("https://api.bilibili.com/x/web-interface/nav", timeout=20))
                u = d.get("data") or {}
                if u.get("isLogin"):
                    log(f"  cookie 登录状态：已登录 {u.get('uname')}（第 {i + 2} 次尝试）")
                    return True
                break
            except Exception:
                continue
        log(f"  ✗ 登录检查网络失败（{type(exc).__name__}）：无法确认登录态，"
            "这不代表 cookie 失效；先确认 VPN 与网络，再重跑")
        return None
    return False


def run_correction(vdir: Path, has_ai_en: bool, args, log, hardsub_ok: bool = False) -> dict | None:
    """有 B站英文 AI 字幕时给它一次 LLM 纠错：llm_pass 提议（硬校验）→ correct_apply 落盘。

    策略（用户定的分支）：官方/ai-zh 字幕直接当成品；有 ai-en 或可用硬字幕时纠错；
    都没有则只靠 ASR（低清 OCR 默认关），这时默认不花这次调用，--correct-always 可强制。
    """
    if not args.correct or not args.llm_auto:
        return None
    if not has_ai_en and not args.correct_always and not hardsub_ok:
        log("  跳过 LLM 纠错：既没有 ai-en 参考、也没有可用的烧录字幕（要强行纠错加 --correct-always）")
        return None
    lp = Path(__file__).with_name("llm_pass.py")
    cmd = [sys.executable, str(lp), "--dir", str(vdir)]
    if args.hotwords_file:
        cmd += ["--hotwords-file", str(args.hotwords_file)]
    rc, out, err = run(cmd, timeout=args.asr_timeout)
    for l in [x for x in (out or "").splitlines() if x.startswith("[llm]")]:
        log("  " + l)
    if rc != 0:
        log(f"  LLM 纠错提议失败（{rc}）：{(err or out or '').strip()[-200:]}")
        return None
    ap = Path(__file__).with_name("correct_apply.py")
    rc2, out2, err2 = run([sys.executable, str(ap), "--dir", str(vdir),
                           "--min-level", args.correct_min_level], timeout=600)
    for l in [x for x in (out2 or "").splitlines() if x.startswith("[correct]")]:
        log("  " + l)
    if rc2 != 0:
        log(f"  纠错应用失败（{rc2}）：{(err2 or out2 or '').strip()[-200:]}")
        return None
    hs_ops = audit_dir(vdir) / "llm" / "hardsub_ops.json"
    if hardsub_ok:
        # 重算一遍候选：hardsub 阶段产出 ops 时字幕还是 LLM 纠错前的版本，
        # 直接拿来应用会大量出现"整份字幕里没有 old"（实测新疆 20 条里 9 条因此跳过，
        # 连「凑河→凑合」这种明显的同音错字都被丢掉）。--from-blocks 不碰视频，秒级。
        hsp = Path(__file__).with_name("hardsub.py")
        rc_r, out_r, err_r = run([sys.executable, str(hsp), "--video", "x",
                                  "--dir", str(vdir), "--from-blocks", "--merge"], timeout=600)
        if rc_r != 0:
            log(f"  重算烧录候选失败（{rc_r}）：{(err_r or out_r or '').strip()[-160:]}")
    if hardsub_ok and hs_ops.exists():   # 烧录字幕给出的确定性候选（cue 级同音差异）
        rc_h, out_h, err_h = run([sys.executable, str(ap), "--dir", str(vdir),
                                  "--ops", str(hs_ops), "--min-level", "H", "--no-sweep"], timeout=600)
        for l in [x for x in (out_h or "").splitlines() if x.startswith("[correct]")][:3]:
            log("  hardsub " + l)
        if rc_h != 0:
            log(f"  hardsub 候选应用跳过（{rc_h}）：{(err_h or '').strip()[-160:]}")
    # 第三票：ASR 与烧录在同一位置各差一个字时，用全片词频/热词表投票定谁对
    # （`白族/自族`、`牦牛坪/耗牛坪` 这种两源各错一次的情况，只有第三票能判）
    if hardsub_ok:
        tv = Path(__file__).with_name("third_vote.py")
        rc_v, out_v, err_v = run([sys.executable, str(tv), "--dir", str(vdir), "--apply"], timeout=600)
        for l in [x for x in (out_v or "").splitlines() if x.startswith(("[vote]", "  ✓"))][:8]:
            log("  " + l)
        if rc_v != 0:
            log(f"  第三票跳过（{rc_v}）：{(err_v or out_v or '').strip()[-160:]}")
    # 疑点 → 画面 OCR 确认 → 确认到才改（没命中只进 _audit/review.md）
    if args.ocr_confirm:
        oc = Path(__file__).with_name("ocr_confirm.py")
        rc3, out3, err3 = run([sys.executable, str(oc), "--dir", str(vdir),
                               "--max", str(args.max_issues), "--apply"], timeout=args.asr_timeout)
        for l in [x for x in (out3 or "").splitlines() if x.startswith(("[ocr]", "  ✓", "  ·"))][:12]:
            log("  " + l)
        if rc3 != 0:
            log(f"  OCR 确认跳过（{rc3}）：{(err3 or out3 or '').strip()[-160:]}")
    return json.loads((vdir / "metadata.json").read_text(encoding="utf-8")).get("correction")


def run_hardsub(job: Job, vdir: Path, args, log, video: Path | None = None,
                has_hs: bool = True) -> dict | None:
    """烧录字幕（hardsub）提取：720p 下载到临时目录 → 多帧投票锁带 + 细条 OCR → 与 ASR 对齐。

    产出 `_audit/hardsub.jsonl`/`.srt`/`_audit/llm/hardsub_ops.json`，并作为 llm_pass 的硬证据。
    覆盖不足（<30%）时判为"无烧录字幕"，不影响后续流程。
    """
    if not getattr(args, "hardsub", False):
        return None
    if not has_hs:                       # 探测阶段就判定没有烧录字幕 → 不跑 OCR
        log("  跳过烧录字幕 OCR：探测阶段判定画面里没有硬字幕")
        return {"verdict": "no-hardsub", "probed": True, "blocks": 0}
    hs = Path(__file__).with_name("hardsub.py")
    cmd = [sys.executable, str(hs), "--video", (str(video) if video else job.bvid),
           "--dir", str(vdir),
           "--merge", "--res", str(getattr(args, "hardsub_res", 720)),
           "--step", str(getattr(args, "hardsub_step", 0.7))]
    # 探测已在 probe_hardsub_stream() 里做过；这里直接用已下载的那份视频，避免重复下载
    if getattr(args, "_stats", None) is not None:
        args._stats["hardsub"] = args._stats.get("hardsub", 0) + 1
    rc, out, err = run(cmd, timeout=getattr(args, "asr_timeout", 7200))
    for l in [x for x in (out or "").splitlines() if x.strip()][-8:]:
        log("  " + l.strip())
    if rc != 0:
        log(f"  hardsub 提取失败（{rc}）：{(err or out or '').strip()[-200:]}")
        return None
    m = json.loads((vdir / "metadata.json").read_text(encoding="utf-8")).get("hardsub")
    return m


def run_vision(vdir: Path, args, log) -> dict:
    """截图后用视觉模型生成旅行规划描述（可选，产生 API 成本）。"""
    script = Path(__file__).with_name("shots_vision.py")
    cmd = [sys.executable, str(script), "--dir", str(vdir),
           "--concurrency", str(getattr(args, "vision_concurrency", 4)),
           "--model", getattr(args, "vision_model", "gpt-6-luna")]
    rc, out, err = run(cmd, timeout=getattr(args, "asr_timeout", 7200))
    for l in [x for x in (out or "").splitlines() if x.strip()][-6:]:
        log("  " + l.strip())
    m = re.search(r"完成：ok (\d+) / failed (\d+) / skipped (\d+) / 成本 \$([0-9.]+)", out or "")
    if m:
        return {"ok": int(m.group(1)), "failed": int(m.group(2)),
                "skipped": int(m.group(3)), "cost": float(m.group(4))}
    if rc != 0:
        log(f"  视觉解读失败（{rc}）：{(err or out or '').strip()[-200:]}")
    return {"ok": 0, "failed": 1, "skipped": 0, "cost": 0.0}


def run_shots(video: Path, work: Path, vdir: Path, job: Job, args, log) -> int:
    """从视频里挑信息卡/表格/地图存成截图 + 文本。

    检测在已下载的低清视频上做（顺序解码，快）；成品帧优先用 B 站直链远端 seek 抓取
    （1080p 单帧 0.3–1 秒，不下整片），直链拿不到时退回低清帧。
    """
    script = Path(__file__).with_name("shots.py")
    remote = None
    if args.shots_height and args.shots_height > 0:
        fmt = f"bv*[height<={args.shots_height}]/bv*"
        rc, out, err = run(yt_dlp_base(args) + ["-g", "-f", fmt, job.url], timeout=300)
        urls = [u for u in (out or "").split() if u.startswith("http")]
        if urls:
            remote = urls[0]
            wh = probe_stream_size(remote, log)
            if wh:
                log(f"  截图高清源：远端直链 {wh[0]}x{wh[1]}（seek 抓帧，不下整片）")
                if wh[0] < 1280:
                    log(f"  ⚠ 源最高只有 {wh[1]}P：B站未登录时只给 480P、也拿不到 AI 字幕——请更新 ~/.cookies/bilibili.txt")
            else:
                log("  截图高清源：远端直链（seek 抓帧，不下整片）")
        else:
            log(f"  直链获取失败，退回低清帧：{err.strip()[-140:]}")
    cmd = [sys.executable, str(script), "--video", str(video), "--out", str(vdir / SNAP_DIR),
           "--step", str(args.shots_step), "--bvid", job.bvid,
           "--json", str(vdir / SNAP_DIR / "shots.jsonl"),
           "--audit-dir", str(audit_dir(vdir))]
    srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
    if srt:  # 用字幕语义预测“这一帧可能在讲图/表/价格/站点”
        cmd += ["--srt", str(srt)]
    if remote:
        cmd += ["--remote-url", remote]  # 直链自带签名，不需要 cookie；也不带 cookie 更安全（ps 可见）
    rc, out, err = run(cmd, timeout=args.asr_timeout)
    hits = [l for l in (out or "").splitlines() if l.startswith("[shots]")]
    n = 0
    for line in hits:
        log(f"  {line}")
        m = re.search(r"保留 (\d+) 张", line)
        if m:
            n = int(m.group(1))
    if rc != 0 and not hits:
        log(f"  截图失败（不影响字幕）：{err.strip()[-200:]}")
    return n


def parse_srt_rows(text: str) -> list[dict]:
    """SRT 文本 → [{start,end,text}]（与主流程同一套解析）。"""
    rows = []
    for blk in re.split(r"\n\s*\n", text.strip()):
        lines = blk.strip().splitlines()
        if len(lines) < 3 or "-->" not in lines[1]:
            continue

        def sec(t: str) -> float:
            t = t.replace(".", ",")
            hh, mm, rest = t.split(":")
            ss, ms = rest.split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000

        a, b = [x.strip() for x in lines[1].split("-->")[:2]]
        txt = " ".join(lines[2:]).strip()
        if txt:
            rows.append({"start": round(sec(a), 2), "end": round(sec(b), 2), "text": txt})
    return rows


def find_vdir_by_bvid(out_root: Path, bvid: str) -> Path | None:
    for mf in out_root.rglob("metadata.json"):
        try:
            if json.loads(mf.read_text(encoding="utf-8")).get("bvid") == bvid:
                return mf.parent
        except Exception:
            continue
    return None


def refresh_one(job: Job, out_root: Path, args, log) -> dict:
    """只下 AI 字幕（不下视频）刷新已有产物。

    有 官方/ai-zh → 直接换成它；只有 ai-en → 用它纠错现有 ASR 稿；都没有 → 只整理段末句号
    并重同步截图索引（snap/shots.jsonl、shots.md 里的字幕上下文是纠错前的，必须刷新）。
    """
    vdir = find_vdir_by_bvid(out_root, job.bvid)
    if vdir is None:
        log("  跳过：本地还没有这条的产物")
        return {"status": "skipped", "bvid": job.bvid}
    work = Path(tempfile.mkdtemp(prefix="sub_refresh_"))
    try:
        zh, en = try_subtitle(job, work, args, log)
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        if not srt:
            log("  跳过：目录里没有中文字幕文件")
            return {"status": "skipped", "bvid": job.bvid}
        rows = parse_srt_rows(srt.read_text(encoding="utf-8", errors="replace"))
        adir = audit_dir(vdir)
        if not (adir / "subtitle.raw.srt").exists():
            shutil.copy2(srt, adir / "subtitle.raw.srt")
            jl0 = [p for p in vdir.glob("*.jsonl") if "ai-en" not in p.name]
            if jl0:
                shutil.copy2(jl0[0], adir / "subtitle.raw.jsonl")

        src = None
        if zh:
            new_rows = parse_srt_rows(zh.read_text(encoding="utf-8", errors="replace"))
            if new_rows:
                rows = new_rows
                with srt.open("w", encoding="utf-8") as f:
                    for i, r in enumerate(rows, 1):
                        f.write(f"{i}\n{srt_ts(r['start'])} --> {srt_ts(r['end'])}\n{r['text']}\n\n")
                dump_jsonl(vdir / f"{srt.stem}.jsonl", rows, job)
                log(f"  已用中文字幕替换：{len(rows)} 段")
                # 截图索引里的字幕上下文还是旧稿，刷新一遍
                run([sys.executable, str(Path(__file__).with_name("correct_apply.py")),
                     "--dir", str(vdir), "--resync-only"], timeout=600)
                src = "ai-zh"
        if src is None and en:
            shutil.copy2(en, adir / "subtitle.ai-en.srt")
            log("  有 ai-en：用它对现有 ASR 稿纠错")
            corr = run_correction(vdir, True, args, log)
            if corr:
                log(f"  纠错落地 {corr.get('applied')} 处（候选 {corr.get('ops_total')}，"
                    f"剥句号 {corr.get('trailing_period_stripped')}，截图重同步 {corr.get('shots_resynced')}）")
                src = "asr+ai-en校正"
        if src is None:
            log("  没有可用字幕：只整理段末句号 + 重同步截图索引")
            run([sys.executable, str(Path(__file__).with_name("correct_apply.py")),
                 "--dir", str(vdir)], timeout=600)

        mf = vdir / "metadata.json"
        m = json.loads(mf.read_text(encoding="utf-8"))
        if src:
            m["subtitle_source"] = src
        m["refreshed_at"] = datetime.now().isoformat(timespec="seconds")
        m["llm_usage"] = collect_llm_usage(vdir)
        m["files"] = list_files(vdir)
        mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"status": "ok", "bvid": job.bvid, "source": src or "unchanged",
                "segments": len(rows), "path": str(vdir)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def process(job: Job, out_root: Path, args, log, index: "Index | None" = None) -> dict:
    meta = {
        "bvid": job.bvid, "url": f"https://www.bilibili.com/video/{job.bvid}",
        "title": job.title, "uploader": job.up, "uploader_id": job.uploader_id,
        "collection": job.collection, "part": job.part,
        "duration_s": job.duration, "upload_date": job.upload_date,
        "deep_link_template": DEEP_LINK,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "degraded": [],
    }
    degraded: list[str] = []
    # 幂等：索引里已有这个 BV 且目录还在 → 跳过（重跑合集只处理新增条目）
    if not args.force and index and index.has(job.bvid, out_root):
        rec = index.videos[job.bvid]
        log(f"  跳过（索引已收录 {rec.get('processed_at', '')[:10]}）：{rec.get('path')}")
        return {"status": "skipped", "bvid": job.bvid, "path": str(out_root / rec["path"])}
    # 兜底：索引缺失但目录已在（bvid 一致）
    guess = Path(out_root, safe_name(job.up), safe_name(job.collection) if job.collection else "", job.video_dir)
    if not args.force and guess.exists() and any(guess.glob("*.srt")):
        mf = guess / "metadata.json"
        old = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
        if old.get("bvid") == job.bvid:
            log(f"  跳过（目录已存在）：{guess.relative_to(out_root)}")
            return {"status": "skipped", "bvid": job.bvid, "path": str(guess)}

    work = Path(tempfile.mkdtemp(prefix="bili_"))
    log(f"  工作目录 {work}")
    try:
        sub, en_sub = try_subtitle(job, work, args, log)
        if sub:
            log("  命中 AI 字幕")
            if getattr(args, "_stats", None) is not None:
                args._stats["sub"] += 1
            rows = []
            from_ = sub.read_text(encoding="utf-8", errors="replace")
            for blk in re.split(r"\n\s*\n", from_.strip()):
                lines = blk.strip().splitlines()
                if len(lines) < 3 or "-->" not in lines[1]:
                    continue
                a, b = [x.strip() for x in lines[1].split("-->")]
                def sec(t):
                    t = t.replace(".", ",")
                    hh, mm, rest = t.split(":")
                    ss, ms = rest.split(",")
                    return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000
                txt = " ".join(lines[2:]).strip()
                if txt:
                    rows.append({"start": round(sec(a), 2), "end": round(sec(b), 2), "text": txt})
            meta["subtitle_source"] = "ai-zh"
            meta["segment_count"] = len(rows)
            vdir = write_outputs(job, out_root, rows, meta, None, args, log)
            mf = vdir / "metadata.json"
            m2 = json.loads(mf.read_text(encoding="utf-8"))
            if args.shots:
                # 字幕轨分支以前直接返回，导致 ai-zh 视频一条截图都没有（且不记降级）
                try:
                    log(f"  截图：下 {args.height}p 做检测（成品帧走远端直链）…")
                    shot_src = download_video(job, work, args.height, args, log, tag="shots")
                    n_shots = run_shots(shot_src, work, vdir, job, args, log)
                    m2["shots"] = n_shots
                    m2["shot_step_s"] = args.shots_step
                    m2["shot_height"] = args.shots_height
                    if getattr(args, "_stats", None) is not None:
                        args._stats["shots"] += int(n_shots or 0)
                    if getattr(args, "vision", False) and n_shots:
                        m2["vision"] = run_vision(vdir, args, log)
                except Exception as exc:                   # noqa: BLE001
                    degraded.append("shots-failed")
                    log(f"  截图失败（不影响字幕）：{exc}")
            m2["degraded"] = degraded
            m2["llm_usage"] = collect_llm_usage(vdir)
            m2["files"] = list_files(vdir)
            mf.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
            record_index(index, out_root, job, vdir, "ai-zh", len(rows), None)
            return {"status": "ok", "bvid": job.bvid, "source": "ai-zh", "segments": len(rows),
                    "path": str(vdir), "degraded": degraded}

        # ⚠ 每条视频必须复位"当前热词"：auto_hotwords() 以前把结果写回 args.hotwords，
        # 而它的"是否已有热词"判断也读 args.hotwords —— 于是第一条生成完，后面每条都被判成
        # "已有热词"而跳过生成，整条合集共用第一条的热词表（实测 55 词 100% 相同）。
        args.hotwords = getattr(args, "hotwords_user", "")
        # 无字幕 → 只下音频做 ASR；视频按需下载（方案 A：任何一条视频最多下载一份）
        log("  无字幕，下载音频（ASR 只需要音频轨）…")
        audio = download_audio(job, work, args, log)
        video = None
        hw_txt = auto_hotwords(job, work, args, log)
        if getattr(args, "_stats", None) is not None:
            args._stats["asr"] += 1
        rows, engine_results = transcribe_engines(audio, work, args, log)
        # ASR 偶发语言误判：段落里混进成串英文，写盘前就清掉（明细进 _audit）
        # 重复吐字不在这里合并：只在模型标了「漏字多字」的行上做（见 correct_apply.dedup_flagged）
        n_lat, lat_log, lat_keep = clean_latin_runs(rows)
        if n_lat:
            log(f"  清理粘连英文（ASR 语言误判）{n_lat} 处")
        if lat_keep:
            log(f"  保留真实英文 {len(lat_keep)} 处（短词/驼峰专名/带空格的英文句子）")
        if not args.keep_trailing_period:
            n_pp = strip_trailing_period(rows)
            if n_pp:
                log(f"  段末软标点（，、；）已去 {n_pp} 处；句号/问号保留（整篇标点，段末即句末）")
        # ---- 方案 A：先探测有没有烧录字幕，再决定下载哪一档视频 ----
        has_hs = False
        if getattr(args, "hardsub", False):
            has_hs = probe_hardsub_stream(job, work, args, log)
        if has_hs:
            hs_res = int(getattr(args, "hardsub_res", 720))
            video = download_video(job, work, hs_res, args, log, tag="hs")
            meta["video_height_limit"] = hs_res
            meta["video_role"] = f"{hs_res}p：烧录字幕 OCR + 截图检测（同一份，复用）"
        elif args.shots or args.ocr:
            video = download_video(job, work, args.height, args, log, tag="low")
            meta["video_height_limit"] = args.height
            meta["video_role"] = f"{args.height}p：截图检测" + ("+低清抽帧OCR" if args.ocr else "")
        else:
            meta["video_height_limit"] = None
            meta["video_role"] = "无（不需要视频：无烧录字幕且不做截图）"
            log("  不需要视频：无烧录字幕、也未开截图 → 只保留音频跑 ASR")
        ocr_rows = ocr_frames(video, args.ocr_step, log) if (args.ocr and video) else []
        engines = "+".join(engine_results.keys())
        meta.update({
            "subtitle_source": f"asr-{engines}", "asr_engines": list(engine_results.keys()),
            "asr_model": args.model if "whisper" in engine_results else None,
            "hotwords": (args.hotwords.split() if args.hotwords else []),
            "hotwords_source": ("file" if args.hotwords_file else
                                ("llm:title+desc+tags" if hw_txt else "manual")),
            "media_files": [(video.name if video else None), audio.name],
            "ocr_frames_with_text": len(ocr_rows),
            "segment_count": len(rows),
        })
        vdir = write_outputs(job, out_root, rows, meta, ocr_rows, args, log)
        if hw_txt and hw_txt.exists():  # 自动热词表留档（复现/人工增删都用得上）
            shutil.copy2(hw_txt, audit_dir(vdir) / "hotwords.txt")
            mfh = vdir / "metadata.json"
            m2 = json.loads(mfh.read_text(encoding="utf-8"))
            m2["hotwords_source"] = "llm:title+desc+tags"
            m2["files"] = list_files(vdir)
            mfh.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
        if en_sub:  # 先落 ai-en：纠错要用它当证据
            shutil.copy2(en_sub, audit_dir(vdir) / "subtitle.ai-en.srt")
        hs = run_hardsub(job, vdir, args, log, video=video, has_hs=has_hs)   # 复用上面那份视频
        hs_ok = bool(hs and hs.get("verdict") == "usable")
        if getattr(args, "hardsub", False):
            if hs is None:
                degraded.append("hardsub-failed")
            elif hs.get("verdict") == "bad-ocr":
                degraded.append("hardsub-bad-ocr")
        correction = run_correction(vdir, bool(en_sub), args, log, hardsub_ok=hs_ok)
        if correction:
            log(f"  纠错落地 {correction.get('applied')} 处（跳过 {correction.get('skipped')}，"
                f"候选 {correction.get('ops_total')}）")
        elif (en_sub or hs_ok) and args.correct and args.llm_auto:
            degraded.append("correction-failed")
        _u = collect_llm_usage(vdir)["total"]
        if _u.get("calls"):
            log(f"  LLM token in {_u['prompt_tokens']} / out {_u['completion_tokens']}"
                f" / ${_u['cost']:.4f}")
        shot_src = video
        if args.shots and shot_src is None:
            # 烧录阶段自己下载的 720p 用完即删；只下过音频时这里没有视频可扫描
            # → 补一份低清（截图检测只需要低清，成品帧走远端 1080p 直链）
            try:
                log("  截图需要一份低清视频做检测，补下 480p…")
                shot_src = download_video(job, work, args.height, args, log, tag="shots")
            except Exception as exc:                       # noqa: BLE001
                degraded.append("shots-no-video")
                log(f"  截图跳过：拿不到低清视频（{exc}）")
        if args.shots and shot_src is not None:
            video = shot_src
            try:
                n_shots = run_shots(video, work, vdir, job, args, log)
                mf = vdir / "metadata.json"
                m2 = json.loads(mf.read_text(encoding="utf-8"))
                m2["shots"] = n_shots
                if getattr(args, "_stats", None) is not None:
                    args._stats["shots"] += int(n_shots or 0)
                m2["shot_step_s"] = args.shots_step
                m2["shot_height"] = args.shots_height
                if getattr(args, "vision", False) and n_shots:
                    vm = run_vision(vdir, args, log)
                    m2["vision"] = vm
                    if vm.get("failed"):
                        degraded.append("vision-failed")
                m2["files"] = list_files(vdir)
                mf.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as exc:
                degraded.append("shots-failed")
                log(f"  截图失败（不影响字幕）：{exc}")
        if degraded:
            log(f"  ⚠ 降级：{', '.join(degraded)}")
        if len(engine_results) > 1:  # 双引擎：把两版原始转写都留下来，供不一致性比较
            for name, rs in engine_results.items():
                dump_jsonl(audit_dir(vdir) / f"{safe_name(job.title, 100)}.engine-{name}.jsonl", rs, job)
            log(f"  已保留两版原始转写（_audit/*.engine-*.jsonl）供对比")
        if en_sub:  # 标记有 ai-en 参考（文件已在上面落盘）
            mf = vdir / "metadata.json"
            m2 = json.loads(mf.read_text(encoding="utf-8"))
            m2["files"] = list_files(vdir)
            m2["ai_en_reference"] = True
            mf.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
        usage = collect_llm_usage(vdir)
        mf = vdir / "metadata.json"
        m2 = json.loads(mf.read_text(encoding="utf-8"))
        m2["degraded"] = degraded
        m2["llm_usage"] = usage
        m2["files"] = list_files(vdir)
        mf.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
        record_index(index, out_root, job, vdir, f"asr-{engines}", len(rows), len(ocr_rows))
        return {"status": "ok", "bvid": job.bvid, "source": f"asr-{engines}",
                "segments": len(rows), "ocr_frames": len(ocr_rows), "path": str(vdir),
                "degraded": degraded, "llm_usage": usage,
                "shots": (json.loads((vdir / "metadata.json").read_text(encoding="utf-8")).get("shots")
                          if (vdir / "metadata.json").exists() else None)}
    finally:
        if not args.keep_media:
            shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- main
def main() -> int:
    sanitize_sys_path()
    ap = argparse.ArgumentParser(description="B站视频/合集 → 字幕（RAG 友好，处理完删除媒体）")
    ap.add_argument("urls", nargs="*")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "subtitles"))
    ap.add_argument("--log-dir", default=str(Path(__file__).resolve().parents[1] / "logs" / "download"),
                    help="日志目录（默认项目根目录下 logs/download/，与 --out 无关，已 gitignore）")
    ap.add_argument("--collection", default=None,
                    help="单视频链接时强制归入该合集目录名（补跑用，保持目录结构一致）")
    ap.add_argument("--cookies", default=str(Path.home() / ".cookies/bilibili.txt"))
    ap.add_argument("--height", type=int, default=480,
                    help="无烧录字幕时那份视频的高度（只服务截图检测；ASR 用音频轨）")
    ap.add_argument("--max-age-years", type=float, default=3.0,
                    help="只处理最近 N 年发布的视频（默认 3；0=不限；合集条目会逐条补发布日期）")
    ap.add_argument("--model", default="small")
    ap.add_argument("--engine", default="paraformer", choices=["paraformer", "whisper", "both"],
                    help="ASR 引擎：paraformer(FunASR,16x,支持热词) / whisper / both(双引擎留两版)")
    ap.add_argument("--funasr-python",
                    default=os.environ.get("FUNASR_PYTHON", str(Path.home() / ".venvs/asr-test/bin/python")),
                    help="装了 funasr+torch 的 Python 解释器（默认 ~/.venvs/asr-test/bin/python 或 $FUNASR_PYTHON）")
    ap.add_argument("--hotwords", default="", help="空格分隔的热词（地名等）")
    ap.add_argument("--hotwords-file", default=None, help="热词文件（一行一个或空格分隔；给了就优先，不再自动生成）")
    ap.add_argument("--hotwords-auto", dest="hotwords_auto", action="store_true", default=True,
                    help="默认开：无字幕、需 ASR 时用 标题+简介+tags 让模型生成热词（每条 1 次调用）")
    ap.add_argument("--no-hotwords-auto", dest="hotwords_auto", action="store_false")
    ap.add_argument("--threads", type=int, default=min(4, os.cpu_count() or 4),
                    help="ASR 线程数（默认 min(4, CPU 数)）")
    ap.add_argument("--max-gap", type=int, default=600, help="paraformer 切段间隙（毫秒）")
    ap.add_argument("--punc", dest="punc", action="store_true", default=True,
                    help="paraformer 段落后加标点（ct-punc）")
    ap.add_argument("--no-punc", dest="punc", action="store_false")
    ap.add_argument("--asr-timeout", type=int, default=1800,
                    help="ASR 单次上限（默认 1800；实际还会按音频时长×3 收紧）")
    ap.add_argument("--ocr", dest="ocr", action="store_true", default=False,
                    help="低清(<=480p)全帧抽帧 OCR（默认关）：它写的 _audit/ocr.txt 会进 llm_pass 当证据，"
                         "而低清 OCR 会把「梯队/景台」认成「标队/骨台」——画面文字证据请用 720p 烧录字幕")
    ap.add_argument("--no-ocr", dest="ocr", action="store_false")
    ap.add_argument("--probe", dest="probe", action="store_true", default=True,
                    help="合集条目缺标题时逐条补元数据（默认开）")
    ap.add_argument("--no-probe", dest="probe", action="store_false")
    ap.add_argument("--ocr-step", type=float, default=60)
    ap.add_argument("--hardsub", dest="hardsub", action="store_true", default=True,
                    help="提取烧录字幕当证据（默认开；无烧录字幕的视频会自动跳过）")
    ap.add_argument("--no-hardsub", dest="hardsub", action="store_false")
    ap.add_argument("--hardsub-res", type=int, default=720, help="烧录字幕用的清晰度（默认 720）")
    ap.add_argument("--hardsub-step", type=float, default=0.7, help="烧录字幕抽帧步长（秒）")
    ap.add_argument("--shots", dest="shots", action="store_true", default=True,
                    help="顺带截取信息卡/表格/地图（默认开）")
    ap.add_argument("--no-shots", dest="shots", action="store_false")
    ap.add_argument("--shots-only", action="store_true",
                    help="只补截图：给已处理过的视频下 480p 做检测 + 远端 1080p 抓帧，不重跑 ASR/烧录")
    ap.add_argument("--shots-step", type=float, default=5.0, help="截图抽样步长（秒）")
    ap.add_argument("--shots-height", type=int, default=1080,
                    help="截图用高清源的高度上限（默认 1080；远端 seek 抓帧，不增加下载量；0=用 ASR 那版低清）")
    ap.add_argument("--vision", action="store_true",
                    help="截图后用视觉模型生成旅行规划描述（默认关；会产生 API 成本）")
    ap.add_argument("--vision-model", default="gpt-6-luna")
    ap.add_argument("--vision-concurrency", type=int, default=4)
    ap.add_argument("--txt", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stop-file", default="",
                    help="优雅停止标记文件（默认 logs/STOP，与 --log-dir 无关）：存在则处理完当前条后退出")
    ap.add_argument("--correct", dest="correct", action="store_true", default=True,
                    help="有 ai-en 时用 LLM 纠错并落盘（默认开）")
    ap.add_argument("--no-correct", dest="correct", action="store_false")
    ap.add_argument("--correct-always", action="store_true",
                    help="没有 ai-en 也做一次 LLM 纠错（多一次模型调用）")
    ap.add_argument("--ocr-confirm", dest="ocr_confirm", action="store_true", default=True,
                    help="对模型报的疑点做画面 OCR 确认（默认开，没命中不改）")
    ap.add_argument("--no-ocr-confirm", dest="ocr_confirm", action="store_false")
    ap.add_argument("--max-issues", type=int, default=8, help="每条视频最多确认几个疑点")
    ap.add_argument("--correct-min-level", default="M", choices=["H", "M", "L"],
                    help="只应用该级别及以上的纠错（默认 M）")
    ap.add_argument("--llm-auto", dest="llm_auto", action="store_true", default=True,
                    help="允许管线自动调模型（默认开）")
    ap.add_argument("--no-llm-auto", dest="llm_auto", action="store_false")
    ap.add_argument("--allow-anonymous", action="store_true",
                    help="cookie 无效也照跑（只会有 480P、无 AI 字幕，截图与 OCR 都会退化）")
    ap.add_argument("--num-norm", dest="num_norm", action="store_true", default=True,
                    help="中文数字规范化成阿拉伯数字（默认开：道路编号/百分数/日期/车次/长数字）")
    ap.add_argument("--no-num-norm", dest="num_norm", action="store_false")
    ap.add_argument("--keep-trailing-period", action="store_true",
                    help="保留 ASR 分段末尾的句号（默认剥掉：分段是我们切的，段末「。」多是假句号）")
    ap.add_argument("--refresh-subs", default=None, metavar="合集目录或名称",
                    help="只下 AI 字幕刷新已有产物（不下视频、不跑 ASR）：传合集目录路径或合集名")
    ap.add_argument("--check-cookie", action="store_true",
                    help="只检查 B 站 cookie 登录状态然后退出（0=已登录，2=未登录，3=网络无法确认）")
    ap.add_argument("--reindex", action="store_true",
                    help="只重建 subtitles/index.json + index.md（从各视频 metadata.json 扫描），"
                         "不处理视频，也不访问 B 站")
    ap.add_argument("--sleep-min", type=float, default=10)
    ap.add_argument("--sleep-max", type=float, default=20)
    ap.add_argument("--keep-media", action="store_true")
    args = ap.parse_args()
    if not args.urls and not args.reindex and not args.check_cookie and not args.refresh_subs:
        ap.error("需要至少一个 B站链接（或用 --reindex 只重建索引）")
    if args.hotwords_file:  # 热词表：一行一个或空格/逗号分隔，整行 # 开头为注释
        hp = Path(os.path.expanduser(args.hotwords_file))
        if hp.exists():
            raw = "\n".join(l for l in hp.read_text(encoding="utf-8").splitlines()
                            if not l.strip().startswith("#"))
            words = [w.strip() for w in re.split(r"[\s,，、]+", raw) if w.strip()]
            merged = (args.hotwords.split() if args.hotwords else []) + words
            args.hotwords = " ".join(dict.fromkeys(merged))
            print(f"[hotwords] 从 {hp.name} 载入 {len(words)} 个，去重后共 {len(args.hotwords.split())} 个")
        else:
            print(f"[hotwords] 文件不存在，忽略：{hp}")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_root = Path(os.path.expanduser(args.out))
    log_dir = Path(os.path.expanduser(args.log_dir))
    log_dir.mkdir(parents=True, exist_ok=True)
    log = Log(log_dir / f"run-{stamp}.log")
    manifest = log_dir / "manifest.jsonl"
    log(f"输出根目录：{out_root}")

    pruned = prune_temp()
    if pruned:
        log(f"清理了上次异常退出的临时文件 {pruned} 个（cookie 副本/抽帧图/工作目录）")

    if args.reindex:  # 纯本地重建：不检查 cookie、不访问 B 站
        lock = acquire_run_lock(out_root, log)
        if lock is None:
            log(f"✗ {out_root}/.run.lock 被其他进程占用（另一轮处理正在跑），本次退出以免覆盖索引")
            return 2
        index = Index(out_root)
        n = index.rescan(rebuild_collections=True)
        index.save()
        log(f"重建完成：{n} 个视频 / {len(index.collections)} 个合集 → {index.path}"
            "（source_url/last_checked 只能从旧索引沿用）")
        return 0

    ck = Path(os.path.expanduser(args.cookies))
    if not ck.exists():
        log(f"⚠ 没有 cookie 文件（{ck}）：B 站不会返回 AI 字幕，所有视频都会走 ASR"
            "（更慢；如需字幕轨请放一份 Netscape 格式 cookie）")
    else:
        try:
            if "SESSDATA" not in ck.read_text(encoding="utf-8", errors="ignore"):
                log(f"⚠ {ck} 里没有 SESSDATA：AI 字幕大概率不可见，将走 ASR")
        except Exception:
            pass

    logged_in = check_cookie_login(args, log)
    if args.check_cookie:
        if logged_in is None:
            log("cookie 检查无法确认（网络/VPN 问题）：这不代表 cookie 失效，请检查网络后重试")
            return 3
        log("cookie 检查结束：%s" % ("已登录" if logged_in else "未登录（需要重新导出 cookie）"))
        return 0 if logged_in else 2
    if logged_in is None:
        log("⚠ 无法确认登录态（网络问题）：继续跑；若随后请求失败，先检查 VPN/网络，不要急着换 cookie")
    # 未登录就别白跑：只有 480P（截图糊、OCR 认错字）、拿不到 ai-zh/ai-en 字幕
    if logged_in is False and not args.allow_anonymous and not args.dry_run:
        log("✗ cookie 无效，已停止（不浪费一轮下载/ASR）：")
        log("  未登录时：拿不到 ai-zh/ai-en 字幕、视频最高 480P → 截图糊、OCR 把“九寨沟”认成“九容沟”")
        log("  修好 cookie 后重跑；确实要匿名跑（接受低清）加 --allow-anonymous")
        return 2
    args.hotwords_user = args.hotwords or ""      # 用户显式给的（--hotwords），逐条复位用
    index = Index(out_root)
    log(f"索引：已收录 {len(index.videos)} 个视频（{index.path}）")
    cache = load_meta_cache(args, index)
    if cache:
        log(f"  元数据缓存：{len(cache)} 条（7 天内不再向 B 站逐条要标题/时长）")

    lock = acquire_run_lock(out_root, log)
    if lock is None:
        log(f"✗ {out_root}/.run.lock 被其他进程占用（另一轮处理正在跑），本次退出以免重复下载/覆盖索引")
        return 2

    if args.refresh_subs:  # 只下 AI 字幕刷新（绝不下视频）
        target = Path(os.path.expanduser(args.refresh_subs))
        if not target.is_dir():
            cands = [p for p in out_root.rglob(str(args.refresh_subs)) if p.is_dir()]
            target = cands[0] if cands else None
        if target is None:
            log(f"✗ 找不到合集目录：{args.refresh_subs}")
            return 2
        vdirs = sorted(p.parent for p in Path(target).rglob("metadata.json"))
        log(f"刷新模式：{len(vdirs)} 条（只下 AI 字幕，不动视频）")
        done = skipped = failed = 0
        for i, vd in enumerate(vdirs, 1):
            m = json.loads((vd / "metadata.json").read_text(encoding="utf-8"))
            job = Job(bvid=m.get("bvid") or "", url=m.get("url") or "", title=m.get("title") or vd.name,
                      duration=m.get("duration_s"), up=m.get("uploader") or "",
                      collection=m.get("collection"), video_dir=vd.name)
            log(f"({i}/{len(vdirs)}) {job.bvid} {job.title[:40]}")
            try:
                r = refresh_one(job, out_root, args, log)
                if r.get("status") == "ok":
                    done += 1
                    log(f"  → {r.get('source')} / {r.get('segments')} 段")
                else:
                    skipped += 1
            except Exception as exc:
                failed += 1
                log(f"  ✗ {type(exc).__name__}: {exc}")
        log(f"刷新完成：成功 {done} / 跳过 {skipped} / 失败 {failed}")
        return 0 if failed == 0 else 1

    jobs: list[Job] = []
    for u in args.urls:
        log(f"枚举：{u}")
        jobs += resolve(u, args, log)
    jobs = filter_by_age(jobs, args, log)
    known = [j for j in jobs if index.has(j.bvid, out_root)]
    new = [j for j in jobs if not index.has(j.bvid, out_root)]
    log(f"共 {len(jobs)} 个视频：已处理 {len(known)} / 新增 {len(new)}"
        + ("" if args.force else "（已处理的会跳过，--force 可强制重做）"))
    if args.collection:  # 单视频补跑时强制落到合集目录，避免出现第二套结构
        for j in jobs:
            j.collection = safe_name(args.collection)
    if getattr(args, "shots_only", False):
        n_all = 0
        for j in jobs:
            vdir = find_vdir_by_bvid(out_root, j.bvid)
            if not vdir:
                log(f"  ✗ {j.bvid} 没有已处理产物（先正常跑一遍）")
                continue
            work = Path(tempfile.mkdtemp(prefix="bili_shots_"))
            n = 0
            try:
                v = download_video(j, work, args.height, args, log, tag="shots")
                n = run_shots(v, work, vdir, j, args, log)
            except Exception as exc:                       # noqa: BLE001
                log(f"  ✗ {vdir.name[:40]}：{type(exc).__name__}: {exc}")
            finally:
                shutil.rmtree(work, ignore_errors=True)
            mf = vdir / "metadata.json"
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
                m["shots"] = n
                m["shot_step_s"] = args.shots_step
                m["shot_height"] = args.shots_height
                if getattr(args, "vision", False) and n:
                    m["vision"] = run_vision(vdir, args, log)
                m["files"] = list_files(vdir)
                mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as exc:                       # noqa: BLE001
                log(f"  metadata 更新失败：{exc}")
            log(f"  {vdir.name[:40]} 截图 {n} 张")
            n_all += n
        log(f"截图补跑完成：{n_all} 张")
        return 0

    if args.dry_run:
        for j in jobs:
            rel = "/".join(x for x in [j.up, j.collection or "", j.video_dir] if x)
            tag = "旧" if index.has(j.bvid, out_root) else "新"
            print(f"  [dry:{tag}] {j.bvid} {int(j.duration or 0)}s  {rel}")
        return 0

    stats = {"asr": 0, "sub": 0, "hardsub": 0, "hw_videos": 0, "hw_in": 0, "hw_out": 0,
             "shots": 0, "llm_in": 0, "llm_out": 0, "llm_cost": 0.0}
    args._stats = stats
    ok = fail = skip = degraded_n = 0
    for i, j in enumerate(jobs, 1):
        # 优雅停止：想要"跑完当前这条就停"时，创建 logs/STOP（或 --stop-file 指定的文件），
        # 循环在**下一条开始前**退出，不会把正在处理的那条切断。
        stopf = Path(os.path.expanduser(
            getattr(args, "stop_file", "") or (Path(__file__).resolve().parents[1] / "logs" / "STOP")))
        if stopf.exists():
            log(f"检测到停止标记 {stopf}：完成 {i - 1}/{len(jobs)} 条后停止（删掉该文件可继续）")
            break
        log(f"({i}/{len(jobs)}) {j.bvid} {j.title[:40]}")
        res = None
        try:
            res = process(j, out_root, args, log, index)
            if res["status"] == "skipped":
                skip += 1
            else:
                ok += 1
                if res.get("degraded"):
                    degraded_n += 1
                log(f"  → {res['source']} / {res.get('segments')} 段 → {res['path']}")
        except RuntimeError as e:
            fail += 1
            log(f"  ✗ {e}")
            if BLOCK_PAT.search(str(e)):
                log("遇到风控，停止后续处理（已完成的保留）")
                break
        except Exception as e:
            fail += 1
            log(f"  ✗ {type(e).__name__}: {e}")
            log(traceback.format_exc(limit=2))
        rec = {"bvid": j.bvid, "title": j.title, "up": j.up, "collection": j.collection,
               "at": datetime.now().isoformat(timespec="seconds")}
        if isinstance(res, dict):
            rec.update({k: res.get(k) for k in ("status", "source", "segments", "shots", "path",
                                                "degraded", "llm_usage")
                        if res.get(k) is not None})
            u = (res.get("llm_usage") or {}).get("total") or {}
            stats["llm_in"] += int(u.get("prompt_tokens") or 0)
            stats["llm_out"] += int(u.get("completion_tokens") or 0)
            stats["llm_cost"] += float(u.get("cost") or 0)
        else:
            rec["status"] = "failed"
        with manifest.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if isinstance(res, dict) and res.get("status") == "skipped":
            continue  # 跳过条目没发任何请求，没必要再等一轮随机间隔（合集重跑时省十几分钟）
        if i < len(jobs):
            s = random.uniform(args.sleep_min, args.sleep_max)
            log(f"  … 等待 {s:.0f}s")
            time.sleep(s)

    # 记录各合集的来源链接 + 当前条目快照，方便以后判断“合集有没有更新”
    groups: dict[tuple, list[str]] = {}
    for j in jobs:
        if j.collection:
            groups.setdefault((j.up, j.collection, j.source), []).append(j.bvid)
    for (up, coll, src), bvids in groups.items():
        index.note_collection(up, coll, src, bvids)

    save_meta_cache(args)
    log(f"完成：成功 {ok}（其中降级 {degraded_n}） / 跳过 {skip} / 失败 {fail}；日志 {log.path}")
    if stats["hw_videos"] or stats["asr"] or stats["sub"] or stats.get("hardsub"):
        log(f"汇总：字幕轨 {stats['sub']} 条 / ASR {stats['asr']} 条 / 烧录字幕 {stats.get('hardsub', 0)} 条"
            f" / 自动热词 {stats['hw_videos']} 条"
            f"（热词 token in {stats['hw_in']} / out {stats['hw_out']}）"
            f" / LLM token in {stats['llm_in']} / out {stats['llm_out']} / ${stats['llm_cost']:.4f}"
            f" / 截图 {stats['shots']} 张")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
