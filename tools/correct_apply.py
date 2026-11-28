#!/usr/bin/env python3
"""correct_apply.py — 把 llm_pass 的纠错（过硬校验的那些）真正落到字幕上。

分工：
- `llm_pass.py` 只**提议**（llm_corrections.json，每条带 valid/reject_reason）
- 本脚本只**应用** valid=True 且级别达标的条目，改写 `<标题>.srt` / `<标题>.jsonl`
- 原始版本先备份到 `_audit/subtitle.raw.srt|jsonl`（可回溯/回滚）

用法：
    python3 tools/correct_apply.py --dir <视频目录> [--check-only] [--min-level M]

输出：metadata.json 里写 `correction = {applied, rejected, review, levels, ops_file}`，
并在 `_audit/corrections.applied.jsonl` 留下逐条记录。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

DEEP_LINK = "https://www.bilibili.com/video/{bvid}?t={t}"
LEVELS = {"H": 2, "M": 1, "L": 0}


def srt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def load_srt_rows(path: Path) -> list[dict]:
    """读回 srt（时间 + 文本），保持与写出一致的结构。"""
    rows, blocks = [], [b for b in path.read_text(encoding="utf-8", errors="replace")
                        .replace("\r\n", "\n").split("\n\n") if "-->" in b]
    for b in blocks:
        ls = b.strip().splitlines()
        try:
            a, e = [x.strip() for x in ls[1].split("-->")[:2]]
        except Exception:
            continue

        def sec(t: str) -> float:
            t = t.replace(".", ",")
            hh, mm, rest = t.split(":")
            ss, ms = rest.split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000

        text = " ".join(ls[2:]).strip()
        if text:
            rows.append({"start": round(sec(a), 2), "end": round(sec(e), 2), "text": text})
    return rows



SOFT_TAIL = "，、；：,;"   # 只去“被切开处”的软标点；。？！ 是真句末，保留


def strip_trailing_period(rows: list[dict]) -> int:
    """去掉段末软标点（，、；：）。

    标点现在整篇一次打（见 asr_funasr.redistribute_punc / tools/repunct.py），
    段末的「。？！」就是真的句子结束，不能再无脑剥。
    """
    n = 0
    for r in rows:
        t = r["text"].rstrip()
        if len(t) > 1 and t[-1] in SOFT_TAIL:
            r["text"] = t[:-1].rstrip()
            n += 1
    return n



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


def resync_shots(vdir: Path, rows: list[dict]) -> int:
    """用**校正后**的字幕刷新 snap/shots.jsonl（sub_cur/sub_before/sub_after）并重写 shots.md。

    原因：llm_pass 是同一次请求里既纠错又挑截图的，所以截图记录里的上下文引用的是**纠错前**的字幕；
    字幕落盘后又不同步，索引里就一直是错字（地名错得最明显）。
    """
    import json as _json
    jp = vdir / "snap" / "shots.jsonl"
    if not jp.exists() or not rows:
        return 0
    starts = [r["start"] for r in rows]

    def nearest(t0: float) -> int:
        import bisect
        i = bisect.bisect_right(starts, t0) - 1
        return max(0, min(i, len(rows) - 1))

    recs, changed = [], 0
    for line in jp.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = _json.loads(line)
        i = nearest(float(rec.get("t") or 0))
        new = {"sub_cur": rows[i]["text"],
               "sub_before": rows[i - 1]["text"] if i > 0 else "",
               "sub_after": rows[i + 1]["text"] if i + 1 < len(rows) else ""}
        if any(rec.get(k) != v for k, v in new.items()):
            changed += 1
        rec.update(new)
        recs.append(rec)
    with jp.open("w", encoding="utf-8") as f:
        for r in recs:
            f.write(_json.dumps(r, ensure_ascii=False) + "\n")

    # 重写人读索引（snap/shots.md，兼容旧位置的 shots.md）
    try:
        import shots_vision as SV
        SV.write_md(vdir, recs)
    except Exception:
        for md in (vdir / "snap" / "shots.md", vdir / "shots.md"):
            if not md.exists() and md.name == "shots.md" and md.parent == vdir:
                continue
            if md.name == "shots.md" and md.parent == vdir and not (vdir / "snap" / "shots.md").exists():
                continue
            lines = ["# 截图索引", "",
                     "| # | 时间 | 来源 | 类型 | 字数 | 版面分 | 上下文（校正后字幕） | 文件 |",
                     "|---|---|---|---|---|---|---|---|"]
            for k, r in enumerate(sorted(recs, key=lambda x: x.get("t", 0)), 1):
                mm, ss = divmod(int(r.get("t") or 0), 60)
                src = "cue" if str(r.get("kind", "")).startswith("cue") else "ocr"
                link = f"[{mm:02d}:{ss:02d}]({r['url']})" if r.get("url") else f"{mm:02d}:{ss:02d}"
                ctx = (r.get("sub_cur") or "").replace("|", "／")[:40]
                lines.append(f"| {k} | {link} | {src} | {r.get('kind','')} | {r.get('chars',0)} | "
                             f"{r.get('layout',0):.2f} | {ctx} | {r.get('file','')} |")
            md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--ops", default=None, help="默认 <视频>/_audit/llm/llm_corrections.json")
    ap.add_argument("--min-level", default="M", choices=["H", "M", "L"])
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--resync-only", action="store_true",
                    help="不动字幕内容，只用现有字幕刷新 snap/shots.jsonl 与 shots.md 的上下文")
    ap.add_argument("--keep-trailing-period", action="store_true",
                    help="保留段末句号（默认剥掉：分段是我们切的，段末句号多是 ct-punc 补的假句号）")
    ap.add_argument("--no-sweep", action="store_true",
                    help="不做一致性清扫（默认：一条纠正过了，全篇同错写一起改）")
    ap.add_argument("--no-resync-shots", action="store_true",
                    help="不改 snap/shots.jsonl 的上下文（默认会用校正后字幕刷新）")
    a = ap.parse_args()

    vdir = Path(a.dir)
    ops_p = Path(a.ops) if a.ops else vdir / "_audit" / "llm" / "llm_corrections.json"
    ops_missing = not ops_p.exists()
    if ops_missing:
        # 没有纠错提议也要能干活：只做“剥段末句号 + 重同步截图索引”（无 ai-en 的视频走这条）
        print(f"[correct] 没有纠错文件（{ops_p.name}）：只做段末句号整理与索引重同步")
    srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
    if not srt:
        print(f"找不到字幕：{vdir}")
        return 2
    meta_p = vdir / "metadata.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    bvid = meta.get("bvid") or ""

    rows = load_srt_rows(srt)
    ops = [] if ops_missing else (json.loads(ops_p.read_text(encoding="utf-8")).get("ops") or [])
    good = [o for o in ops if o.get("valid") and LEVELS.get(o.get("level", "L"), 0) >= LEVELS[a.min_level]]

    applied, skipped = [], []
    for o in good:
        old, new = (o.get("old") or "").strip(), (o.get("new") or "").strip()
        if o.get("op") == "replace-row":   # 整行替换（烧录字幕对齐产出的条目）
            ln = int(o.get("line") or 0)
            if not (1 <= ln <= len(rows)):
                skipped.append({**o, "skip": "行号越界"})
                continue
            rows[ln - 1]["text"] = new
            applied.append({**o, "applied_at": ln, "occurrences": 1})
            continue
        ln = int(o.get("line") or 0)
        if not (1 <= ln <= len(rows)):
            ln = 0
        # 优先用模型给的行号；对不上就全表找第一处（行号经常因为重叠块而漂）
        if ln and old in rows[ln - 1]["text"]:
            idx = ln - 1
        else:
            idx = next((i for i, r in enumerate(rows) if old in r["text"]), -1)
            if idx < 0:
                skipped.append({**o, "skip": "整份字幕里没有 old"})
                continue
        # 同一行里可能有多处（静海…静海），全换掉
        n_hit = rows[idx]["text"].count(old)
        rows[idx]["text"] = rows[idx]["text"].replace(old, new)
        applied.append({**o, "applied_at": idx + 1, "occurrences": n_hit})

    print(f"[correct] 候选 {len(ops)} 条，达标（valid 且 ≥{a.min_level}）{len(good)} 条，"
          f"可应用 {len(applied)} 条，跳过 {len(skipped)} 条")
    for o in applied:
        print(f"  ✓ {o['old']} → {o['new']}  ({o.get('level')}, 行 {o['line']}, {o.get('evidence','')})")
    for o in skipped:
        print(f"  · 跳过 {o.get('old')} → {o.get('new')}：{o['skip']}")

    if a.resync_only:
        n = 0 if a.no_resync_shots else resync_shots(vdir, rows)
        print(f"[correct] resync-only：截图索引上下文已刷新 {n} 条")
        return 0
    # 一致性清扫：一旦某条 old→new 过了硬校验，全篇剩下的 old 也应改（模型常只标出其中几处）
    swept = 0
    if not a.no_sweep:
        for o in applied:
            o_old, o_new = (o.get("old") or ""), (o.get("new") or "")
            if len(o_old) < 2 or o_old == o_new:
                continue
            n_hit = sum(r["text"].count(o_old) for r in rows)
            if not n_hit:
                continue
            for r in rows:
                if o_old in r["text"]:
                    r["text"] = r["text"].replace(o_old, o_new)
            swept += n_hit
            o["swept_extra"] = n_hit
        if swept:
            print(f"[correct] 一致性清扫：另有 {swept} 处同错写一并改掉")

    issues_p = vdir / "_audit" / "llm" / "llm_issues.json"
    flagged: set[int] = set()
    if issues_p.exists():
        try:
            flagged = {int(x.get("line") or 0) for x in json.loads(issues_p.read_text(encoding="utf-8"))
                       if x.get("type") == "漏字多字"}
        except Exception:
            flagged = set()
    # 重复吐字常跨相邻段（模型只标中其中一行），所以把命中行的前后各一行也纳入
    flagged = set(flagged) | {x + d for x in flagged for d in (-1, 1)}
    n_dedup, dedup_log = dedup_flagged(rows, flagged)
    if flagged and not dedup_log:
        print(f"[correct] 模型标了 {len(flagged)} 行「漏字多字」，但没有相邻重复字可合并")
    if dedup_log:
        with (vdir / "_audit" / "dedup.jsonl").open("w", encoding="utf-8") as f:
            for x in dedup_log:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        print(f"[correct] 合并重复吐字 {n_dedup} 处（明细 _audit/dedup.jsonl）")
    n_latin, latin_log, latin_keep = clean_latin_runs(rows)
    if latin_keep:
        with (vdir / "_audit" / "latin_keep.jsonl").open("w", encoding="utf-8") as f:
            for x in latin_keep:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        print(f"[correct] 保留真实英文 {len(latin_keep)} 处（明细 _audit/latin_keep.jsonl，可人工复核）")
    if latin_log:
        (vdir / "_audit").mkdir(parents=True, exist_ok=True)
        with (vdir / "_audit" / "latin_clean.jsonl").open("w", encoding="utf-8") as f:
            for x in latin_log:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        print(f"[correct] 清理成串英文 {n_latin} 处（明细 _audit/latin_clean.jsonl）")
    n_period = 0 if a.keep_trailing_period else strip_trailing_period(rows)
    if a.check_only:
        print(f"[correct] check-only：可应用 {len(applied)} 条，段末句号可剥 {n_period} 处（未改文件）")
        return 0
    if not applied and not n_period and a.no_resync_shots:
        print("（无可应用项，也未要求剥句号/重同步，未改文件）")
        return 0

    adir = vdir / "_audit"
    adir.mkdir(parents=True, exist_ok=True)
    raw_srt = adir / "subtitle.raw.srt"
    raw_jsonl = adir / "subtitle.raw.jsonl"
    if not raw_srt.exists():
        shutil.copy2(srt, raw_srt)
        jls = [p for p in vdir.glob("*.jsonl") if "ai-en" not in p.name]
        if jls:
            shutil.copy2(jls[0], raw_jsonl)

    title = srt.stem
    with srt.open("w", encoding="utf-8") as f:
        for i, r in enumerate(rows, 1):
            f.write(f"{i}\n{srt_ts(r['start'])} --> {srt_ts(r['end'])}\n{r['text']}\n\n")
    jp = vdir / f"{title}.jsonl"
    with jp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({**r, "t": int(r["start"]),
                                "url": DEEP_LINK.format(bvid=bvid, t=int(r["start"])) if bvid else ""},
                               ensure_ascii=False) + "\n")
    with (adir / "corrections.applied.jsonl").open("w", encoding="utf-8") as f:
        for o in applied:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")

    synced = 0 if a.no_resync_shots else resync_shots(vdir, rows)
    meta["correction"] = {"applied": len(applied), "skipped": len(skipped),
                          "trailing_period_stripped": n_period, "shots_resynced": synced,
                          "latin_cleaned": n_latin, "swept_extra": swept, "deduped": n_dedup,
                          "ops_total": len(ops), "min_level": a.min_level,
                          "ops_file": (str(ops_p.relative_to(vdir)) if ops_p.is_relative_to(vdir) else str(ops_p))
                    if not ops_missing else None,
                          "raw_backup": "subtitle.raw.srt"}
    meta["files"] = sorted(p.relative_to(vdir).as_posix() for p in vdir.rglob("*") if p.is_file())
    meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[correct] 已改写 {srt.name} + {jp.name}；去段末软标点 {n_period} 处；"
          f"截图索引重同步 {synced} 条；原始版本备份在 _audit/subtitle.raw.*")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
