#!/usr/bin/env python3
"""kb_segment.py — 把 subtitles/ 转成知识库语料（section + passage）。

输入：subtitles/<up>/<合集>/<视频>/{metadata.json,<标题>.jsonl}
输出：derived/segments/<同样的相对目录>/{segments.json,passages.jsonl}
索引：derived/segments/index.json（按 BILI:{bvid} 记录 source_hash/模型/段数/token）

两阶段：
  1) 整篇字幕 → section（章节；只输出行号范围/标题/摘要）
  2) 每个 section → passage（300–500 字检索段；允许 1 行重叠，可轻微顺句/修标点）

用法：
    uv run python tools/kb_segment.py --dry-run
    uv run python tools/kb_segment.py --bvid BV1boxD64E1Y
    uv run python tools/kb_segment.py --limit 2
    uv run python tools/kb_segment.py --force --bvid BV...

切分模型默认走 OpenCode Go 的 deepseek-v4.1-flash；key 读 OPENCODE_GO_API_KEY
（环境变量或 ~/.hermes/.env / ~/.env）。向量化模型另行选择（例如 Qwen embedding）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

VERSION = 1
PROMPT_VERSION = "section-v1/passage-v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
DEFAULT_KEY_ENV = "OPENCODE_GO_API_KEY"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def relpath(p: Path | str) -> str:
    """尽量存相对仓库根目录的路径，便于 derived/ 随仓库分发。"""
    try:
        return str(Path(p).resolve().relative_to(Path.cwd().resolve()))
    except Exception:
        return str(p)


class Log:
    def __init__(self) -> None:
        self.path: Path | None = None
        self.fh = None

    def attach(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = path.open("a", encoding="utf-8")

    def __call__(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        if self.fh:
            self.fh.write(line + "\n")
            self.fh.flush()


log = Log()


def read_key(name: str) -> str:
    key = os.environ.get(name, "")
    if key:
        return key
    for p in (Path.home() / ".hermes/.env", Path.home() / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def call_llm(base_url: str, key: str, model: str, messages: list[dict],
             max_tokens: int, timeout: int = 900) -> tuple[str, dict]:
    import urllib.error
    import urllib.request

    body = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": UA,
            "Accept": "application/json",
            "x-opencode-session": str(uuid.uuid4()),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    ch = (d.get("choices") or [{}])[0]
    return ((ch.get("message") or {}).get("content") or "").strip(), (d.get("usage") or {})


def usage_add(total: dict, usage: dict) -> None:
    total["calls"] += 1
    total["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
    total["completion_tokens"] += int(usage.get("completion_tokens") or 0)
    total["total_tokens"] += int(usage.get("total_tokens") or 0)
    total["cost"] += float((usage.get("opencode") or {}).get("list_cost") or 0)


def new_usage() -> dict:
    return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "cost": 0.0}


def usage_merge(total: dict, part: dict) -> None:
    for k in ("calls", "prompt_tokens", "completion_tokens", "total_tokens"):
        total[k] += int(part.get(k) or 0)
    total["cost"] += float(part.get("cost") or 0)


def extract_json(text: str) -> dict:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        raise ValueError(f"模型没有返回 JSON：{s[:200]}")
    return json.loads(s[i:j + 1])


def normalize(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


def digits(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def mmss(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def load_video(vdir: Path) -> tuple[dict, list[dict], Path]:
    meta = json.loads((vdir / "metadata.json").read_text(encoding="utf-8"))
    cands = [p for p in vdir.glob("*.jsonl")
             if p.name != "shots.jsonl" and "engine-" not in p.name]
    if not cands:
        raise RuntimeError("目录里没有字幕 .jsonl")
    # 优先取与视频目录同名的 jsonl
    jl = next((p for p in cands if p.stem == vdir.name), None) or max(cands, key=lambda p: p.stat().st_size)
    rows = []
    for line in jl.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        if d.get("text") and d.get("start") is not None and d.get("end") is not None:
            rows.append({"start": float(d["start"]), "end": float(d["end"]), "text": str(d["text"])})
    rows.sort(key=lambda r: r["start"])
    if not rows:
        raise RuntimeError(f"字幕为空：{jl}")
    return meta, rows, jl


def prompt_lines(rows: list[dict], a: int, b: int) -> str:
    """1-based inclusive."""
    out = []
    for i in range(a - 1, b):
        r = rows[i]
        out.append(f"[{i + 1}] [{mmss(r['start'])}] {r['text']}")
    return "\n".join(out)


SYSTEM_SECTION = """你是中文旅游视频字幕编辑。任务：把带行号的整篇字幕切成“章节（section）”。

