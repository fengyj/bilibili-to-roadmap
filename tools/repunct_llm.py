#!/usr/bin/env python3
"""repunct_llm.py — 用 LLM 给字幕重新打标点（只动标点，一个字都不许改）。

为什么不用本地 ct-punc 就够：ct-punc 会偶尔断错（实测「请喷他们，不要喷我」被断成「不要喷。我」）。
LLM 有上下文，断句更稳；而且这里做了**无损校验**：

    去掉标点后的字符序列必须与原文完全一致，否则该行退回原标点。

用法：
    python tools/repunct_llm.py --dir <视频目录或合集目录>
    python tools/repunct_llm.py --dir <目录> --check-only
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
import urllib.request
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
PUNCT = set("，。、；：？！…—·“”‘’（）《》〈〉【】,.!?;:\"'`~()[]{}")
KEEP_TAIL = "。？！"

SYSTEM = """你是中文播讲稿的标点编辑。任务：只调整标点，绝对不许增删或改动任何文字。
规则：
1. 不许改字、不许合并、不许拆分行；每行输出的汉字/数字/字母序列必须与输入**完全一致**。
2. 一行内部按语义断句：句子结束用「。」；同一句内的停顿用「，」；并列词语用「、」；疑问用「？」。
3. 不要在每行末尾都补「。」——只有这句话真的说完了才用「。」，没说完就留空或用「，」。
4. 删掉多余的重复标点。
只输出 JSON：{"lines":[{"i":序号,"t":"加好标点的整行文字"}]}"""


def bare(t: str) -> str:
    return "".join(c for c in t if c not in PUNCT and not c.isspace())


def srt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def load_rows(p: Path) -> list[dict]:
    rows = []
    for blk in re.split(r"\n\s*\n", p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip()):
        ls = blk.strip().splitlines()
        if len(ls) < 3 or "-->" not in ls[1]:
            continue

        def sec(t: str) -> float:
            hh, mm, rest = t.split(":")
            ss, mss = rest.split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(mss) / 1000

        a, b = ls[1].split("-->")
        rows.append({"start": sec(a.strip()), "end": sec(b.strip()),
                     "text": " ".join(x.strip() for x in ls[2:])})
    return rows


def call_llm(base_url: str, key: str, model: str, messages: list[dict], timeout: int = 900) -> str:
    body = {"model": model, "messages": messages, "max_tokens": 8000, "temperature": 0.1,
            "response_format": {"type": "json_object"}, "thinking": {"type": "disabled"}}
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 "User-Agent": UA, "Accept": "application/json",
                 "x-opencode-session": str(uuid.uuid4())})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    return (d["choices"][0]["message"].get("content") or "")


def fix_chunk(rows: list[dict], base_url: str, key: str, model: str, log,
              keep_input: bool = False) -> tuple[int, int]:
    # 把原文标点全去掉再交给模型：否则它倾向"保持原样"，已有的错标点改不掉
    # （实测「请喷他们不要喷。我」原样回来了）
    feed = (lambda t: t) if keep_input else bare
    numbered = "\n".join(f"{i}. {feed(r['text'])}" for i, r in enumerate(rows, 1))
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"给下面 {len(rows)} 行重新打标点，只输出 JSON：\n\n{numbered}"}]
    try:
        raw = call_llm(base_url, key, model, msgs)
        got = json.loads(raw).get("lines") or []
    except Exception as exc:                                  # noqa: BLE001
        log(f"    块失败：{exc}")
        return 0, len(rows)
    by_i = {}
    for o in got:
        try:
            by_i[int(o.get("i"))] = str(o.get("t") or "")
        except Exception:                                     # noqa: BLE001
            continue
    ok = bad = 0
    for i, r in enumerate(rows, 1):
        cand = by_i.get(i, "").strip()
        if not cand or bare(cand) != bare(r["text"]):
            bad += 1
            continue
        cand = cand.rstrip("，、；：,;")
        if cand and cand[-1] not in KEEP_TAIL and bare(cand) == bare(r["text"]):
            pass
        r["text"] = cand or r["text"]
        ok += 1
    return ok, bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="视频目录或合集目录")
    ap.add_argument("--chunk", type=int, default=60)
    ap.add_argument("--base-url", default=os.environ.get("LLM_BASE", "https://opencode.ai/inference/go/openai/v1"))
    ap.add_argument("--model", default=os.environ.get("LLM_MODEL", "deepseek-v4.1-flash"))
    ap.add_argument("--key-env", default="OPENCODE_GO_API_KEY")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--no-tail-guard", action="store_true", help="不按 ct-punc 的段末判定收敛")
    ap.add_argument("--keep-input-punct", action="store_true", help="保留输入标点（默认先去掉再重打）")
    a = ap.parse_args()

    key = os.environ.get(a.key_env, "")
    if not key:  # 与 llm_pass.py 一致：~/.hermes/.env 或 ~/.env
        for env_p in (Path.home() / ".hermes" / ".env", Path.home() / ".env"):
            if not env_p.exists():
                continue
            for line in env_p.read_text(encoding="utf-8").splitlines():
                if line.startswith(a.key_env + "="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
            if key:
                break
    if not key:
        print(f"没有 {a.key_env}", file=sys.stderr)
        return 2

    root = Path(a.dir)
    vdirs = [root] if (root / "metadata.json").exists() else sorted(p.parent for p in root.rglob("metadata.json"))
    for vdir in vdirs:
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        if not srt:
            continue
        rows = load_rows(srt)
        if not rows:
            continue
        guard = []
        gp = vdir / "_audit" / "repunct_ctpunc.json"
        if gp.exists() and not a.no_tail_guard:
            try:
                guard = json.loads(gp.read_text(encoding="utf-8"))
            except Exception:                                  # noqa: BLE001
                guard = []
        ok = bad = 0
        for s in range(0, len(rows), a.chunk):
            o, b = fix_chunk(rows[s:s + a.chunk], a.base_url, key, a.model, print,
                             keep_input=a.keep_input_punct)
            ok += o
            bad += b
        if guard and len(guard) == len(rows):
            # 段末句号的判定权交给 ct-punc：它认为是句子结束才保留，否则去掉
            for i, r in enumerate(rows):
                # 注意：空串 in "。？！" 是 True（子串判定），必须显式判断非空
                if r["text"][-1:] in KEEP_TAIL and not (guard[i] and guard[i] in KEEP_TAIL):
                    r["text"] = r["text"][:-1].rstrip()
        ends: dict[str, int] = {}
        for r in rows:
            k = r["text"][-1:] if r["text"][-1:] in PUNCT else "(无)"
            ends[k] = ends.get(k, 0) + 1
        print(f"  {vdir.name[:34]:36s} 采纳 {ok}/{len(rows)}（退回 {bad}）→ 段末 {ends}")
        if a.check_only:
            continue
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
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("完成。记得刷新截图索引：python3 tools/correct_apply.py --dir <目录> --resync-only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
