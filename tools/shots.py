#!/usr/bin/env python3
"""shots.py — 从视频里挑“有信息量的画面”（信息卡/表格/地图/示意图）并存成图片 + 文本。

为什么不用帧差/SSIM 做主触发：景区攻略视频是实拍 + 航拍 + 白底信息卡混排，
镜头一直在动，帧差和 SSIM 会把每个镜头切换都当成“有意义的画面变化”，
触发率接近 100%。真正的判据是“画面里有没有可读的文字/结构化信息”。

本实现的主触发是 OCR 文字量（管线里本来就有 rapidocr），并用
“白底卡片分 + 感知哈希去重 + 稳定性（0.5s 后仍相似才算定格）”做补充与过滤。

用法：
    python3 tools/shots.py --video media.mp4 --out shots/ --step 5 [--bvid BVxxx] [--json shots.jsonl]
输出：
    shots/0001_000120.jpg …           全帧 JPEG
    <out>/shots.jsonl                 每行 {t, file, chars, kind, phash, text, url}
    <out>/shots.md                    人读索引（时间深链）
    <audit>/snap_debug.jsonl          cue 状态分段决策（审计用）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np


def _sanitize_sys_path() -> None:
    """去掉外部注入的 site-packages（被宿主 venv 的 PYTHONPATH 污染时 PIL/av 会 import 错版本）。"""
    prefix = str(Path(sys.prefix)).lower()
    keep = []
    for p in sys.path:
        if not p:
            continue
        low = p.lower()
        if prefix and low.startswith(prefix):
            keep.append(p)
            continue
        if ("hermes/installs" in low) or ("/installs/" in low and ("site-packages" in low or "dist-packages" in low)):
            continue
        keep.append(p)
    sys.path[:] = keep


_sanitize_sys_path()


def card_score(rgb: np.ndarray) -> float:
    """白底/低熵/有边缘 → 信息卡的概率分（0~1）。纯 numpy，320×180 上约 2ms。"""
    g = rgb.mean(axis=2)
    white = float((g > 225).mean())
    flat = 1.0 - min(1.0, float(g.std()) / 64.0)
    # 边缘密度：横向/纵向相邻像素差
    edges = (np.abs(np.diff(g, axis=0)).mean() + np.abs(np.diff(g, axis=1)).mean()) / 255.0
    edge_score = min(1.0, edges / 0.12)
    return round(0.45 * white + 0.30 * flat + 0.25 * edge_score, 3)


def phash(rgb: np.ndarray, size: int = 32) -> int:
    """极简感知哈希（均值哈希的 DCT-lite 版）：缩到 8×8 灰度后与均值比较。"""
    from PIL import Image
    img = Image.fromarray(rgb).convert("L").resize((8, 8), Image.BILINEAR)
    a = np.asarray(img, dtype=np.float32)
    bits = (a > a.mean()).flatten()
    val = 0
    for b in bits:
        val = (val << 1) | int(b)
    return val


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


WATERMARK = __import__("re").compile(
    r"(bi[a-z0-9]{0,4}bi[a-z0-9]{0,3}|lilbi|dilbi|bilibi|jiuzhaigou|开元|千元|元心|心放|心旅行|旅行山|信书市)",
    __import__("re").I)


def ocr_stats(rgb: np.ndarray, eng, keep: tuple[float, float] = (0.05, 0.82)) -> tuple[str, dict]:
    """整帧 OCR + 版面统计：文字块数量、散布范围、平均长度。

    地图/示意图的 OCR 特征不是“字多”，而是“很多短标签散布在整幅画面里”；
    实拍+字幕的帧通常只有 1–2 长句集中在底部（底部本就被 keep 过滤掉）。
    """
    from PIL import Image
    import tempfile, os
    img = Image.fromarray(rgb)
    tmp = Path(tempfile.gettempdir()) / f"shots_{os.getpid()}.jpg"
    img.save(tmp, "JPEG", quality=90)
    try:
        res, _ = eng(str(tmp))
    finally:
        tmp.unlink(missing_ok=True)
    h, w = rgb.shape[0], rgb.shape[1]
    y0, y1 = h * keep[0], h * keep[1]
    lines, centers, lens = [], [], []
    for it in (res or []):
        if len(it) < 2 or not str(it[1]).strip():
            continue
        box, t = it[0], str(it[1]).strip()
        try:
            cy = sum(p[1] for p in box) / len(box)
            cx = sum(p[0] for p in box) / len(box)
        except Exception:
            cy, cx = h * 0.5, w * 0.5
        if not (y0 <= cy <= y1):
            continue
        t = str(it[1]).strip()
        if WATERMARK.search(t) or not (len(t) > 1 or t in ("北", "南", "东", "西")):
            continue
        if not re.search(r"[\u4e00-\u9fa5]", t) and len(t) <= 8:  # 纯拉丁碎片（水印/台标残片）
            continue
        lines.append(t)
        centers.append((cx / w - 0.5, cy / h - 0.5))
        lens.append(len(t))
    if centers:
        spread = float(np.mean([abs(x) + abs(y) for x, y in centers]))
        avg_len = sum(lens) / len(lens)
    else:
        spread, avg_len = 0.0, 0.0
    return " | ".join(lines), {"n": len(lines), "spread": round(spread, 3), "avg_len": round(avg_len, 1)}


def ocr(rgb: np.ndarray, eng, keep: tuple[float, float] = (0.05, 0.82)) -> str:
    return ocr_stats(rgb, eng, keep)[0]


def layout_score(st: dict) -> float:
    """版面分：短标签越多、散布越广，越像地图/示意图/行程卡（与字数无关）。"""
    n = st.get("n", 0)
    if n < 4:
        return 0.0
    s = min(1.0, (n - 3) / 7.0) * 0.50
    s += min(1.0, st.get("spread", 0) / 0.30) * 0.30
    s += 0.20 if st.get("avg_len", 99) <= 12 else 0.06
    return round(min(1.0, s), 3)


def classify(text: str, chars: int) -> str:
    import re
    if chars < 6:
        return "visual"  # 地图/示意图/纯画面
    digits = len(re.findall(r"\d", text))
    keys = len(re.findall(r"元|公里|分钟|门票|天|住宿|交通|号楼|米|小时", text))
    if digits >= 6 or keys >= 3:
        return "card-table"
    return "card-text"


def crop_region(rgb: np.ndarray, top: float, bottom: float) -> np.ndarray:
    """只取画面中间带（默认去掉底部字幕区与顶部水印区），识别时用，截图仍用整帧。"""
    h = rgb.shape[0]
    return rgb[int(h * top):int(h * bottom)]


def diagram_score(rgb: np.ndarray) -> float:
    """地图/示意图/表格的画面结构分（不看文字量）。

    判据：白底占比高 + 长直线多（行/列投影上成片边缘）+ 色彩不花（照片色彩方差大）。
    """
    g = rgb.mean(axis=2)
    e = np.abs(np.diff(g, axis=0))[:, :]  # 行方向差
    e = (e > 24)
    row_hits = (e.mean(axis=1) > 0.35).mean()
    e2 = (np.abs(np.diff(g, axis=1)) > 24)
    col_hits = (e2.mean(axis=0) > 0.35).mean()
    white = float((g > 225).mean())
    rgb_f = rgb.astype(np.float32)
    colorful = float(np.mean(rgb_f.std(axis=(0, 1))) / 64.0)  # 0≈纯色/白底，1≈照片
    grid = min(1.0, (row_hits + col_hits) * 2.5)
    return round(0.40 * grid + 0.35 * white + 0.25 * (1.0 - min(1.0, colorful)), 3)


PRIOR_KW = ("地图", "示意图", "路线图", "这张图", "这个图", "这张", "表格", "列表", "价格", "门票",
            "票价", "多少钱", "公里", "车点", "站点", "停车场", "班车", "区间车", "观光车", "梯队",
            "时间表", "行程", "几天", "住宿", "公里数", "路线", "海拔", "平面图")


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


def sub_ctx(srt: list[dict], t: float, before: float = 4, after: float = 4) -> dict:
    """取该时刻前后的字幕：当前句、前一句、后一句，以及整段的“在讲图/表”先验分。"""
    if not srt:
        return {"cur": "", "before": "", "after": "", "prior": 0.0, "kw": []}
    cur = next((x for x in srt if x["start"] - 1 <= t <= x["end"] + 1), None)
    prev = next((x for x in reversed(srt) if x["end"] < t - 1), None)
    nxt = next((x for x in srt if x["start"] > t + 1), None)
    win = "".join(x["text"] for x in srt if t - before <= x["start"] <= t + after)
    kws = [k for k in PRIOR_KW if k in win]
    return {"cur": cur["text"] if cur else "", "before": prev["text"] if prev else "",
            "after": nxt["text"] if nxt else "", "prior": round(min(1.0, len(kws) / 3.0), 2),
            "kw": kws}


def center_gray(rgb: np.ndarray, size=(160, 90)) -> np.ndarray:
    """取画面中心带（去掉上下 18% 的字幕/角标）作为比较用的灰度缩略。"""
    from PIL import Image
    h, w = rgb.shape[:2]
    c = rgb[int(h * 0.18):int(h * 0.82), int(w * 0.18):int(w * 0.82)]
    return np.asarray(Image.fromarray(c).convert("L").resize(size, Image.BILINEAR), dtype=np.float32)


def sample_window(cap, t0: float, t1: float, step: float = 0.5) -> list[tuple[float, np.ndarray]]:
    """一次 seek 到 t0，顺序解码到 t1，按 step 采样（返回时间 + 整帧 rgb）。"""
    cap.seek(int((t0 - 0.6) * 1e6))
    out, nxt = [], t0
    for fr in cap.decode(video=0):
        if fr.time is None or fr.time + 1e-6 < nxt:
            continue
        nxt = fr.time + step
        out.append((round(float(fr.time), 2), fr.to_ndarray(format="rgb24")))
        if fr.time > t1:
            break
    return out


def text_similar(a: str, b: str) -> float:
    import difflib
    na = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", a or "")
    nb = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", b or "")
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def find_dup(kept: list[dict], t: float, ph: int, text: str, chars: int, kind: str = "") -> dict | None:
    """判断当前帧是不是“已经存过的那张图”。

    注意：`variant`（同图加注/箭头/高亮）**不能被文本相似度去重掉**——这类画面文本几乎一样，
    但它恰恰是最有解释力的那张，必须单独留一张。
    """
    for k in kept:
        if hamming(k["phash"], ph) <= 6:
            return k
        if abs(k["t"] - t) > 25:
            continue
        if hamming(k["phash"], ph) <= 14:
            return k
        if kind == "variant":
            continue
        if text_similar(k.get("text", ""), text) >= 0.90:  # 几乎同一份文字 → 同一张图
            return k
        if chars and chars * 3 <= k.get("chars", 0):       # 读得明显更差
            return k
    return None


def segment_states(samples: list[tuple[float, np.ndarray]], cut: float = 25.0,
                   soft: float = 3.5, still: float = 1.5) -> list[dict]:
    """把窗口内的帧分成若干“状态”：静止（幻灯片）／加注（同图变高亮）／换图。

    判据只用中心区灰度差的时序：
      d > cut            → 硬切，新状态（换图）
      d 在 soft..cut     → 同图变化（加注/箭头/高亮）
      d < still 持续     → 静止段（图表被停住给人看）
    """
    if not samples:
        return []
    states: list[dict] = []
    cur = {"start": samples[0][0], "end": samples[0][0], "frames": [samples[0]],
           "d": 0.0, "kind": "base", "still_run": 0}
    prev = center_gray(samples[0][1])
    for t, rgb in samples[1:]:
        g = center_gray(rgb)
        d = float(np.abs(g - prev).mean())
        prev = g
        if d > cut:
            states.append(cur)
            cur = {"start": t, "end": t, "frames": [(t, rgb)], "d": round(d, 2), "kind": "new", "still_run": 0}
        elif d >= soft:
            states.append(cur)
            cur = {"start": t, "end": t, "frames": [(t, rgb)], "d": round(d, 2),
                   "kind": "variant", "still_run": 0}
        else:
            cur["end"] = t
            cur["frames"].append((t, rgb))
            if d < still:
                cur["still_run"] += 1
    states.append(cur)
    for s in states:
        s["static"] = s["still_run"] >= 2  # 至少连续 1 秒几乎不变
    return states


def _seek_frame(cap, target: float, max_advance: int = 900):
    """seek 到就近关键帧后向前追到目标时刻（关键帧常比目标早 3–6 秒）。"""
    cap.seek(int(target * 1e6))
    n = 0
    for fr in cap.decode(video=0):
        n += 1
        if fr.time is not None and fr.time >= target - 0.02:
            return fr
        if n > max_advance:
            break
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="本地视频（整片抽样用；只跑 cue 窗口时随便给个小文件即可）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--step", type=float, default=5.0, help="抽样步长（秒）")
    ap.add_argument("--bvid", default="")
    ap.add_argument("--json", default=None, help="截图索引（默认 <out>/shots.jsonl）")
    ap.add_argument("--audit-dir", default=None,
                    help="调试/审计产物目录（默认 <out>）；管线里传 <视频>/_audit")
    ap.add_argument("--card-threshold", type=float, default=0.45,
                    help="卡片分高于此值、且至少 10 字，也算候选（召回地图/示意图）")
    ap.add_argument("--hit-chars", type=int, default=15, help="多行文本达到这个字数即截图")
    ap.add_argument("--hit-soft", type=int, default=8, help="配合卡片分的低字数门槛")
    ap.add_argument("--dedupe", type=int, default=6, help="phash 汉明距离小于此值视为同图")
    ap.add_argument("--srt", default=None, help="字幕文件：用字幕语义预测“这帧可能在讲图/表”")
    ap.add_argument("--detect-crop", default="0.06,0.80",
                    help="检测用 OCR 的纵向取带（去掉顶部水印与底部字幕区）；截图仍存整帧")
    ap.add_argument("--diag-threshold", type=float, default=0.50,
                    help="画面结构分（地图/示意图/表格）门槛：字少但结构强也算候选")
    ap.add_argument("--hires", default=None,
                    help="高清视频路径：检测仍在低清上做，成品按时间点从高清重抓并重跑 OCR")
    ap.add_argument("--remote-url", default=None,
                    help="B 站直链（yt-dlp -g 拿到的）：远端 seek 抓帧，不下整片")
    ap.add_argument("--remote-cookie", default=None, help="直链需要 cookie 时的副本路径")
    ap.add_argument("--cues", default=None,
                    help="llm_shots.json：口播里明确说“看这张图/这个表”的位置，在这些点做窗口取样")
    ap.add_argument("--cue-before", type=float, default=1.0)
    ap.add_argument("--cue-after", type=float, default=6.0)
    ap.add_argument("--max-per-cue", type=int, default=5)
    ap.add_argument("--no-detect", action="store_true",
                    help="跳过整片抽样，只处理 --cues 指定的窗口（重跑单条 cue 时用）")
    args = ap.parse_args()

    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR
    eng = RapidOCR()

    video = Path(args.video)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    jsonl = Path(args.json) if args.json else out / "shots.jsonl"
    audit = Path(args.audit_dir) if args.audit_dir else out
    audit.mkdir(parents=True, exist_ok=True)

    import av
    with av.open(str(video)) as cap:
        dur = float(cap.duration) / av.time_base if cap.duration else 0
    kept: list[dict] = []
    scanned = ocr_used = 0
    srt = load_srt(Path(args.srt)) if args.srt else []
    crop_top, crop_bot = [float(x) for x in args.detect_crop.split(",")]
    next_t = 0.0
    with av.open(str(video)) as cap:
        for fr in cap.decode(video=0):
            if args.no_detect:  # 只跑 cue 窗口：拿到第一帧就退出，不扫全片
                break
            if fr.time is None or fr.time + 1e-6 < next_t:
                continue
            next_t = fr.time + args.step
            fr_rgb = fr.to_ndarray(format="rgb24")
            ts = float(fr.time)
            scanned += 1
            small = np.asarray(Image.fromarray(fr_rgb).resize((320, 180), Image.BILINEAR))
            score = card_score(small)
            diag = diagram_score(small)
            ph = phash(small)
            ctx = sub_ctx(srt, ts)
            prior = ctx["prior"]
            # 只在“可能有用”的帧上跑 OCR：卡片分高 / 字幕在讲图或表 / 每 3 帧兜底
            need_ocr = (score >= args.card_threshold or prior >= 0.33 or scanned % 3 == 0)
            text, st, lay = "", {"n": 0, "spread": 0.0, "avg_len": 0.0}, 0.0
            if need_ocr:
                det = crop_region(fr_rgb, crop_top, crop_bot)  # 检测用中间带，避开字幕与角标
                text, st = ocr_stats(det, eng, keep=(0.0, 1.0))
                lay = layout_score(st)
                ocr_used += 1
            chars = len(text.replace("|", "").replace(" ", ""))
            # 强触发：字多且成段 / 超长 / 版面像地图（多短标签散开）
            strong = ((chars >= args.hit_chars and st["n"] >= 2) or chars >= 60
                      or (lay >= 0.55 and st["n"] >= 5))
            # 弱触发：字幕明确在讲图/表/价格/站点 —— 先记下，等高清帧 OCR 再确认
            weak = (prior >= 0.66) and (chars >= 4 or lay >= 0.30) and not strong
            if not (strong or weak):
                continue
            if strong:
                full_text, fst = ocr_stats(fr_rgb, eng)  # 整帧 OCR：卡片常压到底边
                fc = len(full_text.replace("|", "").replace(" ", ""))
                if fc > chars:
                    text, chars, st, lay = full_text, fc, fst, layout_score(fst)
                lines_n = text.count("|") + 1
            rec = {"t": round(ts, 2), "chars": chars, "score": score, "diag": diag,
                   "layout": lay, "boxes": st["n"], "prior": prior, "kw": ctx["kw"],
                   "confirm": not strong,
                   "sub_cur": ctx["cur"], "sub_before": ctx["before"], "sub_after": ctx["after"],
                   "kind": classify(text, chars), "phash": ph, "text": text,
                   "url": f"https://www.bilibili.com/video/{args.bvid}?t={int(ts)}" if args.bvid else ""}
            dup = next((k for k in kept if hamming(k["phash"], ph) <= args.dedupe
                        or (abs(k["t"] - ts) <= 90
                            and (hamming(k["phash"], ph) <= 14
                                 or text_similar(k.get("text", ""), text) >= 0.80))), None)
            if dup:
                if strong and (dup.get("confirm") or chars > dup["chars"]):
                    name = f"{int(ts):06d}.jpg"
                    Image.fromarray(fr_rgb).save(out / name, "JPEG", quality=88)
                    (out / dup["file"]).unlink(missing_ok=True)
                    dup.update({**rec, "file": name})
            else:
                name = f"{int(ts):06d}.jpg"
                Image.fromarray(fr_rgb).save(out / name, "JPEG", quality=88)
                kept.append({**rec, "file": name})

    kept.sort(key=lambda k: k["t"])
    for i, k in enumerate(kept, 1):  # 按时间顺序重编号，便于人看
        new = f"{i:04d}_{int(k['t']):06d}.jpg"
        if k["file"] != new:
            (out / k["file"]).rename(out / new)
            k["file"] = new

    # 二次抓帧：检测在低清上做（快），成品从高清源按时间点重抓 + 重跑 OCR（清）
    # 高清源有两种：本地文件（--hires）或 B 站直链（--remote-url），后者走 HTTP Range
    # 远端 seek，不下整片（实测 1080p 单帧 0.3–3 秒）。逐帧容错：单帧解码失败就保留低清帧。
    if kept and (args.remote_url or (args.hires and Path(args.hires).exists())):
        import av as _av
        regrab = failed = 0
        UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

        def _open():
            if not args.remote_url:
                return _av.open(str(args.hires))
            # 注意：给 CDN 带 Cookie 会被拒（HTTP 400），只发 UA + Referer；失败再试裸请求
            for hdrs in (f"User-Agent: {UA}\r\nReferer: https://www.bilibili.com/\r\n", None):
                try:
                    opts = {"timeout": "30000000"}
                    if hdrs:
                        opts["headers"] = hdrs
                    return _av.open(args.remote_url, options=opts)
                except Exception as exc:
                    print(f"[shots] 直链打开失败（{'带header' if hdrs else '裸请求'}）：{type(exc).__name__}",
                          file=sys.stderr)
            return None

        cap = _open()
        if cap is None:
            print("[shots] 远端抓帧不可用，保留低清帧", file=sys.stderr)
        else:
            for k in kept:
                fr = None
                for attempt in range(2):
                    try:
                        fr = _seek_frame(cap, k["t"])
                        break
                    except Exception as exc:
                        print(f"[shots] {k['t']:.0f}s 抓帧失败（{type(exc).__name__}），重开连接", file=sys.stderr)
                        try:
                            cap.close()
                        except Exception:
                            pass
                        cap = _open()
                        if cap is None:
                            break
                if fr is None:
                    failed += 1
                    continue
                rgb = fr.to_ndarray(format="rgb24")
                htext, hst = ocr_stats(rgb, eng)
                hchars = len(htext.replace("|", "").replace(" ", ""))
                hlay = layout_score(hst)
                if k.get("confirm"):  # 弱触发帧的高清确认：字够了或版面像图表才留
                    if not (hchars >= 8 or hlay >= 0.50):
                        k["drop"] = True
                        failed += 1
                        continue
                    k["confirm"] = False
                Image.fromarray(rgb).save(out / k["file"], "JPEG", quality=90)
                if hchars >= k["chars"]:
                    k.update({"chars": hchars, "text": htext, "boxes": hst["n"], "layout": hlay,
                              "kind": classify(htext, hchars)})
                k["hi_res"] = "remote" if args.remote_url else True
                k["frame_wh"] = [int(rgb.shape[1]), int(rgb.shape[0])]
                regrab += 1
            try:
                cap.close()
            except Exception:
                pass
            print(f"[shots] 二次抓帧 {regrab} 张（{'远端直链' if args.remote_url else '本地高清'}），"
                  f"失败 {failed} 帧（保留低清）")
    # 语义 cue 窗口：口播里明确提到“看这张图/这个表”的位置 → 窗口取样 → 切状态 → 每状态留一帧
    if args.cues and Path(args.cues).exists():
        cues = json.loads(Path(args.cues).read_text(encoding="utf-8"))
        UA2 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
        cap2 = None
        try:
            if args.remote_url:
                for hdrs in (f"User-Agent: {UA2}\r\nReferer: https://www.bilibili.com/\r\n", None):
                    try:
                        opts = {"timeout": "30000000"}
                        if hdrs:
                            opts["headers"] = hdrs
                        cap2 = av.open(args.remote_url, options=opts)
                        break
                    except Exception:
                        cap2 = None
            if cap2 is None:
                cap2 = av.open(str(video))
            added = dropped_live = 0
            dbg: list[dict] = []
            for ci, cue in enumerate(cues, 1):
                t = float(cue.get("t") or 0)
                if t <= 0:
                    continue
                for attempt in range(2):
                    try:
                        samples = sample_window(cap2, max(0.0, t - args.cue_before), t + args.cue_after, 0.5)
                        break
                    except Exception as exc:
                        print(f"[shots] cue {ci} 取样失败（{type(exc).__name__}），重开连接", file=sys.stderr)
                        try:
                            cap2.close()
                        except Exception:
                            pass
                        cap2 = None
                        if args.remote_url:
                            for hdrs in (f"User-Agent: {UA2}\r\nReferer: https://www.bilibili.com/\r\n", None):
                                try:
                                    opts = {"timeout": "30000000"}
                                    if hdrs:
                                        opts["headers"] = hdrs
                                    cap2 = av.open(args.remote_url, options=opts)
                                    break
                                except Exception:
                                    cap2 = None
                        if cap2 is None:
                            cap2 = av.open(str(video))
                        samples = []
                states = segment_states(samples)
                used = 0
                variant_kept = 0
                for si, st in enumerate(states, 1):
                    if used >= args.max_per_cue:
                        break
                    # 加注状态：每个 cue 只留 1 张，且要有可见幅度（d≥8），否则是同图噪声
                    if st["kind"] == "variant" and (variant_kept >= 1 or st["d"] < 8.0):
                        continue
                    frames = st["frames"]
                    rep_t, rep_rgb = (frames[len(frames) // 2] if st["static"] and len(frames) > 2 else frames[0])
                    text, stt = ocr_stats(rep_rgb, eng)
                    chars = len(text.replace("|", "").replace(" ", ""))
                    lay = layout_score(stt)
                    # 既不是静止画面、又没文字/版面 → 实拍镜头在动，丢
                    if not st["static"] and chars < 6 and lay < 0.40:
                        dropped_live += 1
                        continue
                    # 水印碎片/过渡帧：字太少且不像图表 → 丢
                    if chars < 8 and not (st["static"] and lay >= 0.50):
                        dropped_live += 1
                        continue
                    ph = phash(np.asarray(Image.fromarray(rep_rgb).resize((320, 180), Image.BILINEAR)))
                    # 同一 cue 内不同状态不要用“时间接近”去重（那会把 3 张不同的图并成 1 张），只比 phash
                    # variant（同图加注/箭头）：phash 与底图必然接近，不能按相似度去重，直接留
                    dup = None if st["kind"] == "variant" else find_dup(kept, rep_t, ph, text, chars, st["kind"])
                    dbg.append({"cue": ci, "state": si, "t": round(rep_t, 2), "d": st["d"],
                                "static": st["static"], "chars": chars, "layout": lay,
                                "action": "dup" if dup else "kept"})
                    rec = {"t": round(rep_t, 2), "chars": chars, "layout": lay, "boxes": stt["n"],
                           "kind": "cue-" + st["kind"], "state": si, "d": st["d"], "static": st["static"],
                           "cue_t": round(t, 2), "cue_line": cue.get("line"), "cue_expect": cue.get("expect"),
                           "cue_text": (cue.get("cue_full") or cue.get("cue") or "")[:60],
                           "phash": ph, "text": text, "hi_res": "remote" if args.remote_url else True,
                           "frame_wh": [int(rep_rgb.shape[1]), int(rep_rgb.shape[0])],
                           "url": f"https://www.bilibili.com/video/{args.bvid}?t={int(rep_t)}" if args.bvid else ""}
                    if dup:
                        if chars > dup.get("chars", 0):
                            name = f"cue{ci:02d}_s{si}_{int(rep_t):06d}.jpg"
                            Image.fromarray(rep_rgb).save(out / name, "JPEG", quality=90)
                            (out / dup["file"]).unlink(missing_ok=True)
                            dup.update({**rec, "file": name})
                            used += 1
                        continue
                    name = f"cue{ci:02d}_s{si}_{int(rep_t):06d}.jpg"
                    Image.fromarray(rep_rgb).save(out / name, "JPEG", quality=90)
                    kept.append({**rec, "file": name})
                    used += 1
                    added += 1
                    if st["kind"] == "variant":
                        variant_kept += 1
            print(f"[shots] cue 窗口：{len(cues)} 个点，新增 {added} 张，丢弃实拍/无信息状态 {dropped_live} 个")
            try:
                with (audit / "snap_debug.jsonl").open("w", encoding="utf-8") as f:
                    for d0 in dbg:
                        f.write(json.dumps(d0, ensure_ascii=False) + "\n")
                print(f"[shots] 分段调试 {len(dbg)} 条 → {audit / 'snap_debug.jsonl'}")
            except Exception as exc:
                print(f"[shots] 写 cue_debug 失败：{exc}", file=sys.stderr)
        finally:
            if cap2 is not None:
                try:
                    cap2.close()
                except Exception:
                    pass

    dropped = [k for k in kept if k.get("drop")]
    kept = [k for k in kept if not k.get("drop")]
    for k in dropped:  # 弱触发但高清也没确认的，连图一起删掉
        (out / k["file"]).unlink(missing_ok=True)
    # 重跑截图时保留同一帧已有的视觉解读（phash 一致才复用）
    old: dict[str, dict] = {}
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                r0 = json.loads(line)
            except Exception:
                continue
            if r0.get("file"):
                old[r0["file"]] = r0
    for k in kept:
        o = old.get(k["file"])
        if o and o.get("phash") == k.get("phash") and o.get("vision"):
            k["vision"] = o["vision"]
    with jsonl.open("w", encoding="utf-8") as f:
        for k in kept:
            f.write(json.dumps(k, ensure_ascii=False) + "\n")
    if kept:
        try:
            import shots_vision as SV
            SV.write_md(out, kept)
        except Exception:
            md = out / "shots.md"
            lines = ["# 截图索引", "",
                     "| # | 时间 | 类型 | 字数 | 版面分 | 字幕先验 | 上下文（字幕） | 文件 |",
                     "|---|---|---|---|---|---|---|---|"]
            for i, k in enumerate(kept, 1):
                mm, ss = divmod(int(k["t"]), 60)
                ctx = (k.get("sub_cur") or k.get("sub_before") or "").replace("|", "／")[:36]
                link = f"[{mm:02d}:{ss:02d}]({k['url']})" if k.get("url") else f"{mm:02d}:{ss:02d}"
                lines.append(f"| {i} | {link} | {k['kind']} | {k['chars']} | {k.get('layout', 0):.2f} | "
                             f"{k.get('prior', 0):.2f} | {ctx} | {k['file']} |")
            md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    kinds: dict[str, int] = {}
    for k in kept:
        kinds[k["kind"]] = kinds.get(k["kind"], 0) + 1
    if kept:  # 分辨率自检：源最高只有 480P 时先提醒，别等用户看图才发现糊
        sizes = sorted({tuple(k.get("frame_wh") or []) for k in kept if k.get("frame_wh")})
        w = max((x[0] for x in sizes if x), default=0)
        print(f"[shots] 成品分辨率：{', '.join(f'{x[0]}x{x[1]}' for x in sizes if x)}")
        if w and w < 1280:
            print(f"[shots] ⚠ 最宽只有 {w}px（<1280）：源大概率是 480P（B站未登录/cookie 过期）")
    print(f"[shots] 扫描 {scanned} 帧（OCR {ocr_used} 帧）→ 保留 {len(kept)} 张 {kinds} → {out} / {jsonl.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