章节定义：
- 一个独立主题、地点或问题；
- 通常 1000–3000 个汉字、2–8 分钟；
- 一个章节内可以包含多个“检索段（passage）”；
- 同一景点/同一路线/同一价格主题不要拆；换景点、换城市、换问题、换玩法时才开新章节；
- 不要按固定字数切。

规则：
1. start_line/end_line 必须来自输入，1-based，start_line <= end_line；
2. sections 按时间顺序排列；
3. 相邻 section 允许重叠 1–2 行；
4. 除确实残缺的开头/结尾外，所有行都要被覆盖；
5. 不要输出正文，只输出标题、摘要、行号范围；
6. 不要为了凑字数把不同地点硬拼进一个 section。

只输出 JSON：
{"sections":[{"title":"...","summary":"...","start_line":12,"end_line":45}],"dropped_lines":[]}
"""

SYSTEM_PASSAGE = """你是中文旅游视频字幕编辑。下面是一个 section 内的字幕。
任务：把它切成 300–500 字的“检索段（passage）”。

规则：
- 同一子话题不要拆；一个 passage 只讲一个相对完整的点；
- 目标 300–500 字，允许相邻 passage 重叠 1 行；
- start_line/end_line 必须来自输入，1-based，且在 section 范围内；
- 对每个 passage 的 text：尽量保持原样，只允许
  1) 修正标点/断句；
  2) 去掉明显语气词、重复、口误；
  3) 修正明显的 ASR 同音错字；
  4) 轻微顺句。
- 禁止改写原意、压缩成摘要、增删地点/数字/价格/座位数/公里数/天数、改变否定词；
- 不要输出整段 section 原文，只输出 passage 级结果。

