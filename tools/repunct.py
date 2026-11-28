#!/usr/bin/env python3
"""repunct.py — 给已有字幕**重新打标点**（整篇一次），修「每段末尾都被补句号」。

为什么要它：早期 `asr_funasr.py --punc` 是**逐段**打标点，于是每个分段末尾都被补「。」，
而分段是按静音间隙切的、不是句子边界 → “一句话没说完也加句号”。
本脚本把现有字幕的标点全去掉、拼成整篇、用 ct-punc 整篇打一次，再按各段字数切回去：
只有真的句子结束处才有「。？！」。

必须用 funasr 的解释器跑（ct-punc 在那里）：
    /home/eric/.venvs/asr-test/bin/python tools/repunct.py --dir <视频目录或合集目录> [--threads 8]

只改文本标点，不动时间码；改完刷新 `.srt` / `.jsonl` 并重同步 `snap/shots.jsonl`、`snap/shots.md`。
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
from pathlib import Path

SOFT_TAIL = "，、；：,;"
HARD_TAIL = "。？！?!"


def srt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def load_rows(path: Path) -> list[dict]:
    rows = []
    for blk in re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip()):
        ls = blk.strip().splitlines()
        if len(ls) < 3 or "-->" not in ls[1]:
            continue

        def sec(t: str) -> float:
            t = t.replace(".", ",")
            hh, mm, rest = t.split(":")
            ss, ms = rest.split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000

        a, b = [x.strip() for x in ls[1].split("-->")[:2]]
        txt = " ".join(ls[2:]).strip()
        if txt:
            rows.append({"start": round(sec(a), 2), "end": round(sec(b), 2), "text": txt})
    return rows


PUNCT = set("，。、；：？！…—·“”‘’（）《》〈〉【】,.!?;:\"'`~()[]{}")


def bare(t: str) -> str:
    """去掉标点，**保留**其它所有字符（% - / 数字 字母 都要留着）。

    旧实现用"非单词字符即标点"的写法，会把 % 和 - 当标点吃掉，
    于是「80%」变成「80」、「3-4次」变成「34次」——静默丢字符。
    """
    return "".join(c for c in t if c not in PUNCT)


def _punct_events(model_out: str) -> list[tuple[int, str]]:
    """把模型输出拆成 [(插在第几个非标点字符之后, 标点串)]。"""
    ev: list[tuple[int, str]] = []
    n = 0
    for ch in model_out:
        if ch in PUNCT:
            if ev and ev[-1][0] == n:
                ev[-1] = (n, ev[-1][1] + ch)
            else:
                ev.append((n, ch))
        else:
            n += 1
    return ev


def reinsert(base: str, model_out: str) -> str:
    """以 base 的字符为准，只从模型输出里取标点位置。

    锚定用 SequenceMatcher：模型可能漏/多字，只在 equal 段里接受标点，
    所以**永远不会因为模型输出丢字**（旧实现直接按模型输出重排，丢过 1–3 个字）。
    """
    mo = bare(model_out)
    ev = _punct_events(model_out)
    pos: dict[int, str] = {}
    for n, pk in ev:
        pos[n] = pos.get(n, "") + pk
    if mo == base:
        out = []
        for i, ch in enumerate(base):
            out.append(ch)
            if i + 1 in pos:
                out.append(pos[i + 1])
        return "".join(out)
    # 模型输出和原文不完全一致 → 只在完全相同的段里搬标点
    import difflib
    sm = difflib.SequenceMatcher(None, base, mo, autojunk=False)
    keep: dict[int, str] = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        for k in range(j2 - j1):
            m = j1 + k + 1
            if m in pos:
                keep[i1 + k + 1] = pos[m]
    out = []
    for i, ch in enumerate(base):
        out.append(ch)
        if i + 1 in keep:
            out.append(keep[i + 1])
    return "".join(out)


def redistribute(punct_text: str, texts: list[str]) -> list[str]:
    lens = [len(bare(t)) for t in texts]
    bounds, acc = [], 0
    for L in lens:
        acc += L
        bounds.append(acc)
    bufs: list[list[str]] = [[] for _ in texts]
    idx = cnt = 0
    for ch in punct_text:
        if ch not in PUNCT:
            cnt += 1
            while idx < len(bounds) - 1 and cnt > bounds[idx]:
                idx += 1
        bufs[idx].append(ch)
    return ["".join(b).strip() for b in bufs]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="视频目录，或包含多个视频的合集目录")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    root = Path(a.dir)
    vdirs = [root] if (root / "metadata.json").exists() else sorted(p.parent for p in root.rglob("metadata.json"))
    try:
        from funasr import AutoModel
    except Exception as exc:
        print(f"✗ 需要 funasr 解释器：{exc}", file=sys.stderr)
        return 2
    # 直接用本地快照目录：传别名 "ct-punc" 时 modelscope 仍会联网解析别名，
    # 网络差/VPN 切换时会卡十几分钟（实测一次 13 分钟没动静）。
    snap = os.environ.get("PUNC_MODEL_DIR", "")
    if not snap:
        cand = Path.home() / (".cache/modelscope/models/"
                              "iic--punc_ct-transformer_cn-en-common-vocab471067-large/snapshots/master")
        if cand.is_dir():
            snap = str(cand)
    print(f"  标点模型：{snap or 'ct-punc(联网解析)'}", flush=True)
    pm = AutoModel(model=(snap or "ct-punc"), disable_update=True, device="cpu", ncpu=a.threads)

    for vdir in vdirs:
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        if not srt:
            continue
        rows = load_rows(srt)
        if not rows:
            continue
        texts = [r["text"] for r in rows]
        full = "".join(bare(t) for t in texts)
        out = pm.generate(input=[full])
        punct = (out[0].get("text") if out else "") or ""
        if not punct:
            print(f"  ✗ {vdir.name[:30]}：模型没输出，跳过")
            continue
        if bare(punct) != full:
            print(f"  ! {vdir.name[:30]}：模型输出与原文有出入，只在相同段搬标点（不丢字）")
        new_texts = redistribute(reinsert(full, punct), texts)
        # 段末的软标点（，、；：）是“被切开处”，去掉；。？！
        new_texts = [(t[:-1].rstrip() if len(t) > 1 and t[-1] in SOFT_TAIL else t) for t in new_texts]
        ends = {}
        for t in new_texts:
            k = t[-1:] if t[-1:] in HARD_TAIL + SOFT_TAIL else "(无)"
            ends[k] = ends.get(k, 0) + 1
        print(f"  {vdir.name[:34]:36s} 段 {len(rows):3d} → 段末 {ends}")
        ad = vdir / "_audit"
        ad.mkdir(exist_ok=True)
        (ad / "repunct_ctpunc.json").write_text(json.dumps(
            [t[-1:] if t[-1:] in HARD_TAIL else "" for t in new_texts], ensure_ascii=False),
            encoding="utf-8")
        if a.dry_run:
            continue
        for r, t in zip(rows, new_texts):
            r["text"] = t
        with srt.open("w", encoding="utf-8") as f:
            for i, r in enumerate(rows, 1):
                f.write(f"{i}\n{srt_ts(r['start'])} --> {srt_ts(r['end'])}\n{r['text']}\n\n")
        meta_p = vdir / "metadata.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
        bvid = meta.get("bvid") or ""
        jp = vdir / f"{srt.stem}.jsonl"
        with jp.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({**r, "t": int(r["start"]),
                                    "url": f"https://www.bilibili.com/video/{bvid}?t={int(r['start'])}" if bvid else ""},
                                   ensure_ascii=False) + "\n")
        meta["repunct_at"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
        meta["files"] = sorted(p.relative_to(vdir).as_posix() for p in vdir.rglob("*") if p.is_file())
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("完成。记得刷新截图索引：python3 tools/correct_apply.py --dir <目录> --resync-only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
