#!/usr/bin/env python3
"""review_pass.py — 全局语义复审：通读整篇字幕，挑出"读不通"的地方，再拿证据定夺。

为什么需要它：ASR 的错误有时候**四类现有证据全都救不了**——
烧录字幕 OCR 糊了、没有 ai-en、热词表没这词、同音候选被闸挡住。
例：3 月那条 16:22「开元寺的樱花也开了，股市配樱花很出片」，
「股市」明显该是「古寺」，但同期烧录块是「尤元守时楼化世开寸」这种烂 OCR，也没有 ai-en。

流程：
  1 通读（一次 LLM 调用）：只给"行号 + 正文"，不给时间轴/URL
  2 取证（每个可疑点单独走）：
       a 该行时间窗内的烧录块（同音/形近比对，字烂也是弱证据）
       b ai-en 对应时间片的英文（只取"看起来像拼音"的 token 当读音锚）
  3 落地闸：必须等长 + 音近/形近；有证据 → H，无证据但语义明显不通 → M
     产出 _audit/llm/review_ops.json，走 correct_apply 通道（可审计、可回滚）

用法：
    python tools/review_pass.py --dir <视频目录>            # 只产 ops，不改字幕
    python tools/review_pass.py --dir <视频目录> --apply     # 产 ops 并应用 M 及以上
    python tools/review_pass.py --dir <目录> --no-lineno    # A/B 测：不给行号
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import llm_pass as L  # noqa: E402  复用 load_srt / call_llm / near_pinyin / mmss

SYSTEM = """你是中文旅游攻略视频的字幕语义校对员。输入是一段连续的字幕正文，每行前面是行号。

你的任务：**挑出读不通的地方**，不是润色文风。只报这四类：
A 明显不是中文说法 / 搭配错误（例：「股市配樱花很出片」里的「股市」）
B 上下文自相矛盾（时间、季节、地点、数量冲突）
C 地名 / 人名 / 景区名写错字（读音或字形与常见写法不符）
D 串行、重复吐字、半句被腰斩（例：「要要天方案案」「库尔德宁宁」）

不要报：口语化表达、方言、省略主语、语气词、标点问题、你个人不喜欢的措辞。
判断标准是"**观众听到这句会觉得主播说错了**"（语义/常识/专名写错），不是"可以写得更漂亮"。
拿不准就不要报——漏报的代价远小于误报。

输出 JSON：
{"issues":[{"line":行号,"span":"原文里出问题的词（只给这一段，不要整句）","guess":"你认为的正确写法",
            "kind":"A|B|C|D","why":"一句话说明","conf":0.0-1.0}]}

