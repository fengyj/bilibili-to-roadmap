#!/usr/bin/env python3
"""asr_funasr.py — 用 FunASR paraformer-zh 转写（可选热词），供 bili_subs.py 调用。

必须跑在装了 funasr+torch 的 Python 里（项目主 venv 不装 torch）：
    /home/eric/.venvs/asr-test/bin/python tools/asr_funasr.py --audio a.wav --out out.json \
        --hotwords "九寨沟 箭竹海 镜海" --threads 8 --punc

输出 JSON：
    {"engine": "paraformer-zh", "hotwords": [...], "elapsed_s": 23.9, "rtf": 16.5,
     "segments": [{"start": 0.05, "end": 3.2, "text": "大家好，我们百大景区怎么玩…"}, ...]}

分段策略：paraformer 不给句子边界，只给每个 token 的毫秒时间戳。
先按 token 间静音间隙（默认 >600ms）切，再按最大字数（默认 42 字）二次切分，
最后可选 ct-punc 给每段加标点（标点只用于可读性，不参与时间对齐）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

import numpy as np
import soundfile as sf


def load_audio(path: str) -> str:
    """funasr 只吃 wav；非 wav 一律重采样成 16k 单声道临时 wav。"""
    if path.lower().endswith(".wav"):
        info = sf.info(path)
        if info.samplerate == 16000 and info.channels == 1:
            return path
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if sr != 16000:
        n = int(round(len(mono) * 16000 / sr))
        idx = np.linspace(0, len(mono) - 1, n)
        mono = np.interp(idx, np.arange(len(mono)), mono).astype("float32")
    out = path.rsplit(".", 1)[0] + ".16k.wav"
    sf.write(out, mono, 16000, subtype="PCM_16")
    return out


def split_tokens(tokens: list[str], ts: list[list[int]], max_gap_ms: int, max_chars: int):
    """按间隙 + 最大字数切段，返回 [(start_s, end_s, text)]。"""
    segs, cur, cur_start = [], [], None
    prev_end = None
    for tok, (s, e) in zip(tokens, ts):
        if cur and prev_end is not None and (s - prev_end) > max_gap_ms:
            segs.append((cur_start / 1000.0, prev_end / 1000.0, "".join(cur)))
            cur, cur_start = [], None
        if not cur:
            cur_start = s
        cur.append(tok)
        prev_end = e
        if len(cur) >= max_chars:  # 二次切分，避免一段太长
            segs.append((cur_start / 1000.0, e / 1000.0, "".join(cur)))
            cur, cur_start = [], None
    if cur:
        segs.append((cur_start / 1000.0, prev_end / 1000.0, "".join(cur)))
    return segs


def redistribute_punc(punct_text: str, segs: list[tuple]) -> list[tuple]:
    """把整篇标点串按各段“去标点字数”切回原段，标点跟随所在段。

    这样段末标点是**全文语境**下的真实结果：句子真结束才有「。」，被切开的地方是「，」或没有。
    """
    np_chars = lambda t: re.sub(r"[^\w\u4e00-\u9fff]", "", t)
    lens = [len(np_chars(s[2])) for s in segs]
    bounds, acc = [], 0
    for L in lens:
        acc += L
        bounds.append(acc)
    bufs: list[list[str]] = [[] for _ in segs]
    idx = cnt = 0
    for ch in punct_text:
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            cnt += 1
            while idx < len(bounds) - 1 and cnt > bounds[idx]:
                idx += 1
        bufs[idx].append(ch)
    return [(s, e, "".join(b).strip()) for (s, e, _), b in zip(segs, bufs)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--hotwords", default="", help="空格分隔的热词表")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--max-gap", type=int, default=600, help="切段间隙（毫秒）")
    ap.add_argument("--max-chars", type=int, default=42)
    ap.add_argument("--punc", action="store_true", help="用 ct-punc 给每段加标点")
    args = ap.parse_args()

    from funasr import AutoModel

    wav = load_audio(args.audio)
    hot = [w for w in args.hotwords.split() if w]

    t0 = time.time()
    model = AutoModel(model="paraformer-zh", vad_model="fsmn-vad", disable_update=True,
                      device="cpu", ncpu=args.threads)
    res = model.generate(input=wav, batch_size_s=300, return_timestamp=True,
                         hotword=" ".join(hot) if hot else None)
    elapsed = time.time() - t0

    # 拼多个 vad 片段：时间戳按顺序累加偏移（vad 段之间是有序的）
    tokens: list[str] = []
    stamps: list[list[int]] = []
    offset = 0
    for item in res:
        text = (item.get("text") or "").strip()
        ts = item.get("timestamp") or []
        toks = text.split()
        if not toks or not ts:
            continue
        n = min(len(toks), len(ts))
        toks, ts = toks[:n], ts[:n]
        base = offset
        if base:
            ts = [[s + base, e + base] for s, e in ts]
        tokens += toks
        stamps += ts
        offset = max(e for _, e in ts) + 1

    segs = split_tokens(tokens, stamps, args.max_gap, args.max_chars)

    if args.punc and segs:
        # 整篇一次打标点，再按各段字数切回去：
        # 逐段打标点会让**每段末尾**都被补「。」（我们的分段是按间隙切的，不是句子边界），
        # 于是“一句话没说完也加句号”。整篇打标点后，段末是「。」才是真的句子结束。
        try:
            pm = AutoModel(model="ct-punc", disable_update=True, device="cpu", ncpu=args.threads)
            full = "".join(s[2] for s in segs)
            out = pm.generate(input=[full])
            punct = (out[0].get("text") if out else "") or ""
            np_chars = lambda t: re.sub(r"[^\w\u4e00-\u9fff]", "", t)
            if punct and len(np_chars(punct)) == len(np_chars(full)):
                segs = redistribute_punc(punct, segs)
            else:  # 对不上就退回逐段（至少不会崩）
                pout = pm.generate(input=[s[2] for s in segs])
                if len(pout) == len(segs):
                    segs = [(s, e, (o.get("text") or t).strip()) for (s, e, t), o in zip(segs, pout)]
        except Exception as exc:  # 标点失败不影响主流程
            print(f"[warn] punc 失败：{exc}", file=sys.stderr)

    # 合并被切开的句子：段尾没有句末标点就并到下一段（避免“熊猫。海”这种把专名劈开）
    if segs:
        merged, buf = [], None
        for s, e, t in segs:
            if buf is None:
                buf = [s, e, t]
            else:
                buf[1], buf[2] = e, buf[2] + t
            if re.search(r"[。！？；!?;]$", buf[2]) or len(buf[2]) >= args.max_chars * 2:
                merged.append(tuple(buf))
                buf = None
        if buf:
            merged.append(tuple(buf))
        segs = merged

    total = segs[-1][1] if segs else 0
    payload = {
        "engine": "paraformer-zh",
        "model": "paraformer-zh + fsmn-vad" + (" + ct-punc" if args.punc else ""),
        "hotwords": hot,
        "elapsed_s": round(elapsed, 1),
        "rtf": round(total / elapsed, 2) if elapsed else None,
        "audio_s": round(total, 1),
        "segment_count": len(segs),
        "segments": [{"start": round(s, 2), "end": round(e, 2), "text": t} for s, e, t in segs],
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"[paraformer] {len(segs)} 段 / {total:.0f}s，耗时 {elapsed:.0f}s（{payload['rtf']}x），热词 {len(hot)} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
