#!/usr/bin/env python3
"""asr_funasr.py — FunASR 转写，供 bili_subs.py 调用。

默认引擎 **Fun-ASR-Nano**（更准，约 2.6x 实时，自带标点与字级时间戳）；
`--engine paraformer` 可退回 paraformer-zh（约 16x 实时，需要 ct-punc 补标点）。

必须跑在装了 funasr+torch 的 Python 里（项目主 venv 不装 torch）：
    /home/eric/.venvs/asr-test/bin/python tools/asr_funasr.py --audio a.wav --out out.json \
        --hotwords "九寨沟 箭竹海 镜海" --threads 8

输出 JSON：
    {"engine": "funasr-nano", "hotwords": [...], "elapsed_s": 23.9, "rtf": 2.6,
     "segments": [{"start": 0.05, "end": 3.2, "text": "大家好，我们百大景区怎么玩…"}, ...]}

分段策略：
- paraformer 只给 token 时间戳：先按静音间隙（>600ms）切，再按最大字数切，最后 ct-punc 整篇打标点。
- nano 给整段文本 + 逐字时间戳（含标点）：按其自带标点断句，按间隙/字数二次切。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

import numpy as np
import soundfile as sf

NANO_MODEL = "FunAudioLLM/Fun-ASR-Nano-2512"
SENT_END = "。！？!?"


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
    """paraformer：按间隙 + 最大字数切段，返回 [(start_s, end_s, text)]。"""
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


def split_nano(text: str, ts: list[list[int]], offset_ms: int,
               max_gap_ms: int, max_chars: int):
    """nano：逐字时间戳可能比字数少几个（标点占位差异），按比例映射。

    三步：① 按句末标点/长间隙切句；② 超长句在靠近上限的逗号处二次切；③ 过短段并入下一段。
    """
    n_c, n_t = len(text), len(ts)

    def t_at(i: int) -> tuple[int, int]:
        j = 0 if n_c <= 1 else round(i * (n_t - 1) / (n_c - 1))
        s, e = ts[min(n_t - 1, max(0, j))]
        return s + offset_ms, e + offset_ms

    chars: list[tuple[str, int, int]] = []
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        s, e = t_at(i)
        chars.append((ch, s, e))
    if not chars:
        return []

    # ① 句末 / 长间隙
    blocks: list[list[tuple[str, int, int]]] = []
    cur: list[tuple[str, int, int]] = []
    for k, item in enumerate(chars):
        if cur and item[1] - chars[k - 1][2] > max_gap_ms:
            blocks.append(cur)
            cur = []
        cur.append(item)
        if item[0] in SENT_END and len(cur) >= 6:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)

    # ② 超长句按标点切
    pieces: list[list[tuple[str, int, int]]] = []
    for blk in blocks:
        while len(blk) > max_chars:
            cut = max_chars
            for j in range(max_chars, max(4, int(max_chars * 0.5)) - 1, -1):
                if blk[j - 1][0] in "，、；,;":
                    cut = j
                    break
            pieces.append(blk[:cut])
            blk = blk[cut:]
        if blk:
            pieces.append(blk)

    # ③ 过短段并入**下一段**（避免把「接下来」拆成「接」+「下来」）
    merged: list[list[tuple[str, int, int]]] = []
    for piece in pieces:
        if merged:
            prev = merged[-1]
            prev_dur = (prev[-1][2] - prev[0][1]) / 1000.0
            if len(prev) < 4 or prev_dur < 0.6:
                piece = merged.pop() + piece
        merged.append(piece)

    segs = []
    for piece in merged:
        start = piece[0][1] / 1000.0
        end = max(piece[-1][2] / 1000.0, start + 0.2)
        segs.append((start, end, "".join(c[0] for c in piece)))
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


def merge_short(segs: list[tuple], max_chars: int) -> list[tuple]:
    """段尾没有句末标点就并到下一段（避免“熊猫。海”这种把专名劈开）。"""
    if not segs:
        return segs
    merged, buf = [], None
    for s, e, t in segs:
        if buf is None:
            buf = [s, e, t]
        else:
            buf[1], buf[2] = e, buf[2] + t
        if re.search(r"[。！？；!?;]$", buf[2]) or len(buf[2]) >= max_chars * 2:
            merged.append(tuple(buf))
            buf = None
    if buf:
        merged.append(tuple(buf))
    return merged


def gen_paraformer(wav: str, hot: list[str], args) -> tuple[list[tuple], float, str]:
    from funasr import AutoModel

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
        if offset:
            ts = [[s + offset, e + offset] for s, e in ts]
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

    desc = "paraformer-zh + fsmn-vad" + (" + ct-punc" if args.punc else "")
    return segs, elapsed, desc


def gen_nano(wav: str, hot: list[str], args) -> tuple[list[tuple], float, str]:
    from funasr import AutoModel

    t0 = time.time()
    model = AutoModel(model=NANO_MODEL, vad_model="fsmn-vad", device="cpu",
                      ncpu=args.threads, disable_update=True)
    res = model.generate(input=wav, batch_size_s=300,
                         hotword=" ".join(hot) if hot else None)
    elapsed = time.time() - t0

    segs: list[tuple] = []
    abs_last = 0
    for item in res:
        text = (item.get("text") or "").strip()
        ts = item.get("timestamp") or []
        if not text or not ts:
            continue
        # 多块时：若本块时间戳明显回退，说明是重新计时，要接在上一块后面
        offset = abs_last if ts[0][0] + 1000 < abs_last else 0
        part = split_nano(text, ts, offset, args.max_gap, args.max_chars)
        if part:
            segs += part
            abs_last = max(abs_last, int(part[-1][1] * 1000))
    return segs, elapsed, "Fun-ASR-Nano + fsmn-vad"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--engine", default="nano", choices=["nano", "paraformer"])
    ap.add_argument("--hotwords", default="", help="空格分隔的热词表")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--max-gap", type=int, default=600, help="切段间隙（毫秒）")
    ap.add_argument("--max-chars", type=int, default=42)
    ap.add_argument("--punc", action="store_true", help="paraformer 用 ct-punc 补标点（nano 自带）")
    args = ap.parse_args()

    wav = load_audio(args.audio)
    hot = [w for w in args.hotwords.split() if w]

    gen = gen_nano if args.engine == "nano" else gen_paraformer
    segs, elapsed, model_desc = gen(wav, hot, args)
    if args.engine == "paraformer":
        # paraformer 没有句子边界，靠合并把被间隙切开的专名接回去；
        # nano 自带标点、句子完整，再合并只会让一格字幕过长。
        segs = merge_short(segs, args.max_chars)

    total = segs[-1][1] if segs else 0
    payload = {
        "engine": args.engine,
        "model": model_desc,
        "hotwords": hot,
        "elapsed_s": round(elapsed, 1),
        "rtf": round(total / elapsed, 2) if elapsed else None,
        "audio_s": round(total, 1),
        "segment_count": len(segs),
        "segments": [{"start": round(s, 2), "end": round(e, 2), "text": t} for s, e, t in segs],
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"[{args.engine}] {len(segs)} 段 / {total:.0f}s，耗时 {elapsed:.0f}s"
          f"（{payload['rtf']}x），热词 {len(hot)} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
