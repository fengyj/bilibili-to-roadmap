#!/usr/bin/env python3
"""llm_pass.py — 一次调用完成两件事：①按上下文校正字幕里的专名错字；②列出该截图的时间点。

设计要点（与人工讨论后定）：
  - **模型不自己算秒数**：让它按“行号 + 原句”定位，时间戳由本地 SRT 回查，误差只来自字幕本身。
  - **纠错只做选择**：输出的 old→new 还要过硬校验（热词表 / 另一引擎文本 / 同拼音 / 漏字修复），
    不合规的直接标 rejected，由 adjudicate.py apply 决定是否落盘。
  - **截图只是候选**：仍要 1080p 抓帧 + OCR 确认；它与 OCR 版面分那条路取并集。
  - 长视频分块（默认每块 250 行、20 行重叠），每块一次调用。

用法：
    python3 tools/llm_pass.py --dir <视频目录> [--hotwords-file hw.txt] [--limit 250]
产物（都写在视频目录）：
    llm_pass.raw.json       prompt + 原始回复 + token 用量（审计/复现）
    llm_corrections.json    可直接喂 adjudicate.py apply 的 decisions
    llm_shots.json          截图候选（t / 行号 / 引句 / 预期类型 / 深链）
    llm_review.md           人读表格：纠错清单 + 截图清单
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
from pathlib import Path

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

SYSTEM = """你是中文旅游攻略视频的字幕校对与画面检索助手。你会拿到一份带行号和时间码的字幕，任务有两件：

任务A 专名纠错：找出**同音/近音写错的专有名词或术语**（地名、景点名、沟/海/滩/寨/寺、酒店、摆渡车/观光车之类的词）。
- 只改 2–6 个字的专名，不改语序、不补句子、不润色口语（"哇哩哇啦""那个""我们"这类原样保留）。
- level：H=上下文或常识能确定；M=基本确定；L=拿不准（宁可标 L 也不要瞎改）。
- old 必须是字幕里**原样出现**的片段。

任务B 截图清单：找出讲稿里**明确指示画面有图/表**的句子，例如"我们看这张图""这个表格里""这里标了""价格是""下面是路线图""这一段行程""第几梯队"。
- 只收有明确指示语的句子；"这里风景很好"这类不收。
- expect 取值：地图 / 路线图 / 表格 / 价格表 / 行程卡 / 站点图 / 其他。
- 全片最多 40 条，每 60 秒最多 1 条；宁缺勿滥。

任务C 疑点清单：找出**明显不通/不自洽**的地方，但**只报疑点，不要给新写法**（改写属于创作，禁止）：
- type 只能取：疑似听错 / 漏字多字 / 前后矛盾 / 术语不一致 / 语义断裂
- 每块最多 {REVIEW_CAP} 条（按行数 5% 给的配额，宁缺勿滥），看不出来就别报。
- 这些疑点后续会用画面 OCR 去确认，所以优先报"画面上可能有正确写法"的（门票/站点/价格/地名/表头）。

