#!/usr/bin/env python3
"""asr_engine.py — 在装好 funasr 的解释器里跑单个 ASR 引擎（供 asr_bench.py 调用）。

输出 JSON：{engine, model, text, elapsed_s, load_s, n_chunks}
"""
from __future__ import annotations

import argparse
import json
import time

MODELS = {
    "paraformer": "paraformer-zh",
    "nano": "FunAudioLLM/Fun-ASR-Nano-2512",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--engine", required=True, choices=sorted(MODELS))
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--hotwords", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from funasr import AutoModel

    kw = dict(model=MODELS[a.engine], vad_model="fsmn-vad", device="cpu",
              ncpu=a.threads, disable_update=True)
    t0 = time.time()
    m = AutoModel(**kw)
    load_s = time.time() - t0

    gen: dict = dict(input=a.audio, batch_size_s=300)
    if a.engine == "paraformer":
        gen["return_timestamp"] = True
        if a.hotwords:
            gen["hotword"] = a.hotwords
    t0 = time.time()
    res = m.generate(**gen)
    elapsed = time.time() - t0

    text = "".join((r.get("text") or "") for r in res)
    try:
        from funasr.utils.postprocess_utils import rich_transcription_postprocess
        text = rich_transcription_postprocess(text)
    except Exception:  # noqa: BLE001
        pass
    json.dump({"engine": a.engine, "model": MODELS[a.engine], "text": text,
               "load_s": round(load_s, 1), "elapsed_s": round(elapsed, 1),
               "n_chunks": len(res)}, open(a.out, "w"), ensure_ascii=False)
    print(f"[{a.engine}] load {load_s:.0f}s / run {elapsed:.0f}s / chars {len(text)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
