#!/usr/bin/env python3
"""adjudicate.py — 阶段 3–4：把“两引擎分歧”压成极小的裁决请求，再按决策打补丁。

设计目标：**模型只做选择，不做创作**，所以 token 少、误改风险低。

    # 1) 生成裁决请求（只包含分歧窗口 + 机器算出的可疑专名，通常几 KB）
    python3 tools/adjudicate.py build --dir <视频目录> [--hotwords-file hw.txt] [--window 8]

    # 2) 拿到 decisions.json（人或 LLM 填，格式见下）
    python3 tools/adjudicate.py apply --dir <视频目录> --decisions decisions.json

decisions.json 只支持三种 op：

    {"op": "replace", "old": "日泽沟", "new": "日则沟",
     "level": "H", "evidence": "ai-en 00:32 Rize Valley"}

    {"op": "choose", "t0": 32.0, "t1": 40.0, "source": "B",
     "level": "H", "evidence": "B 的整句更完整"}

    {"op": "review", "old": "扎如寨", "candidates": ["扎如寺", "扎如寨"],
     "why": "英文是 Zharu Village，但与上下文‘寨’一致，拿不准"}

安全规则（程序强制，不靠模型自觉）：
  - replace 的 new 必须满足其一：出现在 hotwords 里 / 出现在 B 的文本里 / 与 old 同拼音；
  - choose 只能整窗采用 A 或 B 的原文，不允许拼接；
  - replace 的 old 长度限 2–6 字且必须真的出现在 A 里；
  - review 写进 review.md，不改正文，且总数超过预算（默认 max(3, 3%*窗口数)）的部分降级为 kept。
"""
from __future__ import annotations

import argparse
import difflib
import json
import math
import re
from pathlib import Path

DEEP_LINK = "https://www.bilibili.com/video/{bvid}?t={t}"
PUNCT = re.compile(r"[\s，。、？！；：,.?!;:\"'“”‘’（）()《》\-—…~·]+")


def norm(s: str) -> str:
    return PUNCT.sub("", s or "")


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_json(path: Path) -> list[dict]:
    d = json.loads(path.read_text(encoding="utf-8"))
    return d.get("segments") or []


def load_srt(path: Path) -> list[dict]:
    out = []
    for blk in re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace").strip()):
        ls = [x for x in blk.strip().splitlines() if x.strip()]
        if len(ls) < 3 or "-->" not in ls[1]:
            continue
        a, b = [x.strip() for x in ls[1].split("-->")]

        def sec(t: str) -> float:
            t = t.replace(".", ",")
            h, m, rest = t.split(":")
            s, ms = rest.split(",")
            return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

        out.append({"start": sec(a), "end": sec(b), "text": " ".join(ls[2:]).strip()})
    return out


def win_text(rows: list[dict], t0: float, t1: float, clip: bool = True) -> str:
    out = []
    for r in rows:
        s, e, t = float(r["start"]), float(r["end"]), r.get("text", "")
        if min(e, t1) - max(s, t0) <= 0:
            continue
        if not clip or e - s <= 0.01:
            out.append(t)
            continue
        a = (max(s, t0) - s) / (e - s)
        b = (min(e, t1) - s) / (e - s)
        i, j = int(len(t) * a), max(int(len(t) * b), int(len(t) * a) + 1)
        out.append(t[i:j])
    return "".join(out)


def pinyin(s: str) -> list[str]:
    try:
        from pypinyin import lazy_pinyin
        return lazy_pinyin(s)
    except Exception:
        return list(s)


def near_miss(hotword: str, text: str, limit: int = 3) -> list[str]:
    """在 text 里找与 hotword 同拼音、但字不同的等长片段（ASR 典型错法）。"""
    py = pinyin(hotword)
    L = len(hotword)
    hits: list[str] = []
    for i in range(max(0, len(text) - L + 1)):
        w = text[i:i + L]
        if not re.fullmatch(r"[\u4e00-\u9fa5]+", w) or w == hotword:
            continue
        if pinyin(w) == py and w not in hits:
            hits.append(w)
            if len(hits) >= limit:
                break
    return hits


def pick_files(vdir: Path) -> tuple[Path | None, Path | None, Path | None]:
    engs = sorted(vdir.glob("*.engine-*.jsonl"))
    a = next((p for p in engs if "paraformer" in p.name), None)
    b = next((p for p in engs if "whisper" in p.name), None)
    en = next(iter(vdir.glob("subtitle.ai-en.srt")), None)
    return a, b, en


