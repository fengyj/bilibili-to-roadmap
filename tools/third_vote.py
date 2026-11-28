#!/usr/bin/env python3
"""third_vote.py — 第三票：ASR 与烧录字幕「同一位置各差 1 个字」时，用全片词频/热词表投票定谁对。

为什么需要它：`白族→自族`、`牦牛坪→耗牛坪` 这类错误，ASR 和 OCR 在**同一个字**上各错一次，
谁也不是权威；再 OCR 一遍、再让模型猜一遍都不解决。但"同一个词在这条视频里出现过几次、
热词表里怎么写"是客观证据——这就是第三票。

两种模式
  A 两源不一致 → 投票：烧录写法在全片出现 ≥2 次、ASR 写法只出现 1 次（就是它自己）→ 采用烧录写法
  B 两源一致但可疑 → 词表吸附：字幕里的词与热词表/标题里的词只差 1 个字 → 吸附到词表写法（M 级）

产出 `_audit/llm/third_vote_ops.json`（与 llm_corrections.json 同结构），交给 correct_apply 应用。

用法：
    python3 tools/third_vote.py --dir <视频目录> [--min-support 2] [--max-ops 40] [--apply]
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hardsub as H  # noqa: E402  load_rows / jsonl 读法复用

CJK = re.compile(r"^[\u4e00-\u9fff]+$")
# 纯语法字不参与投票（`的/地/得`、`了/子` 这种替换必然是对一半错一半）
STOP = set("的了着过是在有和跟与及或把被给让从对向于很都也就还只才又再我你他她它们这那哪"
           "什么呢吗吧啊嗯哦个上下里来到去说要会能可没不最更太已将被所而且但如因为所以")


def load_blocks(vdir: Path) -> list[dict]:
    p = vdir / "_audit" / "hardsub.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_words(vdir: Path) -> list[str]:
    """热词表 + 标题（人工/权威来源，模式 B 只用这两样）。"""
    out: list[str] = []
    hw = vdir / "_audit" / "hotwords.txt"
    if hw.exists():
        out += [x.strip() for x in hw.read_text(encoding="utf-8").splitlines() if x.strip()]
    mp = vdir / "metadata.json"
    if mp.exists():
        m = json.loads(mp.read_text(encoding="utf-8"))
        t = str(m.get("title") or vdir.name)
        out += [w for w in re.split(r"[^\u4e00-\u9fff]+", t) if 2 <= len(w) <= 8]
    return [w for w in out if CJK.match(w) and 2 <= len(w) <= 8]



def _py(ch: str) -> set[str]:
    try:
        from pypinyin import Style, pinyin
        return set(pinyin(ch, style=Style.NORMAL, heteronym=True)[0])
    except Exception:
        return set()


def near_py(a: str, b: str) -> bool:
    """同音或近音（平翘舌/前后鼻音/鼻边音互通）。

    为什么要这道闸：投票只该用于"同一个字被听/认错"，不该用于"根本不是一个词"。
    实测反例：ASR「中门介」vs 烧录「南门介」，投票会把「中门」改成「南门」——那是换词，
    不是纠错。加了这道闸之后只保留 san→shan、lin→ning、yi→yi 这类真近音。
    """
    if a == b:
        return True

    def norm(v: str) -> str:
        v = v.replace("zh", "z").replace("ch", "c").replace("sh", "s")
        v = v.replace("ing", "in").replace("eng", "en").replace("ang", "an")
        return ("n" + v[1:]) if v.startswith("l") else v

    for x in _py(a):
        for y in _py(b):
            if x == y or norm(x) == norm(y):
                return True
    return False


def near(a: str, b: str) -> int:
    """同长度、差几个字（不是数就不算近似）。"""
    if len(a) != len(b):
        return -1
    return sum(1 for x, y in zip(a, b) if x != y)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--min-support", type=int, default=2, help="胜出写法至少要出现几次")
    ap.add_argument("--max-ops", type=int, default=40)
    ap.add_argument("--apply", action="store_true", help="产出后立刻交给 correct_apply 应用")
    a = ap.parse_args()

    vdir = Path(a.dir).expanduser().resolve()
    _srt, rows = H.load_rows(vdir)
    blocks = load_blocks(vdir)
    if not rows or not blocks:
        print("[vote] 缺字幕或烧录块，跳过")
        return 0
    words = load_words(vdir)

    # 模式 A 的语料：全片 ASR + 全片烧录 + 热词 + 标题
    corpus = "\n".join([r["text"] for r in rows] + [b["text"] for b in blocks] + words)
    # 模式 B 的语料：只用权威来源（热词/标题），否则会自我印证
    curated = set(words)

    ops: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(old: str, new: str, level: str, evidence: str, row: dict, line: int, t: float) -> None:
        if old == new or (old, new) in seen or len(ops) >= a.max_ops:
            return
        seen.add((old, new))
        ops.append({"op": "replace", "old": old, "new": new, "level": level,
                    "evidence": evidence, "line": line, "t": round(t, 2), "valid": True})

    # ---------------- 模式 A：两源不一致 → 第三票 ----------------
    # 只在"ASR 与烧录在同一位置各差 1 个字"的**具体位置**上投票，不做全篇扫描：
    # 全篇 2–4 字窗口 + 词表 1 字差 会匹配到一切（实测「管理/大巴/大水 → 大理」这类垃圾）。
    n_pairs = n_agree = n_absorb = 0
    pats = [w for w in curated if 2 <= len(w) <= 5]
    for li, r in enumerate(rows, 1):
        rt = r["text"]
        cues = [b for b in blocks if b["end"] > r["start"] and b["start"] < r["end"]]
        for b in cues:
            ct = b["text"]
            if not ct:
                continue
            sm = difflib.SequenceMatcher(None, rt, ct, autojunk=False)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag != "replace" or (i2 - i1) != 1 or (j2 - j1) != 1:
                    continue
                asr_ch, hs_ch = rt[i1], ct[j1]
                if asr_ch == hs_ch or asr_ch in STOP or hs_ch in STOP:
                    continue
                if not (CJK.match(asr_ch) and CJK.match(hs_ch)):
                    continue
                if not near_py(asr_ch, hs_ch):     # 换词不算纠错（中门/南门 这种要拦掉）
                    continue
                n_pairs += 1
                # 上下文一律从**字幕**取（不是从烧录块取）：否则 old 可能不是字幕里的原串，
                # correct_apply 会报"整份字幕里没有 old"而跳过（张家界 中门介/南门介 就这么丢的）
                left = rt[max(0, i1 - 2):i1]
                right = rt[i2:i2 + 2]
                cand_asr = (left + asr_ch + right)[-5:]
                cand_hs = (left + hs_ch + right)[-5:]
                if len(cand_hs) < 2 or not CJK.match(cand_hs):
                    continue
                ch, ca = corpus.count(cand_hs), corpus.count(cand_asr)
                if ch >= a.min_support and ca <= 1 and ch > ca:
                    add(cand_asr, cand_hs, "H",
                        f"第三票：烧录「{cand_hs}」全片 {ch} 次 / ASR「{cand_asr}」{ca} 次",
                        r, li, b["start"])
                    continue
                if ca >= a.min_support and ch <= 1:
                    n_agree += 1          # ASR 写法有全片支持 → 字幕本来就是对的
                    continue
                # 两源互不支持（各错一次）→ 模式 B：拿热词/标题当第三票
                win_hs = left[-2:] + hs_ch + right[:2]
                win_asr = left[-2:] + asr_ch + right[:2]
                for w in pats:
                    if len(w) != len(win_hs):
                        continue
                    if near(win_hs, w) != 1 or near(win_asr, w) != 0:
                        continue          # 词表写法必须"只在分歧的那个字上"和烧录不同、与 ASR 一致
                    add(win_hs, w, "M", f"词表第三票：热词/标题写作「{w}」", r, li, b["start"])
                    n_absorb += 1
                    break

    out = vdir / "_audit" / "llm"
    out.mkdir(parents=True, exist_ok=True)
    (out / "third_vote_ops.json").write_text(
        json.dumps({"ops": ops, "pairs": n_pairs, "asr_confirmed": n_agree}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"[vote] 单字分歧 {n_pairs} 处（ASR 写法有全片支持 {n_agree} 处不改，词表第三票 {n_absorb} 处）；"
          f"候选 {len(ops)} 条 → {out / 'third_vote_ops.json'}")
    for o in ops:
        print(f"  {'✓' if o['level'] == 'H' else '·'} {o['old']} → {o['new']}  ({o['level']}, "
              f"行 {o['line']}, {o['evidence']})")

    if a.apply and ops:
        r = subprocess.run([sys.executable, str(Path(__file__).with_name("correct_apply.py")),
                            "--dir", str(vdir), "--ops", str(out / "third_vote_ops.json"),
                            "--min-level", "M"], text=True, capture_output=True)
        print(r.stdout.strip()[-1200:] or r.stderr.strip()[-800:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