只输出 JSON，不要任何解释文字，格式：
{"corrections":[{"line":12,"old":"日泽沟","new":"日则沟","level":"H","why":"上下文是则查洼沟/树正沟并列"}],
 "review":[{"line":12,"type":"疑似听错","why":"结齐不通，疑为集齐"}],
 "shots":[{"line":13,"cue":"我们看这张图","expect":"地图","note":"四大沟分布"}]}"""


def load_srt(path: Path) -> list[dict]:
    out = []
    if not path or not Path(path).exists():
        return out
    for blk in re.split(r"\n\s*\n", Path(path).read_text(encoding="utf-8", errors="replace").strip()):
        ls = [x for x in blk.strip().splitlines() if x.strip()]
        if len(ls) < 3 or "-->" not in ls[1]:
            continue
        a, b = [x.strip().replace(".", ",") for x in ls[1].split("-->")]

        def sec(t: str) -> float:
            h, m, rest = t.split(":")
            s, ms = rest.split(",")
            return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

        out.append({"start": sec(a), "end": sec(b), "text": " ".join(ls[2:]).strip()})
    return out


def mmss(t: float) -> str:
    m, s = divmod(int(t), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def api_key_from_env_file(name: str) -> str | None:
    for p in (Path.home() / ".hermes/.env", Path.home() / ".env"):
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get(name)


def call_llm(base_url: str, key: str, model: str, messages: list[dict], max_tokens: int = 8000,
             timeout: int = 900) -> tuple[dict, str, dict]:
    url = base_url.rstrip("/") + "/chat/completions"
    body = {"model": model, "messages": messages, "max_tokens": max_tokens,
            "temperature": 0.1, "response_format": {"type": "json_object"},
            # 这个网关上的 deepseek 是“思考模型”：不关思考会把 max_tokens 全烧在 reasoning 上，正文为空
            "thinking": {"type": "disabled"}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                          "User-Agent": UA, "Accept": "application/json",
                                          "x-opencode-session": str(uuid.uuid4())})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    choice = d["choices"][0]
    content = choice["message"].get("content") or ""
    if choice.get("finish_reason") == "length" and not content.strip():
        raise RuntimeError("输出被 max_tokens 截断且正文为空（思考未关或块太大）")
    return d, content, d.get("usage") or {}


def build_prompt(meta: dict, hot: list[str], lines: list[dict],
                 en_hint: str = "", ocr_hint: str = "", hs_hint: str = "") -> str:
    head = [f"视频标题：{meta.get('title','')}", f"合集：{meta.get('collection','')}",
            f"UP主：{meta.get('uploader','')}", f"时长：{meta.get('duration_s','')} 秒"]
    if hot:
        head.append("专有名词标准写法（纠错时尽量对齐这些写法，但字幕里没出现过的不要硬塞）：" + "、".join(hot[:80]))
    head.append("注意：英文 AI 字幕是**译文**，不是原声。英文里的实体名要换成中文标准写法"
                "（Tibetan village→藏寨、Prayer Wheel House→转经房、Five Color Pond→五彩池），"
                "不要因为英文读法不同就认为中文写法没问题。")
    head.append("注意：段落里若出现成串英文字母（ASR 语言误判，如 Lookatthestorage…），"
                "属于必须清理的垃圾，可在 new 里给出清理后的整句中文。")
    body = "\n".join(f"[{i}] [{mmss(x['start'])}] {x['text']}" for i, x in enumerate(lines, 1))
    out = "\n".join(head)
    if en_hint:  # B站 ai-en 译文：同一时间窗整体给一次，不逐行硬配
        out += ("\n\n【英文 AI 字幕·同一时间窗】这是 B 站把这段中文译成英文的结果，**不是**原声英文转写；"
                "专有名词多以英文出现，可信度较高，可用来判断中文里被听错的地名/人名：\n" + en_hint)
    if hs_hint:  # 烧录字幕：创作者手写，可信度最高
        out += ("\n\n【烧录字幕·同一时间窗】这是视频画面里烧录的字幕（人写），可信度高于语音识别，"
                "中文写法以它为准：\n" + hs_hint)
    if ocr_hint:  # 画面 OCR：字可能认错，只当候选
        out += "\n\n【画面 OCR 片段·候选】从视频画面里认出的文字（同音/形近误识别很多，只能当参考，不能当证据）：\n" + ocr_hint
    return out + "\n\n字幕（要纠错的对象）：\n" + body


def window_hint(en_rows: list[dict], ocr_rows: list[tuple[str, str]],
                start: float, end: float, en_max: int = 14, ocr_max: int = 12) -> tuple[str, str]:
    """取与该块时间范围重叠的英文行 / OCR 片段（同一时间窗整体给，不逐行对齐）。"""
    en = [x for x in en_rows if x["end"] >= start - 2 and x["start"] <= end + 2]
    en_txt = " / ".join(x["text"].strip() for x in en[:en_max] if x["text"].strip())
    ocr = [f"[{t}] {x}" for t, x in ocr_rows if _mmss_in(t, start, end)][:ocr_max]
    return en_txt, "；".join(ocr)


def _mmss_in(mmss_str: str, start: float, end: float) -> bool:
    try:
        m, s = mmss_str.strip("[]").split(":")
        t = int(m) * 60 + int(s)
    except Exception:
        return False
    return start - 2 <= t <= end + 2


def same_pinyin(a: str, b: str) -> bool:
    """同音判断（逐字，多音字任一对得上就算）。

    不能用 lazy_pinyin 直接比：它只取首选读音，`藏` 默认读 cang，于是
    「葬寨 → 藏寨」这种正确纠错会被误判成不同音（这是实际发生过的 bug）。
    """
    if len(a) != len(b):
        return False
    try:
        from pypinyin import Style, pinyin
        ra = pinyin(a, style=Style.NORMAL, heteronym=True)
        rb = pinyin(b, style=Style.NORMAL, heteronym=True)
    except Exception:
        return False
    return all(set(x) & set(y) for x, y in zip(ra, rb))


def close_pinyin(a: str, b: str) -> bool:
    """**近似**同音（平翘舌/前后鼻音/鼻边音互通）：su↔shu、z↔zh、c↔ch、n↔l、in↔ing、en↔eng。

    用于救“苏正沟 → 树正沟”这类：ASR 把 zh/ch/sh 听丢，拼音对不上但确实是同一个词。
    命中时调用方会把级别降为 M（H 只留给有硬证据的）。
    """
    if len(a) != len(b):
        return False

    def norm(ch: str) -> set[str]:
        try:
            from pypinyin import Style, pinyin
            vals = pinyin(ch, style=Style.NORMAL, heteronym=True)[0]
        except Exception:
            return set()
        out = set()
        for v in vals:
            v = v.replace("zh", "z").replace("ch", "c").replace("sh", "s")
            v = v.replace("ing", "in").replace("eng", "en").replace("ang", "an")
            v = v.replace("l", "n") if v.startswith("l") else v
            out.add(v)
        return out

    return all(norm(x) & norm(y) for x, y in zip(a, b))



def fuzzy_in_evidence(new: str, corpus: str, max_diff: int = 1) -> bool:
    """`new` 是否能在证据里找到**近似**的写法（允许差 1 个字）。

    实测场景：烧录字幕 OCR 成「选择了不择路的避开」（掉了一个"慌"），
    模型正确提出「荒木泽路→慌不择路」，但严格子串匹配失败被拒 → 成语救不回来。
    """
    if not new or not corpus:
        return False
    L = len(new)
    for i in range(0, max(1, len(corpus) - L + 1)):
        w = corpus[i:i + L]
        if len(w) < L - max_diff:
            continue
        if sum(1 for a, b in zip(w, new) if a != b) <= max_diff:
            return True
    # OCR 掉字：证据里比 new 少一个字
    for j in range(L):
        cand = new[:j] + new[j + 1:]
        if len(cand) >= 3 and cand in corpus:
            return True
    return False


def near_pinyin(old: str, new: str, max_bad: int = 1) -> bool:
    """逐字同音，但允许 1 个字不同（ASR 把成语听错一个字很常见：荒木泽路/慌不择路）。"""
    if len(old) != len(new) or old == new:
        return False
    try:
        from pypinyin import Style, pinyin
        ra = pinyin(old, style=Style.NORMAL, heteronym=True)
        rb = pinyin(new, style=Style.NORMAL, heteronym=True)
    except Exception:
        return False
    def norm1(py: str) -> str:
        py = py.replace("zh", "z").replace("ch", "c").replace("sh", "s")
        py = py.replace("ing", "in").replace("eng", "en").replace("ang", "an")
        return ("n" + py[1:]) if py.startswith("l") else py

    bad = 0
    for x, y in zip(ra, rb):
        sx, sy = {norm1(v) for v in x}, {norm1(v) for v in y}
        if not (sx & sy):
            bad += 1
    return bad == max_bad


def validate(op: dict, text_all: str, hot: set[str], other: str, loose: str = "") -> tuple[bool, str]:
    """硬校验：新词必须有出处，否则拒绝。

    出处优先级：热词表 / 另一引擎文本 / 同拼音 / 漏字修复 / **标题+合集里出现过的专名**
    （最后一条专门救“标题写喀纳斯、字幕写卡拉斯”这种：模型改对了，但热词表里没有）。
    """
    old, new = (op.get("old") or "").strip(), (op.get("new") or "").strip()
    if not old or not new or old == new:
        return False, "空或未变"
    if len(old) < 2 or len(old) > 6:
        return False, "old 长度不在 2–6 字"
    if old not in text_all:
        return False, "old 不在字幕里"
    if new in hot or new in other:
        return True, ""
    # 新词里包含热词也算有出处：模型常把「黎昆草原」改成「巴里坤草原」，
    # 而热词表里只有「巴里坤」——严格全等匹配会把这种正确纠错拒掉
    if any(w and len(w) >= 2 and w in new for w in hot):
        return True, ""
    if fuzzy_in_evidence(new, other, 1):      # 证据里差一个字（OCR 掉字）也算有出处
        return True, ""
    if loose and new in loose:  # 标题/合集里的词
        return True, ""
    if same_pinyin(old, new):
        return True, ""
    if near_pinyin(old, new, 1):               # 成语/四字格错一个字的兜底
        op["level"] = op.get("level") or "M"
        return True, ""
    if close_pinyin(old, new):  # 平翘舌等听感相近 → 允许，但降级为 M（H 只给硬证据）
        op["level"] = "M"
        return True, ""
    # 漏字修复：new 是在 old 中间插入 1–3 个字，且落到了热词上
    if 0 < len(new) - len(old) <= 3 and any(h in new for h in hot):
        i = j = skipped = 0
        while i < len(old) and j < len(new):
            if old[i] == new[j]:
                i += 1
                j += 1
            else:
                skipped += 1
                j += 1
                if skipped > 3:
                    break
        if i == len(old):
            return True, ""
    return False, "新词不在热词/另一引擎/同拼音里"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="视频目录（含 .srt 与 metadata.json）")
    ap.add_argument("--hotwords-file", default=None)
    ap.add_argument("--limit", type=int, default=250, help="每块字幕行数")
    ap.add_argument("--base-url", default="https://opencode.ai/inference/go/openai/v1")
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--key-env", default="OPENCODE_GO_API_KEY")
    ap.add_argument("--no-ai-en", action="store_true", help="不把 B站英文 AI 字幕作为参考")
    ap.add_argument("--ai-en-text", dest="ai_en_text", action="store_true", default=True,
                    help="把 ai-en 时间窗文本放进 prompt（默认开）")
    ap.add_argument("--no-ocr", action="store_true", help="不把画面 OCR 片段放进 prompt")
    ap.add_argument("--no-hardsub", action="store_true", help="不把烧录字幕放进 prompt")
    ap.add_argument("--dry-run", action="store_true", help="不调 API，只用假数据验证产物格式")
    args = ap.parse_args()

    vdir = Path(args.dir)
    srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
    if not srt:
        print(f"找不到字幕：{vdir}")
        return 2
    rows = load_srt(srt)
    meta = {}
    mf = vdir / "metadata.json"
    if mf.exists():
        meta = json.loads(mf.read_text(encoding="utf-8"))
    bvid = meta.get("bvid") or ""
    hot: list[str] = []
    def _load_hotwords_default() -> list[str]:
        """没显式给 --hotwords-file 时，自动用本视频的热词（metadata 或 _audit/hotwords.txt）。

        以前只在传参时才加载，导致单独跑 llm_pass 时热词为空，几乎所有纠错都被
        “新词不在热词里”错杀（葬寨→藏寨、树镇寨→树正寨 都是这么丢的）。
        """
        out: list[str] = []
        if meta.get("hotwords"):
            out += [str(x).strip() for x in meta["hotwords"] if str(x).strip()]
        hw = vdir / "_audit" / "hotwords.txt"
        if hw.exists():
            out += [l.strip() for l in hw.read_text(encoding="utf-8").splitlines()
                    if l.strip() and not l.strip().startswith("#")]
        return list(dict.fromkeys(out))

    if args.hotwords_file and Path(args.hotwords_file).exists():
        raw = "\n".join(l for l in Path(args.hotwords_file).read_text(encoding="utf-8").splitlines()
                        if not l.strip().startswith("#"))
        hot = [w for w in re.split(r"[\s,，、]+", raw) if w]
    else:  # 默认吃本视频热词（之前这里为空 → 大量正确纠错被误杀）
        hot = _load_hotwords_default()
    print(f"[llm] 热词 {len(hot)} 个（纠错新词必须落到这里/同音/标题里）")

    # 参考材料：B站英文 AI 字幕（若存在）+ 画面 OCR（若存在）
    en_rows: list[dict] = []
    for cand in (vdir / "_audit" / "subtitle.ai-en.srt", vdir / "subtitle.ai-en.srt"):
        if cand.exists():
            en_rows = load_srt(cand)
            break
    hs_rows: list[dict] = []
    hs_p = vdir / "_audit" / "hardsub.jsonl"
    if hs_p.exists() and not args.no_hardsub:
        for line in hs_p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    hs_rows.append(json.loads(line))
                except Exception:
                    pass
    ocr_rows: list[tuple[str, str]] = []
    ocr_p = vdir / "_audit" / "ocr.txt"
    # 有 720p 烧录字幕时，**不用低清抽帧 OCR** 当证据：实测低清会把「梯队/景台」认成
    # 「标队/骨台」，两路证据打架时模型会挑错的那份。低清只留给没有烧录字幕的视频兜底。
    if ocr_p.exists() and hs_rows:
        print(f"[llm] 低清抽帧 OCR（{ocr_p.name}）不再作为证据：已有 {len(hs_rows)} 块 720p 烧录字幕")
        ocr_p = None
    if ocr_p is not None and ocr_p.exists():
        for line in ocr_p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\[(\d{2}:\d{2})\]\s*(.+)", line.strip())
            if m:
                ocr_rows.append((m.group(1), m.group(2)[:120]))
    if args.no_ai_en:
        en_rows = []
    print(f"[llm] 参考：ai-en {len(en_rows)} 行，hardsub {len(hs_rows)} 块，OCR {len(ocr_rows)} 段")

    chunks = []
    step = args.limit
    i = 0
    while i < len(rows):
        chunks.append(rows[i:i + step])
        i += step
    print(f"[llm] {len(rows)} 行 → {len(chunks)} 块（每块 ≤{step} 行）")

    raw_log, corrections, shots, review, total_cost = [], [], [], [], 0.0
    key = "" if args.dry_run else (api_key_from_env_file(args.key_env) or "")
    if not args.dry_run and not key:
        print(f"没有拿到 API key（{args.key_env}）")
        return 2

    for ci, chunk in enumerate(chunks, 1):
        w_start, w_end = chunk[0]["start"], chunk[-1]["end"]
        en_hint, ocr_hint = window_hint(en_rows, ocr_rows, w_start, w_end)
        hs_hint = " / ".join(x["text"] for x in hs_rows
                             if x["end"] >= w_start - 2 and x["start"] <= w_end + 2)[:1200]
        prompt = build_prompt(meta, hot, chunk, en_hint=args.ai_en_text and en_hint or "",
                              ocr_hint=ocr_hint if not args.no_ocr else "",
                              hs_hint=hs_hint)
        if args.dry_run:
            content = json.dumps({"corrections": [], "review": [], "shots": []}, ensure_ascii=False)
            usage = {}
        else:
            t0 = time.time()
            try:
                resp, content, usage = call_llm(args.base_url, key, args.model,
                                                [{"role": "system", "content": SYSTEM.replace(
                                                    "{REVIEW_CAP}", str(max(2, int(round(len(chunk) * 0.05)))))},
                                                 {"role": "user", "content": prompt}])
            except urllib.error.HTTPError as e:
                print(f"[llm] 第 {ci} 块 HTTP {e.code}: {e.read().decode()[:200]}")
                return 3
            total_cost += float((usage.get("opencode") or {}).get("list_cost") or 0)
            print(f"[llm] 第 {ci}/{len(chunks)} 块：{time.time()-t0:.0f}s，"
                  f"tokens {usage.get('prompt_tokens')}+{usage.get('completion_tokens')}")
            raw_log.append({"chunk": ci, "prompt": prompt, "response": content, "usage": usage})
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", content, re.S)
            data = json.loads(m.group(0)) if m else {"corrections": [], "review": [], "shots": []}
        base_idx = (ci - 1) * step
        for c in data.get("corrections") or []:
            ln = int(c.get("line") or 0)
            if not (1 <= ln <= len(chunk)):
                continue
            c["line"] = base_idx + ln
            c["t"] = round(chunk[ln - 1]["start"], 2)
            c["sentence"] = chunk[ln - 1]["text"]
            corrections.append(c)
        cap = max(2, int(round(len(chunk) * 0.05)))   # 每块：行数 5%，至少 2
        for rv in (data.get("review") or [])[:cap]:
            ln = int(rv.get("line") or 0)
            if not (1 <= ln <= len(chunk)):
                continue
            rv["line"] = base_idx + ln
            rv["t"] = round(chunk[ln - 1]["start"], 2)
            rv["text"] = chunk[ln - 1]["text"]
            rv["type"] = (rv.get("type") or "疑似听错")[:8]
            review.append(rv)
        for s in data.get("shots") or []:
            ln = int(s.get("line") or 0)
            if not (1 <= ln <= len(chunk)):
                continue
            s["line"] = base_idx + ln
            s["t"] = round(chunk[ln - 1]["start"], 2)
            s["cue_full"] = chunk[ln - 1]["text"]
            s["url"] = f"https://www.bilibili.com/video/{bvid}?t={int(s['t'])}" if bvid else ""
            shots.append(s)

    # 硬校验（与 adjudicate.apply 同一套口径）
    text_all = "".join(x["text"] for x in rows)
    hot_set = set(hot)
    # 烧录字幕（人写）作为**硬证据源**：模型给的新写法只要在烧录字幕里出现过就认可
    hs_corpus = "".join(x["text"] for x in hs_rows) if hs_rows else ""
    loose = (meta.get("title") or "") + (meta.get("collection") or "") + (meta.get("uploader") or "")
    ops = []
    for c in corrections:
        ok, why = validate(c, text_all, hot_set, hs_corpus, loose)
        c["valid"] = ok
        if not ok:
            c["reject_reason"] = why
        ops.append({"op": "replace", "old": c.get("old"), "new": c.get("new"),
                    "level": c.get("level", "M"), "evidence": f"{mmss(c['t'])} {c.get('why','')}",
                    "line": c["line"], "t": c["t"], "valid": ok,
                    **({"reject_reason": why} if not ok else {})})

    ldir = vdir / "_audit" / "llm"          # 审计类产物不进 RAG 根目录
    ldir.mkdir(parents=True, exist_ok=True)
    (ldir / "llm_pass.raw.json").write_text(json.dumps({"model": args.model, "base_url": args.base_url,
                                                         "chunks": raw_log}, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
    (ldir / "llm_corrections.json").write_text(json.dumps({"ops": ops}, ensure_ascii=False, indent=1),
                                               encoding="utf-8")
    (ldir / "llm_shots.json").write_text(json.dumps(shots, ensure_ascii=False, indent=1), encoding="utf-8")
    (ldir / "llm_issues.json").write_text(json.dumps(review, ensure_ascii=False, indent=1), encoding="utf-8")

    md = ["# LLM 通读结果（待人工验证）", "",
          f"- 视频：{meta.get('title','')}",
          f"- 字幕行数：{len(rows)}，分 {len(chunks)} 块，模型：{args.model}",
          f"- 纠错候选 {len(corrections)} 条（过硬校验 {sum(1 for c in corrections if c['valid'])} 条），"
          f"截图候选 {len(shots)} 条", f"疑点 {len(review)} 条（待 OCR 确认）", ""]
    md += ["## A. 纠错候选", "", "| # | 时间 | 原词 → 建议 | 级别 | 依据 | 原句 | 校验 |", "|---|---|---|---|---|---|---|"]
    for i, c in enumerate(corrections, 1):
        md.append(f"| {i} | [{mmss(c['t'])}](https://www.bilibili.com/video/{bvid}?t={int(c['t'])}) | "
                  f"`{c.get('old')}` → `{c.get('new')}` | {c.get('level')} | {c.get('why','')} | "
                  f"{(c.get('sentence') or '')[:40]} | {'✅' if c['valid'] else '❌ ' + c.get('reject_reason','')} |")
    md += ["", "## B. 截图候选", "", "| # | 时间 | 预期类型 | 引句 | 备注 |", "|---|---|---|---|---|"]
    for i, s in enumerate(shots, 1):
        md.append(f"| {i} | [{mmss(s['t'])}]({s.get('url','')}) | {s.get('expect','')} | "
                  f"{(s.get('cue_full') or s.get('cue') or '')[:44]} | {s.get('note','')} |")
    (ldir / "llm_review.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(f"[llm] 完成：纠错 {len(corrections)} 条（有效 {sum(1 for c in corrections if c['valid'])}），"
          f"截图 {len(shots)} 条，成本 ${total_cost:.4f} → _audit/llm/llm_review.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