只输出 JSON：
{"passages":[{"start_line":12,"end_line":18,"text":"..."}]}
"""


def llm_sections(base_url: str, key: str, model: str, rows: list[dict]) -> tuple[list[dict], list[int], dict]:
    n = len(rows)
    text = prompt_lines(rows, 1, n)
    user = f"视频共有 {n} 行字幕。请按语义切成章节。\n\n{text}"
    last_err = None
    usage = new_usage()
    for attempt in range(2):
        try:
            raw, u = call_llm(base_url, key, model,
                              [{"role": "system", "content": SYSTEM_SECTION},
                               {"role": "user", "content": user}],
                              max_tokens=8000)
            usage_add(usage, u)
            data = extract_json(raw)
            secs = data.get("sections") or []
            if not isinstance(secs, list) or not secs:
                raise ValueError("sections 为空")
            clean = []
            for s in secs:
                a, b = int(s["start_line"]), int(s["end_line"])
                if not (1 <= a <= b <= n):
                    raise ValueError(f"section 行号越界：{a}-{b} / {n}")
                clean.append({"title": str(s.get("title") or "").strip(),
                              "summary": str(s.get("summary") or "").strip(),
                              "start_line": a, "end_line": b})
            clean.sort(key=lambda x: (x["start_line"], x["end_line"]))
            dropped = sorted({int(x) for x in (data.get("dropped_lines") or [])})
            # 只允许丢开头/结尾少量行；中段被标成 dropped 的，补成 section，别把正文丢掉
            edge = [x for x in dropped if x <= 3 or x > n - 3]
            if len(edge) > 6:
                edge = []
            mid = [i for i in dropped if i not in set(edge)]
            if mid:
                run_start = prev = mid[0]
                for i in mid[1:] + [None]:
                    if i is not None and i == prev + 1:
                        prev = i
                        continue
                    clean.append({"title": "补充", "summary": "（模型未归章的部分，按原文保留）",
                                  "start_line": run_start, "end_line": prev})
                    if i is not None:
                        run_start = prev = i
                clean.sort(key=lambda x: (x["start_line"], x["end_line"]))
                log(f"  dropped 中段 {len(mid)} 行 → 补成 section")
            dropped = edge
            _, missing = coverage([(s["start_line"], s["end_line"]) for s in clean], n)
            real_missing = [i for i in missing if i not in set(dropped)]
            if real_missing:
                # 模型常漏开头/结尾几行：把首/末 section 往外扩，别为一行整条失败。
                if all(i <= 3 for i in real_missing) and clean[0]["start_line"] > 1:
                    clean[0]["start_line"] = 1
                elif all(i > n - 3 for i in real_missing) and clean[-1]["end_line"] < n:
                    clean[-1]["end_line"] = n
                _, missing2 = coverage([(s["start_line"], s["end_line"]) for s in clean], n)
                real_missing2 = [i for i in missing2 if i not in set(dropped)]
                if real_missing2:
                    raise ValueError(f"section 未覆盖行：{real_missing2[:20]}（共 {len(real_missing2)}）")
            return clean, dropped, usage
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"  section 第 {attempt + 1} 次失败：{exc}")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"section 切分失败：{last_err}")


def llm_passages(base_url: str, key: str, model: str, rows: list[dict],
                 sec: dict, only_one: bool = False) -> tuple[list[dict], dict]:
    a, b = sec["start_line"], sec["end_line"]
    text = prompt_lines(rows, a, b)
    extra = ("\n本 section 不超过 600 字：请只输出一个 passage，覆盖整个 section，不要再拆。"
             if only_one else "")
    user = (f"章节：{sec.get('title') or ''}\n"
            f"章节摘要：{sec.get('summary') or ''}\n"
            f"行号范围：{a}-{b}{extra}\n\n{text}")
    last_err = None
    usage = new_usage()
    for attempt in range(2):
        try:
            raw, u = call_llm(base_url, key, model,
                              [{"role": "system", "content": SYSTEM_PASSAGE},
                               {"role": "user", "content": user}],
                              max_tokens=8000)
            usage_add(usage, u)
            data = extract_json(raw)
            ps = data.get("passages") or []
            if not isinstance(ps, list) or not ps:
                raise ValueError("passages 为空")
            out = []
            for p in ps:
                x, y = int(p["start_line"]), int(p["end_line"])
                if not (a <= x <= y <= b):
                    raise ValueError(f"passage 越界：{x}-{y} / section {a}-{b}")
                out.append({
                    "start_line": x, "end_line": y,
                    "text": str(p.get("text") or "").strip(),
                })
            out.sort(key=lambda z: (z["start_line"], z["end_line"]))
            if only_one and len(out) != 1:
                raise ValueError("要求单 passage，但模型拆成了多段")
            return out, usage
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"  passage 第 {attempt + 1} 次失败（{sec.get('title')}）：{exc}")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"passage 切分失败（{sec.get('title')}）：{last_err}")


def coverage(ranges: list[tuple[int, int]], n: int) -> tuple[set[int], list[int]]:
    seen: set[int] = set()
    for a, b in ranges:
        seen.update(range(a, b + 1))
    missing = [i for i in range(1, n + 1) if i not in seen]
    return seen, missing


def validate_sections(secs: list[dict], dropped: list[int], n: int,
                      max_overlap: int = 3) -> list[str]:
    warn: list[str] = []
    _, missing = coverage([(s["start_line"], s["end_line"]) for s in secs], n)
    real_missing = [i for i in missing if i not in set(dropped)]
    if real_missing:
        raise ValueError(f"section 未覆盖行：{real_missing[:20]}（共 {len(real_missing)}）")
    for x, y in zip(secs, secs[1:]):
        ov = x["end_line"] - y["start_line"] + 1
        if ov > max_overlap:
            raise ValueError(f"section 重叠过多：{x['title']} / {y['title']} = {ov} 行")
    return warn


def fill_edge_passages(ps: list[dict], sec: dict, rows: list[dict]) -> list[dict]:
    """模型经常漏掉 section 最后/最前 1 行；只补边缘，不补中间缺口。"""
    a, b = sec["start_line"], sec["end_line"]
    covered: set[int] = set()
    for p in ps:
        covered.update(range(p["start_line"], p["end_line"] + 1))
    missing = [i for i in range(a, b + 1) if i not in covered]
    if not missing:
        return ps
    groups: list[tuple[int, int]] = []
    start = prev = missing[0]
    for i in missing[1:]:
        if i == prev + 1:
            prev = i
            continue
        groups.append((start, prev))
        start = prev = i
    groups.append((start, prev))
    if ps and len(ps) == 1:
        # 单 passage：直接扩到整个 section，文本用原文，保证覆盖。
        p = ps[0]
        p["start_line"], p["end_line"] = a, b
        p["text"] = "".join(rows[i - 1]["text"] for i in range(a, b + 1))
        p["edge_fill"] = True
        return ps
    extra = []
    for x, y in groups:
        # 中间缺口也用原文补，宁可不顺句，不能丢内容。
        extra.append({
            "start_line": x, "end_line": y,
            "text": "".join(rows[i - 1]["text"] for i in range(x, y + 1)),
            "edge_fill": (x == a or y == b),
            "gap_fill": not (x == a or y == b),
        })
    ps = ps + extra
    ps.sort(key=lambda z: (z["start_line"], z["end_line"]))
    return ps


def make_passage(rows: list[dict], sec: dict, p: dict, bvid: str,
                 sid: str, pid: str, cfg) -> dict:
    a, b = p["start_line"], p["end_line"]
    raw = "".join(rows[i - 1]["text"] for i in range(a, b + 1))
    llm_text = (p.get("text") or raw).strip()
    nr, nc = normalize(raw), normalize(llm_text)
    ratio = SequenceMatcher(None, nr, nc).ratio() if nr else 0.0
    warns = []
    if p.get("edge_fill"):
        warns.append("edge-raw")
    if p.get("gap_fill"):
        warns.append("gap-raw")
    fallback = False
    if not nc:
        fallback = True
        warns.append("empty-clean-text")
    elif ratio < 0.85:
        fallback = True
        warns.append(f"text-similarity={ratio:.3f}")
    if digits(raw) != digits(llm_text):
        fallback = True
        warns.append(f"digits-diff raw={sorted(digits(raw))} clean={sorted(digits(llm_text))}")
    clean = raw if fallback else llm_text
    if fallback:
        warns.append("fallback-raw")
    chars = len(clean)
    if chars < cfg.passage_min:
        warns.append(f"short={chars}")
    if chars > cfg.passage_max:
        warns.append(f"long={chars}")
    start = rows[a - 1]["start"]
    end = rows[b - 1]["end"]
    return {
        "passage_id": pid,
        "section_id": sid,
        "bvid": bvid,
        "start_line": a,
        "end_line": b,
        "start": round(start, 2),
        "end": round(end, 2),
        "url": f"https://www.bilibili.com/video/{bvid}?t={int(start)}",
        # passage 不再单独生成 title/summary；用 section_title/section_summary 即可。
        "raw_text": raw,
        "clean_text": clean,
        "llm_text": llm_text if fallback else None,
        "chars": chars,
        "text_match": round(ratio, 3),
        "warnings": warns,
    }


def build_video(vdir: Path, out_root: Path, args, key: str) -> dict:
    meta, rows, jl = load_video(vdir)
    bvid = str(meta.get("bvid") or "")
    if not bvid:
        raise RuntimeError("metadata 缺 bvid")
    video_id = f"BILI:{bvid}"
    n = len(rows)
    log(f"  {bvid} {meta.get('title','')[:40]}：{n} 行 / {len(''.join(r['text'] for r in rows))} 字")
    secs, dropped, usage = llm_sections(args.base_url, key, args.model, rows)
    validate_sections(secs, dropped, n, args.max_section_overlap)
    if dropped:
        log(f"  丢弃开头/结尾残缺行：{sorted(dropped)}")

    sections = []
    flat = []
    for si, sec in enumerate(secs, 1):
        sid = f"s{si:03d}"
        raw_sec = "".join(rows[i - 1]["text"] for i in range(sec["start_line"], sec["end_line"] + 1))
        sec_len = len(raw_sec)
        warn = []
        if sec_len > args.section_max_chars:
            warn.append(f"section-long={sec_len}")
        if sec_len < 200:
            warn.append(f"section-short={sec_len}")
        log(f"    {sid} {sec['title'][:30]}  lines {sec['start_line']}-{sec['end_line']} / {sec_len} 字")
        ps, ps_usage = llm_passages(args.base_url, key, args.model, rows, sec,
                                    only_one=(sec_len <= args.single_passage_max))
        usage_merge(usage, ps_usage)
        ps = fill_edge_passages(ps, sec, rows)
        _, p_missing = coverage([(p["start_line"], p["end_line"]) for p in ps], sec["end_line"])
        p_missing = [i for i in p_missing if i >= sec["start_line"]]
        if p_missing:
            raise RuntimeError(f"passage 未覆盖 section 行：{p_missing[:20]}（共 {len(p_missing)}）")
        passages = []
        for pi, p in enumerate(ps, 1):
            pid = f"{sid}-p{pi:03d}"
            item = make_passage(rows, sec, p, bvid, sid, pid, args)
            passages.append(item)
            flat.append({
                **item,
                "video_id": video_id,
                "video_title": meta.get("title") or vdir.name,
                "uploader": meta.get("uploader") or "",
                "collection": meta.get("collection") or None,
                "section_title": sec.get("title") or "",
                "section_summary": sec.get("summary") or "",
            })
        a, b = sec["start_line"], sec["end_line"]
        sections.append({
            "section_id": sid,
            "title": sec.get("title") or "",
            "summary": sec.get("summary") or "",
            "start_line": a,
            "end_line": b,
            "start": round(rows[a - 1]["start"], 2),
            "end": round(rows[b - 1]["end"], 2),
            "chars": sec_len,
            "raw_text": raw_sec,
            "warnings": warn,
            "passages": passages,
        })

    rel = vdir.relative_to(args.root)
    out_dir = out_root / rel
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": VERSION,
        "video_id": video_id,
        "bvid": bvid,
        "title": meta.get("title") or vdir.name,
        "uploader": meta.get("uploader") or "",
        "collection": meta.get("collection") or None,
        "duration_s": meta.get("duration_s"),
        "source": {
            "subtitle_source": meta.get("subtitle_source"),
            "hardsub": (meta.get("hardsub") or {}).get("verdict"),
            "degraded": meta.get("degraded") or [],
            "jsonl": relpath(jl),
        },
        "model": args.model,
        "prompt_version": PROMPT_VERSION,
        "segmented_at": now(),
        "llm_usage": usage,
        "sections": sections,
        "stats": {
            "lines": n,
            "sections": len(sections),
            "passages": len(flat),
            "section_avg_chars": round(sum(s["chars"] for s in sections) / max(1, len(sections))),
            "passage_avg_chars": round(sum(p["chars"] for p in flat) / max(1, len(flat))),
        },
    }
    seg_path = out_dir / "segments.json"
    tmp = seg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(seg_path)
    with (out_dir / "passages.jsonl").open("w", encoding="utf-8") as f:
        for p in flat:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    return {
        "video_id": video_id,
        "bvid": bvid,
        "title": payload["title"],
        "uploader": payload["uploader"],
        "collection": payload["collection"],
        "duration_s": payload["duration_s"],
        "input": relpath(jl),
        "output": relpath(seg_path),
        "model": args.model,
        "section_count": len(sections),
        "passage_count": len(flat),
        "source_hash": "",
        "segmented_at": payload["segmented_at"],
        "llm_usage": usage,
        "status": "ok",
        "warnings": sorted({w for s in sections for w in s["warnings"]}
                            | {w for p in flat for w in p["warnings"]}),
    }


def source_hash(jl: Path, model: str, args) -> str:
    h = hashlib.sha256()
    h.update(jl.read_bytes())
    h.update(PROMPT_VERSION.encode())
    h.update(model.encode())
    h.update(f"{args.section_max_chars}|{args.max_section_overlap}|"
             f"{args.passage_min}|{args.passage_max}|{args.single_passage_max}".encode())
    return h.hexdigest()


def load_index(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": VERSION, "updated_at": now(), "root": "", "videos": {}}


def save_index(path: Path, idx: dict) -> None:
    idx["updated_at"] = now()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def find_videos(root: Path) -> list[Path]:
    return sorted(p.parent for p in root.rglob("metadata.json"))


def main() -> int:
    ap = argparse.ArgumentParser(description="字幕 → section/passage 知识库语料")
    ap.add_argument("--root", default="subtitles", help="字幕根目录")
    ap.add_argument("--out", default="derived/segments", help="输出根目录（从字幕派生的中间结果，不是最终 knowledge）")
    ap.add_argument("--log-dir", default="logs/segments", help="本阶段日志目录")
    ap.add_argument("--bvid", default=None, help="只处理一个 BV 号")
    ap.add_argument("--dir", default=None, help="只处理一个视频目录")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几条（0=全部）")
    ap.add_argument("--force", action="store_true", help="已切分也重做")
    ap.add_argument("--dry-run", action="store_true", help="只列出将处理什么")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    ap.add_argument("--section-max-chars", type=int, default=3000)
    ap.add_argument("--max-section-overlap", type=int, default=3)
    ap.add_argument("--passage-min", type=int, default=300)
    ap.add_argument("--passage-max", type=int, default=500)
    ap.add_argument("--single-passage-max", type=int, default=600,
                    help="section 不超过该字数时只生成一个 passage（避免被切得过碎）")
    ap.add_argument("--sleep", type=float, default=1.0, help="每条视频之间等待秒数（防风控）")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    args.root = root
    out_root = Path(args.out).resolve()
    log_dir = Path(args.log_dir).resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log.attach(log_dir / f"run-{stamp}.log")
    manifest = log_dir / "manifest.jsonl"
    log_dir.mkdir(parents=True, exist_ok=True)
    log(f"输出根目录：{out_root}")
    log(f"日志：{log.path}")
    if not root.is_dir():
        log(f"✗ 字幕根目录不存在：{root}")
        return 2
    key = read_key(args.key_env)
    if not key:
        log(f"✗ 没有 {args.key_env}；无法调用模型")
        return 2

    vdirs = find_videos(root)
    if args.dir:
        vdirs = [Path(args.dir).resolve()]
    if args.bvid:
        vdirs = [v for v in vdirs
                 if json.loads((v / "metadata.json").read_text(encoding="utf-8")).get("bvid") == args.bvid]
    if args.limit:
        vdirs = vdirs[:args.limit]
    if not vdirs:
        log("没有找到可处理的视频")
        return 2

    idx_path = out_root / "index.json"
    index = load_index(idx_path)
    index["root"] = relpath(root)
    index["model"] = args.model
    index.setdefault("videos", {})
    # 兼容旧索引：bvid → BILI:{bvid}
    for k, v in list(index["videos"].items()):
        if ":" not in k and isinstance(v, dict) and v.get("bvid"):
            index["videos"][f"BILI:{v['bvid']}"] = {**v, "video_id": f"BILI:{v['bvid']}"}
            del index["videos"][k]
    ok = skip = fail = 0
    for i, vdir in enumerate(vdirs, 1):
        try:
            meta = json.loads((vdir / "metadata.json").read_text(encoding="utf-8"))
            bvid = str(meta.get("bvid") or "")
            video_id = f"BILI:{bvid}"
            cands = [p for p in vdir.glob("*.jsonl")
                     if p.name != "shots.jsonl" and "engine-" not in p.name]
            if not cands:
                raise RuntimeError("没有字幕 .jsonl")
            jl = next((p for p in cands if p.stem == vdir.name), None) or max(cands, key=lambda p: p.stat().st_size)
            sh = source_hash(jl, args.model, args)
            rel = vdir.relative_to(root)
            out_dir = out_root / rel
            seg_path = out_dir / "segments.json"
            old = index["videos"].get(video_id) or {}
            if not args.force and seg_path.exists() and old.get("source_hash") == sh and old.get("status") == "ok":
                log(f"({i}/{len(vdirs)}) {bvid} 跳过（已切分）")
                skip += 1
                continue
            log(f"({i}/{len(vdirs)}) {bvid} {meta.get('title','')[:40]}")
            if args.dry_run:
                log(f"  → {rel}（将写入 {seg_path}）")
                continue
            rec = build_video(vdir, out_root, args, key)
            rec["source_hash"] = sh
            index["videos"][video_id] = rec
            save_index(idx_path, index)
            ok += 1
            u = rec.get("llm_usage") or {}
            log(f"  ✓ {rec['section_count']} sections / {rec['passage_count']} passages"
                f" / tokens {u.get('prompt_tokens', 0)}+{u.get('completion_tokens', 0)}"
                f" / ${u.get('cost', 0):.4f} → {seg_path}")
            with manifest.open("a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "at": now(), "video_id": video_id, "bvid": bvid,
                    "status": "ok", "sections": rec["section_count"],
                    "passages": rec["passage_count"], "llm_usage": u,
                    "path": rec["output"],
                }, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            fail += 1
            bvid = ""
            try:
                bvid = str(json.loads((vdir / "metadata.json").read_text(encoding="utf-8")).get("bvid") or "")
            except Exception:
                pass
            log(f"  ✗ {type(exc).__name__}: {exc}")
            if bvid:
                index["videos"][f"BILI:{bvid}"] = {
                    "video_id": f"BILI:{bvid}",
                    "bvid": bvid,
                    "title": vdir.name,
                    "input": relpath(vdir),
                    "output": relpath(out_root / vdir.relative_to(root) / "segments.json"),
                    "model": args.model,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "segmented_at": now(),
                }
                save_index(idx_path, index)
        if not args.dry_run and i < len(vdirs):
            time.sleep(max(0.0, args.sleep))
    if not args.dry_run:
        save_index(idx_path, index)
    log(f"完成：成功 {ok} / 跳过 {skip} / 失败 {fail}；索引 {idx_path}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