硬要求：
- span 必须是原文里**逐字出现**的连续片段，不能改写、不能跨行拼接
- guess 尽量与 span 等长；不等长必须在 why 里说明理由（例如整词替换）
- 宁少勿滥：最多 10 条，按 conf 从高到低；拿不准就不要报
- 例：真错——「股市配樱花很出片」（股市应作古寺）、「年位就是年前数钱」（年位应作年味）
       不算错——「吃一身雪」（口语夸张）、「锥形小山」（正常说法）"""

def homophone(old: str, new: str) -> bool:
    """同音/近音判定：完全同音、恰好差 1 字、平翘舌前后鼻音互通，都算。"""
    if len(old) != len(new):
        return False
    return (L.same_pinyin(old, new) or L.near_pinyin(old, new) or L.close_pinyin(old, new))


PINYIN_TOKEN = re.compile(r"\b[A-Z][a-z]{2,}(?:[A-Z][a-z]+)*\b|\b[A-Z]{2,}[a-z]+\b")


def chunks(rows: list[dict], size: int = 120, overlap: int = 10):
    i = 0
    while i < len(rows):
        yield rows[i:i + size]
        if i + size >= len(rows):
            break
        i += size - overlap


def build_input(rows: list[dict], lineno: bool = True) -> str:
    if lineno:
        return "\n".join(f"{r['i']}| {r['text']}" for r in rows)
    return "\n".join(r["text"] for r in rows)


def ask(base_url: str, key: str, model: str, text: str, offset: int, lineno: bool) -> list[dict]:
    hint = ("每行开头的数字是行号，" if lineno else "输入没有行号，请自己数行（第一行是 1），")
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"{hint}以下是连续字幕：\n\n{text}"}]
    raw = L.call_llm(base_url, key, model, msgs, max_tokens=6000)[1]   # (data, content, usage)
    try:
        data = json.loads(raw)
    except Exception:                                          # noqa: BLE001
        m = re.search(r"\{.*\}", raw or "", re.S)
        data = json.loads(m.group(0)) if m else {"issues": []}
    out = []
    for it in (data.get("issues") or []):
        try:
            ln = int(it.get("line"))
        except Exception:                                      # noqa: BLE001
            continue
        if not lineno:                                         # 无行号时模型给的是块内序号
            ln = offset + ln
        span = str(it.get("span") or "").strip()
        guess = str(it.get("guess") or "").strip()
        if not span or not guess:
            continue
        out.append({"line": ln, "span": span, "guess": guess,
                    "kind": str(it.get("kind") or "A"), "why": str(it.get("why") or "")[:120],
                    "conf": float(it.get("conf") or 0.5)})
    return out


def hs_window(blocks: list[dict], r: dict, pad: float = 2.0) -> str:
    return "".join(b["text"] for b in sorted(blocks, key=lambda x: x["start"])
                   if b["end"] > r["start"] - pad and b["start"] < r["end"] + pad)


def en_window(en_rows: list[dict], r: dict, pad: float = 2.0) -> str:
    txt = " ".join(e["text"] for e in en_rows
                   if e["end"] > r["start"] - pad and e["start"] < r["end"] + pad)
    return txt


def pinyin_hit(word: str, en_text: str) -> bool:
    """ai-en 里的拼音专名能不能对上这个词（读音锚）。"""
    toks = PINYIN_TOKEN.findall(en_text or "")
    if not toks:
        return False
    import pypinyin
    py = "".join(x[0] for x in pypinyin.lazy_pinyin(word)).lower()
    py = re.sub(r"[^a-z]", "", py)
    for t in toks:
        tl = re.sub(r"[^a-z]", "", t.lower())
        if not tl or len(tl) < 3:
            continue
        if py and (tl in py or py in tl):
            return True
        if difflib.SequenceMatcher(None, tl, py).ratio() >= 0.7:
            return True
    return False


def judge(iss: dict, rows: list[dict], blocks: list[dict], en_rows: list[dict], corpus: str) -> dict | None:
    idx = iss["line"]
    if not (1 <= idx <= len(rows)):
        return None
    r = rows[idx - 1]
    old, new = iss["span"], iss["guess"]
    if not old or not new or old == new or old not in r["text"]:
        return None
    # 闸 1：只允许等长替换（宁可漏改，不要改写句子）
    if len(old) != len(new):
        return None
    # 闸 2：必须音近或形近，否则模型就是在"改写"
    same_sound = homophone(old, new)
    same_shape = difflib.SequenceMatcher(None, old, new).ratio() >= 0.5
    if not (same_sound or same_shape):
        return None
    # 取证
    hs = hs_window(blocks, r)
    en = en_window(en_rows, r)
    ev, level = [], "M"
    # 烧录证据：新词必须**真的出现在**这一行的烧录块里（字烂也要能对上），
    # 只凭"音近"就放行会把「泉州→全州」这种模型臆想也算成硬证据
    if hs:
        if new in hs:
            ev.append(f"hardsub@{int(r['start'])}s「{hs[-28:]}」")
            level = "H"
        elif difflib.SequenceMatcher(None, new, hs).ratio() >= 0.5 and all(ch in hs for ch in new):
            ev.append(f"hardsub 近似@{int(r['start'])}s「{hs[-24:]}」")
    # ai-en 证据：只认"拼音 token 对得上新词、且对不上旧词"（两边都对得上就没法判别方向）
    if en and pinyin_hit(new, en) and not pinyin_hit(old, en):
        ev.append(f"ai-en「{en[-36:]}」拼音锚")
        level = "H"
    # 用法支持：新词在别处用过 / 旧词只此一处
    n_new, n_old = corpus.count(new), corpus.count(old)
    if n_new >= 2 and n_old <= 1:
        ev.append(f"全片用法：{new}×{n_new} / {old}×{n_old}")
        level = "H"
    if not ev and iss["kind"] in ("A", "B") and iss["conf"] >= 0.9 and len(old) >= 2:
        ev.append(f"语义不通（{iss['kind']}，conf {iss['conf']:.2f}）")
        if iss["kind"] == "B":       # 事实类（时间/数量）没有硬证据时只记清单，不自动改
            level = "L"
    if not ev:
        return None
    if level == "L":
        return {"op": "review-row-span", "line": idx, "t": round(r["start"], 2),
                "old": old, "new": new, "level": "L", "valid": False,
                "evidence": f"{iss['kind']}｜" + "；".join(ev)[:170]}
    return {"op": "replace-row-span", "line": idx, "t": round(r["start"], 2),
            "old": old, "new": new, "level": level, "valid": True,
            "evidence": f"{iss['kind']}｜" + "；".join(ev)[:170]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--chunk", type=int, default=120)
    ap.add_argument("--overlap", type=int, default=10)
    ap.add_argument("--apply", action="store_true", help="产 ops 后立即应用（M 及以上）")
    ap.add_argument("--no-lineno", action="store_true", help="A/B 用：不给行号")
    ap.add_argument("--passes", type=int, default=2,
                    help="复审跑几遍取并集（模型有随机性：同一篇有时报「股市」有时不报，2 遍实测更稳）")
    ap.add_argument("--dry-run", action="store_true", help="不调模型，只读现有 review_ops.json")
    ap.add_argument("--base-url", default="https://opencode.ai/inference/go/openai/v1")
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--key-env", default="OPENCODE_GO_API_KEY")
    a = ap.parse_args()

    vdir = Path(a.dir)
    srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
    if not srt:
        print(f"没有找到字幕：{vdir}")
        return 2
    rows = L.load_srt(srt)
    for i, r in enumerate(rows, 1):
        r["i"] = i
    corpus = "".join(r["text"] for r in rows)
    bp = vdir / "_audit/hardsub.jsonl"
    blocks = [json.loads(l) for l in bp.read_text(encoding="utf-8").splitlines() if l.strip()] if bp.exists() else []
    ep = vdir / "_audit/subtitle.ai-en.srt"
    en_rows = L.load_srt(ep) if ep.exists() else []

    key = L.api_key_from_env_file(a.key_env) or ""
    if not key and not a.dry_run:
        print(f"没有 {a.key_env}", file=sys.stderr)
        return 2

    issues: list[dict] = []
    if not a.dry_run:
        for p_i in range(max(1, a.passes)):
            for rows_c in chunks(rows, a.chunk, a.overlap):
                off = rows_c[0]["i"] - 1
                got = ask(a.base_url, key, a.model, build_input(rows_c, not a.no_lineno), off, not a.no_lineno)
                print(f"  第{p_i + 1}遍 块 {off + 1}-{off + len(rows_c)}：{len(got)} 条可疑")
                issues += got
    seen = set()
    uniq = []
    for it in issues:
        k = (it["line"], it["span"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    ops = [o for o in (judge(it, rows, blocks, en_rows, corpus) for it in uniq) if o]
    # 同形扩散：「年位」这种错在同一片子里会反复出现（实测 5 次，模型只报 3 次）。
    # 规则：同音等长替换 + 新词在全片已用过 ≥2 次 → 把所有同形旧词一起改（证据同源）。
    extra = []
    for o in list(ops):
        if o["op"] != "replace-row-span" or len(o["old"]) != len(o["new"]):
            continue
        if corpus.count(o["new"]) < 2 or not homophone(o["old"], o["new"]):
            continue
        for i, r in enumerate(rows, 1):
            if i == o["line"] or o["old"] not in r["text"]:
                continue
            if any(x["line"] == i and x["old"] == o["old"] for x in ops + extra):
                continue
            extra.append({"op": "replace-row-span", "line": i, "t": round(r["start"], 2),
                          "old": o["old"], "new": o["new"], "level": "H", "valid": True,
                          "evidence": f"同形扩散（{o['old']}×{corpus.count(o['old'])} → {o['new']}×{corpus.count(o['new'])}，源自行 {o['line']}）"})
    if extra:
        print(f"  同形扩散：+{len(extra)} 条（{extra[0]['old']}→{extra[0]['new']} 等）")
    ops += extra
    out = vdir / "_audit/llm/review_ops.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"issues": uniq, "ops": ops}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"可疑 {len(uniq)} 条 → 可落地 {len(ops)} 条（H {sum(1 for o in ops if o['level']=='H')} / M {sum(1 for o in ops if o['level']=='M')}）")
    for o in ops[:20]:
        print(f"  行{o['line']:3d} {o['old']}→{o['new']} [{o['level']}] {o['evidence'][:80]}")
    if a.apply and ops:
        py = sys.executable
        r = subprocess.run([py, str(HERE / "correct_apply.py"), "--dir", str(vdir),
                            "--ops", str(out), "--min-level", "M", "--no-sweep"],
                           capture_output=True, text=True, timeout=900)
        print((r.stdout or r.stderr)[-500:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