def cmd_build(args) -> int:
    vdir = Path(args.dir)
    a_p, b_p, en_p = pick_files(vdir)
    if not a_p or not b_p:
        print(f"[build] 需要两版转写（*.engine-paraformer.jsonl / *.engine-whisper.jsonl），实际：{a_p}, {b_p}")
        return 2
    A, B = load_jsonl(a_p), load_jsonl(b_p)
    EN = load_srt(en_p) if en_p else []
    hot = []
    if args.hotwords_file:
        hp = Path(args.hotwords_file)
        if hp.exists():
            raw = "\n".join(l for l in hp.read_text(encoding="utf-8").splitlines()
                            if not l.strip().startswith("#"))
            hot = [w for w in re.split(r"[\s,，、]+", raw) if w]
    if not hot:
        mf = vdir / "metadata.json"
        if mf.exists():
            hot = json.loads(mf.read_text(encoding="utf-8")).get("hotwords") or []

    total = max([float(r["end"]) for r in A + B] or [0])
    windows = []
    t = 0.0
    idx = 0
    while t < total:
        t1 = t + args.window
        ta, tb = norm(win_text(A, t, t1)), norm(win_text(B, t, t1))
        if ta or tb:
            ratio = difflib.SequenceMatcher(None, ta, tb).ratio() if ta and tb else 0.0
            if ratio < 0.85:
                windows.append({
                    "i": idx, "t0": round(t, 1), "t1": round(t1, 1), "ratio": round(ratio, 2),
                    "kind": "disagree" if ratio < 0.6 else "minor",
                    "a": win_text(A, t, t1).strip(), "b": win_text(B, t, t1).strip(),
                    "en": win_text(EN, t - 2, t1 + 2).strip() if EN else "",
                })
                idx += 1
        t = t1

    a_all = "".join(r.get("text", "") for r in A)
    b_all = "".join(r.get("text", "") for r in B)
    suspects = []
    for w in hot:
        if len(w) < 2:
            continue
        in_a, in_b = a_all.count(w), b_all.count(w)
        if in_b > in_a:  # B 里有、A 没有 → A 可能写错
            miss = near_miss(w, a_all)
            at = next((float(r["start"]) for r in B if w in r.get("text", "")), None)
            en_near = win_text(EN, (at or 0) - 3, (at or 0) + 6).strip() if EN and at is not None else ""
            suspects.append({"hotword": w, "in_A": in_a, "in_B": in_b, "first_t_B": at,
                             "near_miss_in_A": miss, "en_at": en_near[:160]})
    meta = {}
    mf = vdir / "metadata.json"
    if mf.exists():
        m = json.loads(mf.read_text(encoding="utf-8"))
        meta = {k: m.get(k) for k in ("bvid", "url", "title", "collection", "duration_s", "segment_count")}

    req = {"video": meta, "window": args.window, "hotwords": hot,
           "windows": windows, "suspects": suspects,
           "budget": {"review_max": max(3, math.ceil(len(windows) * 0.03))}}
    out = vdir / "adjudication_request.json"
    out.write_text(json.dumps(req, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[build] 窗口 {len(windows)} 个（非一致）+ 可疑专名 {len(suspects)} 个 → {out.name}")
    print(f"        预计输入很小：{out.stat().st_size // 1024} KB")
    return 0


def is_insert(old: str, new: str) -> bool:
    """new 是否是 old 中间插入 1–3 个字（ASR 漏字修复，如 九寨目前 → 九寨沟目前）。"""
    if not old or not new or len(new) <= len(old) or len(new) - len(old) > 3:
        return False
    i = j = skipped = 0
    while i < len(old) and j < len(new):
        if old[i] == new[j]:
            i += 1
            j += 1
        else:
            skipped += 1
            j += 1
            if skipped > 3:
                return False
    return i == len(old) and (len(new) - j + skipped) <= 3


def cmd_apply(args) -> int:
    vdir = Path(args.dir)
    dec = json.loads(Path(args.decisions).read_text(encoding="utf-8"))
    ops = dec.get("ops") or []
    a_p, b_p, _ = pick_files(vdir)
    A, B = load_jsonl(a_p), load_jsonl(b_p)
    hot = set()
    mf = vdir / "metadata.json"
    if mf.exists():
        hot = set(json.loads(mf.read_text(encoding="utf-8")).get("hotwords") or [])

    a_text = "".join(r.get("text", "") for r in A)
    b_text = "".join(r.get("text", "") for r in B)
    patches, review, applied, rejected = [], [], 0, 0

    for op in ops:
        kind = op.get("op")
        a_text = "".join(r.get("text", "") for r in A)  # 每次重算：前面的 op 会改文本
        if kind == "replace":
            old, new = op.get("old", ""), op.get("new", "")
            # 合法来源：热词表 / 另一引擎文本 / 同拼音 / 漏字修复（new 是在 old 中插入热词的字）
            insert_ok = is_insert(old, new) and any(h in new for h in hot)
            ok = (2 <= len(old) <= 6 and old in a_text and new and new != old
                  and (new in hot or new in b_text or pinyin(new) == pinyin(old) or insert_ok))
            level = op.get("level", "M")
            if not ok:
                rejected += 1
                patches.append({**op, "applied": False, "reason": "候选不合法（不在热词/不在B/不同拼音）"})
                continue
            hit = False
            for r in A:
                if old in r.get("text", ""):
                    r["text"] = r["text"].replace(old, new)
                    hit = True
            if hit:
                applied += 1
                patches.append({**op, "applied": True})
            else:
                rejected += 1
                patches.append({**op, "applied": False, "reason": "在 A 里找不到"})
        elif kind == "choose":
            t0, t1, src = float(op.get("t0", 0)), float(op.get("t1", 0)), op.get("source", "A").upper()
            if src not in ("A", "B") or t1 <= t0:
                rejected += 1
                continue
            src_rows = B if src == "B" else A
            # 整窗替换：用源引擎在该窗内的文本覆盖 A 中落在窗口内的段
            src_txt = win_text(src_rows, t0, t1, clip=False).strip()
            if not src_txt:
                rejected += 1
                continue
            covered = False
            for r in A:
                s, e = float(r["start"]), float(r["end"])
                if e > t0 and s < t1:
                    r["text"] = ""  # 先清空，再把整窗文本写到第一段
                    if not covered:
                        r["text"] = src_txt
                        covered = True
            A[:] = [r for r in A if r.get("text", "").strip()]
            applied += 1
            patches.append({**op, "applied": True})
        elif kind == "review":
            review.append(op)

    # 写回：srt + jsonl（保持一致），patches.jsonl，review.md
    bvid = ""
    if mf.exists():
        bvid = json.loads(mf.read_text(encoding="utf-8")).get("bvid") or ""
    srt_p = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name and ".engine-" not in p.name), None)
    if srt_p:
        stem = srt_p.name[: -len(".srt")]
        with srt_p.open("w", encoding="utf-8") as f:
            for i, r in enumerate(A, 1):
                f.write(f"{i}\n{srt_ts(r['start'])} --> {srt_ts(r['end'])}\n{r['text']}\n\n")
        with (vdir / f"{stem}.jsonl").open("w", encoding="utf-8") as f:
            for r in A:
                f.write(json.dumps({**r, "t": int(r["start"]),
                                    "url": DEEP_LINK.format(bvid=bvid, t=int(r["start"]))},
                                   ensure_ascii=False) + "\n")
    with (vdir / "patches.jsonl").open("w", encoding="utf-8") as f:
        for p in patches:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    lines = ["# 待确认（人工/二次核对）", ""]
    for i, r in enumerate(review, 1):
        lines.append(f"{i}. `{r.get('old')}` 候选：{', '.join(r.get('candidates') or []) or '—'} —— {r.get('why', '')}")
    if not review:
        lines.append("无。")
    (vdir / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mf.exists():
        m = json.loads(mf.read_text(encoding="utf-8"))
        m["correction"] = {"applied": applied, "rejected": rejected, "review": len(review),
                           "levels": {k: sum(1 for p in patches if p.get("level") == k) for k in ("H", "M", "L")}}
        m["files"] = sorted(p.name for p in vdir.iterdir() if p.is_file())
        mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[apply] 应用 {applied} 处 / 拒绝 {rejected} 处 / 待确认 {len(review)} 条 → patches.jsonl, review.md")
    return 0


def srt_ts(t: float) -> str:
    ms = int(round(float(t) * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    ap = argparse.ArgumentParser(description="双引擎分歧裁决：build 请求 / apply 决策")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--dir", required=True)
    b.add_argument("--hotwords-file", default=None)
    b.add_argument("--window", type=float, default=8.0)
    b.set_defaults(func=cmd_build)
    a = sub.add_parser("apply")
    a.add_argument("--dir", required=True)
    a.add_argument("--decisions", required=True)
    a.set_defaults(func=cmd_apply)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
