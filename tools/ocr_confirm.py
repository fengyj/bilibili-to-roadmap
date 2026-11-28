#!/usr/bin/env python3
"""ocr_confirm.py — 用画面 OCR 去确认模型报的「疑点」，确认到才改字幕。

流程位置：字幕纠错 → **本脚本** → 截图（截图用定稿字幕）
- 输入：`_audit/llm/llm_issues.json`（模型只报疑点，不给新写法）
- 做法：对每个疑点，在 [t−1, t+4] 抓 3 帧 1080P（远端 seek，不下整片）→ rapidocr
       拿画面文字与字幕该行做**同音/近音比对**，只把"画面上真写着另一种写法"的当候选
- 没命中 → 不改，只写进 `_audit/review.md`（用户定的规则）
- 产出：`_audit/llm/ocr_ops.json`（与 llm_corrections.json 同结构），交给 correct_apply 应用

用法：
    python3 tools/ocr_confirm.py --dir <视频目录> [--max 8] [--frames 3] [--apply]
直链默认自动用 yt-dlp -g 取（需要 cookie）；也可 --remote-url 直接给。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shots as S  # noqa: E402  复用 seek / OCR / srt 解析

CJK = re.compile(r"[\u4e00-\u9fff]")


def py_set(ch: str, near: bool = False) -> set[str]:
    try:
        from pypinyin import Style, pinyin
        vals = set(pinyin(ch, style=Style.NORMAL, heteronym=True)[0])
    except Exception:
        return set()
    if not near:
        return vals
    out = set()
    for v in vals:
        v = v.replace("zh", "z").replace("ch", "c").replace("sh", "s")
        v = v.replace("ing", "in").replace("eng", "en").replace("ang", "an")
        if v.startswith("l"):
            v = "n" + v[1:]
        out.add(v)
    return out


def cand_pairs(sub_text: str, ocr_text: str) -> list[tuple[str, str, str]]:
    """在画面 OCR 文本里找与字幕行同音/近音但写法不同的片段 → [(old, new, level)]。"""
    hits, seen = [], set()
    for L in range(2, 7):
        for i in range(len(sub_text) - L + 1):
            w = sub_text[i:i + L]
            if not all(CJK.match(c) for c in w):
                continue
            for j in range(len(ocr_text) - L + 1):
                c = ocr_text[j:j + L]
                if c == w or not all(CJK.match(x) for x in c):
                    continue
                diff = [k for k in range(L) if w[k] != c[k]]
                if len(diff) != 1:
                    continue          # 只接受“差一个字”的听错（差两个字多半是巧合撞词）
                if py_set(w[diff[0]]) & py_set(c[diff[0]]):
                    lv = "H"
                elif py_set(w[diff[0]], True) & py_set(c[diff[0]], True):
                    lv = "M"
                else:
                    continue
                if (w, c) not in seen:
                    seen.add((w, c))
                    hits.append((w, c, lv))
    # 去掉互为子串的重复（保留更长的那条）
    hits.sort(key=lambda x: -len(x[0]))
    out = []
    for w, c, lv in hits:
        if any(w in o[0] and w != o[0] for o in out):
            continue
        out.append((w, c, lv))
    return out


def remote_url(bvid: str, cookies: str | None, height: int = 1080) -> str | None:
    cmd = [sys.executable, "-m", "yt_dlp", "-f", f"bv*[height<={height}]/bv*", "-g"]
    if cookies and Path(cookies).exists():
        cmd += ["--cookies", cookies]
    cmd.append(f"https://www.bilibili.com/video/{bvid}/")
    r = subprocess.run(cmd, capture_output=True, text=True)
    urls = [u for u in r.stdout.split() if u.startswith("http")]
    return urls[0] if urls else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--issues", default=None, help="默认 _audit/llm/llm_issues.json")
    ap.add_argument("--remote-url", default=None)
    ap.add_argument("--cookies", default=os.path.expanduser("~/.cookies/bilibili.txt"))
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--max", type=int, default=8, help="本视频最多确认几个疑点")
    ap.add_argument("--frames", type=int, default=3)
    ap.add_argument("--offsets", default="-1,1.5,4", help="相对疑点时间的取帧偏移（秒）")
    ap.add_argument("--apply", action="store_true", help="确认到的直接写回字幕")
    a = ap.parse_args()

    vdir = Path(a.dir)
    issues_p = Path(a.issues) if a.issues else vdir / "_audit" / "llm" / "llm_issues.json"
    if not issues_p.exists():
        print(f"没有疑点文件：{issues_p}（先跑 tools/llm_pass.py）")
        return 2
    issues = json.loads(issues_p.read_text(encoding="utf-8"))[:a.max]
    if not issues:
        print("疑点为空，无需 OCR 确认")
        return 0

    meta = json.loads((vdir / "metadata.json").read_text(encoding="utf-8"))
    bvid = meta.get("bvid") or ""
    url = a.remote_url or remote_url(bvid, a.cookies, a.height)
    if not url:
        print("拿不到直链（cookie 失效？），跳过 OCR 确认")
        return 2

    import av
    offsets = [float(x) for x in a.offsets.split(",")][:a.frames]
    try:
        import rapidocr_onnxruntime as ro
        eng = ro.RapidOCR()
    except Exception as exc:
        print(f"OCR 引擎不可用：{exc}")
        return 2

    hdrs = "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0\r\nReferer: https://www.bilibili.com/\r\n"
    ops, missed = [], []
    cap = av.open(url, options={"headers": hdrs})
    try:
        for it in issues:
            t = float(it.get("t") or 0)
            raw_line = it.get("text") or ""            # 原句（带标点），用于确认候选确实出自这一行
            sub_text = re.sub(r"[^\u4e00-\u9fff]", "", raw_line)
            found = []
            for off in offsets:
                fr = S._seek_frame(cap, max(0.0, t + off))
                if fr is None:
                    continue
                rgb = fr.to_ndarray(format="rgb24")
                txt, _ = S.ocr_stats(rgb, eng)
                if not txt:
                    continue
                # 画面文字按行（shots.py 用 | 连接）切开，候选最好本身是一个独立标签（表格/站点名那种）
                ocr_lines = [x.strip() for x in re.split(r"[|｜\n]", txt) if x.strip()]
                for old, new, lv in cand_pairs(sub_text, re.sub(r"[^\u4e00-\u9fff]", "", txt)):
                    # 候选必须：① old 真出现在这一行；② new 这一行里没有（否则不是这里的问题）
                    if old not in raw_line or new in raw_line:
                        continue
                    # 精度闸：new 要么是画面里的独立标签，要么所在那一行很短（表头/站点名）
                    # 精度闸：new 必须出现在某个**短标签行的开头**（"神鸡啄食"、"剑岩草海"、"金铃海"）
                    # —— 只是"某行里含这几个字"太松，会把「观景点」里的字凑成假候选
                    if not any(re.sub(r"[^\u4e00-\u9fff]", "", ln).startswith(new)
                               and len(re.sub(r"[^\u4e00-\u9fff]", "", ln)) <= 10 for ln in ocr_lines):
                        continue
                    found.append({"op": "replace", "old": old, "new": new, "level": lv,
                                  "line": int(it.get("line") or 0), "t": t,
                                  "evidence": f"OCR@{t + off:.1f}s 画面写着「{txt[:40]}」", "valid": True})
            strong = [f for f in found if f["level"] == "H"]
            weak = [f for f in found if f["level"] != "H"]
            if weak:
                missed.append({**it, "why": (it.get("why") or "") + f" ｜ OCR 只给出近似候选：{[(f['old'], f['new']) for f in weak][:2]}"})
            found = strong
            if found:
                seen = set()
                for f in found:
                    k = (f["old"], f["new"])
                    if k not in seen:
                        seen.add(k)
                        ops.append(f)
                print(f"  ✓ {int(t)//60:02d}:{int(t)%60:02d} 疑点「{(it.get('text') or '')[:24]}」→ "
                      f"{[(f['old'], f['new']) for f in found][:3]}")
            else:
                missed.append(it)
                print(f"  · {int(t)//60:02d}:{int(t)%60:02d} 疑点「{(it.get('text') or '')[:24]}」OCR 未命中，不改")
    finally:
        cap.close()

    ldir = vdir / "_audit" / "llm"
    (ldir / "ocr_ops.json").write_text(json.dumps({"ops": ops}, ensure_ascii=False, indent=1), encoding="utf-8")
    mf = vdir / "metadata.json"
    if mf.exists():
        m = json.loads(mf.read_text(encoding="utf-8"))
        m["ocr_confirmed"] = {"issues": len(issues), "ops": len(ops), "missed": len(missed),
                              "applied_ops": [{"old": o["old"], "new": o["new"], "t": o["t"]} for o in ops]}
        mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    if missed:
        lines = ["# 未确认的疑点（OCR 画面里没有对应写法，按约定不改）", "",
                 "| 时间 | 疑点类型 | 原句 | 说明 |", "|---|---|---|---|"]
        for it in missed:
            mm, ss = divmod(int(it.get("t") or 0), 60)
            lines.append(f"| {mm:02d}:{ss:02d} | {it.get('type','')} | {(it.get('text') or '')[:40]} | {it.get('why','')[:40]} |")
        (vdir / "_audit" / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"[ocr] 疑点 {len(issues)} 个 → 确认 {len(ops)} 条候选，未命中 {len(missed)} 个"
          f"（明细 _audit/llm/ocr_ops.json）")
    if a.apply and ops:
        r = subprocess.run([sys.executable, str(Path(__file__).with_name("correct_apply.py")),
                            "--dir", str(vdir), "--ops", str(ldir / "ocr_ops.json"), "--min-level", "M"])
        return r.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
