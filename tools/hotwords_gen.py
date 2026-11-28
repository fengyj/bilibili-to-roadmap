#!/usr/bin/env python3
"""hotwords_gen.py — 用标题/简介/tags 让模型生成该视频的 ASR 热词表。

为什么值得花这一次调用：paraformer 的 hotword 只能命中"词表里已有的词"，
而 adjudicate.py 的硬校验也要求纠错结果落在词表里。词表缺词 → 同音专名改不动
（实测硬校验通过率只有 57–58%，被拒的大多是"表里没这个词"）。

输入只用**视频自带的信息**（标题 / 简介 / tags / UP / 合集），不依赖转写稿，
所以可以在 ASR 之前跑；一次约 400 input token / 150 output token。

用法:
    python3 tools/hotwords_gen.py --title "…" --desc "…" --tags "贵州,苗寨,梯田" \
        --collection "百大&超小众景区怎么玩" --up "开元心旅行" --out hw.txt

输出文件：一行一个词，`#` 开头为注释（来源、模型、时间）。解析时忽略注释。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

BASE = "https://opencode.ai/inference/go/openai/v1"
MODEL = "deepseek-v4.1-flash"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SYSTEM = (
    "你是中文旅游/纪录片视频的字幕专名表生成器。"
    "只输出 JSON，不要解释。任务：根据视频标题、简介、tags 推断这条视频里最可能被念到的专有名词，"
    "用于纠正语音识别（ASR）的同音错字。"
)

PROMPT = """视频标题：{title}
UP 主：{up}
所属合集：{collection}
视频简介：{desc}
tags：{tags}

请列出这条视频里**最可能被口播提到**的专有名词，用于 ASR 热词：
1) 地名与景点：沟/海/滩/瀑布/湖/山/峰/岭/谷/寺/村/寨/镇/县/乡/站/桥/垭口/观景台/服务区/游客中心 等；
2) 线路名、系列名/节目名（标题或合集名里的固定短语，例如把"避世旅行""百大景区怎么玩"当专名列出）、
   交通工具与票务固定说法（"观光车""摆渡车""包车""旺季"）；
3) 人名、品牌、当地菜品/物产。

硬约束：
- 只给**确信存在**的名字，宁少勿错；不要臆造景点，不要写"某某景区"这种占位；
- 去掉通用词：旅游、攻略、风景、记录、视频、推荐、小众、避坑、行程等；
- 标题/合集名里出现的**系列名、节目名、口号式短语**要留下（ASR 最容易把它们听成同音词）；
- 每条 2–8 个汉字，中文，不要拼音、不要英文、不要标点；
- 数量 30–60 个，按"视频里出现的可能性"从高到低排。

输出格式：
{{"hotwords": ["…", "…"], "reason": "一句话说明依据"}}"""


def post(payload: dict, key: str, base_url: str = BASE, timeout: int = 120) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 # 不带 UA 会被 Cloudflare 挡成 403 error code 1010
                 "User-Agent": UA, "Accept": "application/json",
                 "x-opencode-session": str(uuid.uuid4())},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def clean(words, limit: int) -> list[str]:
    out, seen = [], set()
    for w in words or []:
        w = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(w)).strip()
        if not (2 <= len(w) <= 8):
            continue
        if not re.search(r"[\u4e00-\u9fa5]", w):
            continue
        if w in seen:
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--desc", default="")
    ap.add_argument("--tags", default="", help="逗号或空格分隔")
    ap.add_argument("--collection", default="")
    ap.add_argument("--up", default="")
    ap.add_argument("--out", required=True, help="输出 txt（一行一个词，含 # 注释）")
    ap.add_argument("--max", type=int, default=60)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--base-url", default=BASE)
    ap.add_argument("--key-env", default="OPENCODE_GO_API_KEY")
    ap.add_argument("--dry-run", action="store_true", help="不调 API，打印 prompt")
    a = ap.parse_args()

    tags = ", ".join(t for t in re.split(r"[,，\s]+", a.tags) if t)
    prompt = PROMPT.format(title=a.title, up=a.up or "-", collection=a.collection or "-",
                           desc=(a.desc or "-")[:900], tags=tags or "-")
    if a.dry_run:
        print(prompt)
        return 0

    key = os.environ.get(a.key_env) or ""
    if not key:  # 与 llm_pass.py 一致：~/.hermes/.env 或 ~/.env
        for env in (Path.home() / ".hermes" / ".env", Path.home() / ".env"):
            if not env.exists():
                continue
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith(a.key_env + "="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
            if key:
                break
    if not key:
        print(f"[hotwords] 缺少 {a.key_env}，跳过自动热词", file=sys.stderr)
        return 2

    t0 = time.time()
    payload = {
        "model": a.model, "temperature": 0.2, "max_tokens": 1200,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": prompt}],
    }
    try:
        r = post(payload, key, a.base_url)
    except urllib.error.HTTPError as e:
        print(f"[hotwords] HTTP {e.code}: {e.read()[:300]!r}", file=sys.stderr)
        return 1
    ch = (r.get("choices") or [{}])[0]
    txt = (ch.get("message") or {}).get("content") or ""
    if not txt.strip():
        print(f"[hotwords] 模型返回空正文（finish={ch.get('finish_reason')}）", file=sys.stderr)
        return 1
    try:
        data = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
    except Exception as exc:
        print(f"[hotwords] JSON 解析失败：{exc}｜{txt[:200]}", file=sys.stderr)
        return 1

    words = clean(data.get("hotwords"), a.max)
    usage = r.get("usage") or {}
    p = Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join([
        f"# 自动热词表（模型根据 标题/简介/tags 生成）",
        f"# 生成时间：{datetime.now().isoformat(timespec='seconds')}｜模型：{a.model}",
        f"# 标题：{a.title}",
        f"# 依据：{data.get('reason', '')}",
        f"# token：in {usage.get('prompt_tokens', '?')} / out {usage.get('completion_tokens', '?')}",
        *words,
    ]) + "\n", encoding="utf-8")
    print(f"[hotwords] {len(words)} 词 / {time.time() - t0:.1f}s "
          f"(in {usage.get('prompt_tokens', '?')} / out {usage.get('completion_tokens', '?')} token) → {p}")
    print("[hotwords] " + " ".join(words))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
