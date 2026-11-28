#!/usr/bin/env python3
"""hardsub.py — 从烧录字幕（hardsub）里提取一条独立转写，作为纠错证据源。

为什么值得做（实测）：创作者烧录的字幕是人写的，质量高于 ASR——
`二级景区` vs ASR `奥级景区`、`禾木` vs ASR `和睦`、`y 型` vs ASR `外形`。

设计要点（照 Video-Subtitle-OCR 的思路，不引入 paddle）：
1. **多帧投票锁定字幕带**：先均匀抽样，在若干条带里选"有字率高 + 文本稳定"的那条，
   静态水印/角标（同一文本长期不变）会被扣分排除。
2. **细条裁剪**：只用锁定的窄条送 OCR，背景运动不再频繁触发。
3. **帧指纹复用**：条带指纹没变就复用上次结果，OCR 次数大幅下降。
4. **多帧投票**：默认 step 0.7 + min_span 0.4，等价于同一句至少跨两帧才采纳
   （单帧多为过渡帧或串入的卡片字；`--min-votes` 可显式调高）。

用法：
    python3 tools/hardsub.py --video <本地视频或直链> --dir <视频产物目录> [--step 0.7] [--merge]

输出：
    <产物目录>/_audit/hardsub.jsonl / hardsub.srt
    --merge 时另外给出与 ASR 逐段对齐的结论：_audit/llm/hardsub_ops.json（可直接喂 correct_apply）
    以及覆盖率/采用率统计（写进 metadata.json 的 hardsub 字段）
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

CJK = re.compile(r"[\u4e00-\u9fff]")
CANDIDATE_STRIPS = [(0.86, 1.00), (0.82, 0.96), (0.72, 0.96)]
# 定位行之后宽用的窗口：字幕位置会随章节变（实测同一条视频里 78%、84%、88% 都出现过；
# 11 月那条有一整章带"最佳时间"信息卡，字幕被顶到更高处），
# 用窄带当裁剪窗口会把整章字幕切掉半行 → 这里统一放宽，靠 detect_lines 在里面找真实行
STRIP_WIDE = (0.66, 0.995)
PRICE_LIKE = re.compile(r"^[\d\s元/人公里小时分钟米.,:：%¥$-]+$")


def looks_like_card(part: str) -> bool:
    """只有"几乎全是数字/价格符号"的才当卡片文字剔掉。

    早先用关键词（元/门票/站/小时…）过滤，把正常字幕也误杀了：
    「半个小时就能把1万人带进沟里去」里就有"小时"。
    """
    cjk = len(CJK.findall(part))
    digits = sum(ch.isdigit() for ch in part)
    if "¥" in part or "￥" in part:
        return True
    if digits and digits / max(1, len(part)) > 0.4:
        return True
    return bool(PRICE_LIKE.match(part)) and cjk <= 2


try:     # 比较口径：中文数字与阿拉伯数字等价（"3次4次" vs "三四四次" 不算不一致）
    from num_norm import normalize as _num_norm
except Exception:      # num_norm 不在时退化为原逻辑
    def _num_norm(x):  # type: ignore
        return x


_LEAD_YI = re.compile(r"^[一幺]+(?=\S)")


def _drop_lead_yi(t: str) -> str:
    """去掉 OCR 在行首多认出的孤立「一」。

    实测成片：烧录块写「一所以我的年味就是年前数钱」「一一一发现挣的不如想的多郁闷」，
    而 ASR 是「所以我的年位…」——行首那个「一」是左端装饰/描边被 det 当成字的产物，
    不去掉会把相似度拉低到对齐失败（春节那条 24 段"无证据"多半是这个原因）。
    只删行首、且后面紧跟非空字符时才删；"一个人""一样"这类会误伤，所以只在
    **与 ASR 比较的口径**（norm）里删，不改动 OCR 原文与证据文件。
    """
    t = t or ""
    m = _LEAD_YI.match(t)
    if not m or len(t) - m.end() < 2:
        return t
    return t[m.end():]


def norm(t: str) -> str:
    return _num_norm(re.sub(r"[^\u4e00-\u9fffa-zA-Z0-9]", "", _drop_lead_yi(t or "")))


def _up(band, scale: float):
    """放大字幕条再送 OCR：实测 480p 下「梯→标/楼/桃」「景→骨」这类密集笔画会认错，
    2 倍双三次插值能修好大部分（720p 原图效果相当）。"""
    if scale and scale != 1.0:
        import cv2
        return cv2.resize(band, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return band



# ---------------------------------------------------------------- 字幕条：墨迹掩码 & 多行

def make_engine():
    """建 OCR 引擎，并把检测网络的缩放策略改成 max。

    rapidocr 默认 limit_type="min"、limit_side_len=736：对一条 1075×101 的字幕窄条，
    它会把**短边**撑到 736 → 相当于把图放大 7.3 倍（~7850×736）再跑检测，纯浪费。
    实测（80 秒片段 8 条字幕条）：563ms/张 → 124ms/张（快 4.5×），
    而且 OCR 文本更干净（默认配置常把左侧角标带进来，如 `omsT选择了慌不择路的避开`）。
    """
    import rapidocr_onnxruntime as ro
    eng = ro.RapidOCR()
    try:
        eng.text_det.limit_type = "max"
        eng.text_det.limit_side_len = 960
    except Exception:
        pass
    return eng


def ocr_lines(band, eng) -> list[dict]:
    """OCR 一条横带，返回 [{cy_rel, text, cjk}]，cy_rel 是文字框中心的相对纵坐标。"""
    from PIL import Image
    import tempfile
    img = Image.fromarray(band)
    tmp = Path(tempfile.gettempdir()) / f"hs_{os.getpid()}.jpg"
    img.save(tmp, "JPEG", quality=92)
    import time as _t
    _t0 = _t.time()
    try:
        res, _ = eng(str(tmp))
    finally:
        tmp.unlink(missing_ok=True)
        STATS["det"] += 1
        STATS["det_s"] += _t.time() - _t0
    h = band.shape[0]
    out = []
    for it in (res or []):
        if len(it) < 2 or not str(it[1]).strip():
            continue
        box, t = it[0], str(it[1]).strip()
        try:
            cy = sum(p[1] for p in box) / len(box)
            ys = [p[1] for p in box]
            hh = (max(ys) - min(ys)) / max(1, h)
        except Exception:
            cy, hh = h / 2, 0.1
        out.append({"cy_rel": cy / max(1, h), "h_rel": hh, "text": t, "cjk": len(CJK.findall(t))})
    return out


def pick_lines(items: list[dict], max_lines: int = 2) -> str:
    """取字幕行的文本。

    早先"只留最长一行"，双行字幕会丢第二行；现在按纵向聚类保留最多 2 行，
    并且只在**行距明显分离**时当成两行（避免把上方角标/位置标签并进来）。
    """
    rows_ = [x for x in items if x["cjk"] >= 1 and not looks_like_card(x["text"])]
    if not rows_:
        return ""
    # 一行内可能有多个文字框（OCR 会把一行切成几段）→ 先按中心纵坐标聚成"行"
    rows_.sort(key=lambda x: x["cy_rel"])
    lines: list[list[dict]] = []
    for it in rows_:
        # 同一行的文字框中心几乎重合 → 用固定小容差；用"行高比例"会把上一行的标签并进来
        # （实测「保山」(cy .42) 被并到字幕行(cy .59, h .44) 里，因为 0.6×0.44=0.26 > 0.17）
        tol = 0.07
        if lines and abs(it["cy_rel"] - lines[-1][-1]["cy_rel"]) <= tol:
            lines[-1].append(it)
        else:
            lines.append([it])
    lines.sort(key=lambda ls: -sum(x["cjk"] for x in ls))     # 中文字最多的当主行
    keep = [lines[0]]
    for ls in lines[1:]:
        if len(keep) >= max_lines:
            break
        a, b = keep[0], ls
        cy_a = sum(x["cy_rel"] for x in a) / len(a)
        cy_b = sum(x["cy_rel"] for x in b) / len(b)
        h_a = max(x.get("h_rel", 0.1) for x in a)
        h_b = max(x.get("h_rel", 0.1) for x in b)
        cjk_b = sum(x["cjk"] for x in b)
        # 真双行字幕：行距 ≈ 一行高；位置标签条（"大理|巍山|保山"）离得远、且短
        if abs(cy_a - cy_b) <= 1.6 * max(h_a, h_b) and cjk_b >= 3:
            keep.append(b)
    keep.sort(key=lambda ls: min(x["cy_rel"] for x in ls))
    return " ".join(" ".join(x["text"] for x in ls) for ls in keep).strip()


def ink_mask(band):
    """字幕墨迹掩码：Otsu 二值化后取"面积较小的那一侧"（字幕笔画永远只占少数像素）。"""
    import cv2
    g = cv2.cvtColor(band, cv2.COLOR_RGB2GRAY)
    _, m = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = (m > 128)
    dark = ~bright
    sel = bright if bright.mean() <= dark.mean() else dark
    return cv2.resize(sel.astype("uint8"), (192, 48), interpolation=cv2.INTER_AREA).astype("uint8")


def mask_diff(a, b) -> float:
    return float((a != b).mean())


def pick_strip(cap, eng, S, duration: float, n: int = 8, upscale: float = 1.0):
    """在候选条带里挑一个：有字率高、**相邻帧文本稳定**、不是静态水印。

    采样改成一段**连续的 20 秒**（在视频 35% 处），而不是均匀撒在全片：
    均匀采样时每条字幕都不一样，"稳定度"永远是 0，这条指标就废了；
    连续窗口里同一句字幕会连着出现 2–4 帧，稳定度才真的有区分度。
    """
    start = duration * 0.35
    times = [start + i * (20.0 / max(1, n - 1)) for i in range(n)]
    times = [t for t in times if t < duration - 1]
    frames = []
    for t in times:
        fr = S._seek_frame(cap, t)
        if fr is None:
            continue
        frames.append((t, fr.to_ndarray(format="rgb24")))
    best, best_score, report = None, -1e9, []
    # 只把 best 当作"画面里有没有稳定成句的文字"的判断依据；
    # 真正 OCR 用的窗口统一放宽到 STRIP_WIDE，避免字幕位置略高时被窄带切掉
    # （实测春节那条 10:15–16:42 有 386 秒整段漏掉：字幕中心在 84% 高度，而选的带是 0.86–1.00）
    for top, bot in CANDIDATE_STRIPS:
        texts = []
        for t, rgb in frames:
            h = rgb.shape[0]
            band = _up(rgb[int(h * top):int(h * bot), :, :], upscale)
            txt, _ = S.ocr_stats(band, eng)
            texts.append(norm(txt))
        non_empty = [x for x in texts if len(x) >= 2]
        text_rate = len(non_empty) / max(1, len(texts))
        if not non_empty:
            report.append((top, bot, 0.0, 0.0, 0.0, "无字"))
            continue
        med = sorted(len(x) for x in non_empty)[len(non_empty) // 2]
        # 静态水印惩罚：某一文本占了绝大多数
        from collections import Counter
        top_txt, top_n = Counter(non_empty).most_common(1)[0]
        watermark = top_n / len(non_empty)
        stability = sum(1 for i in range(1, len(texts))
                        if texts[i] and texts[i - 1]
                        and difflib.SequenceMatcher(None, texts[i], texts[i - 1]).ratio() >= 0.8) / max(1, len(texts) - 1)
        # 经验：窄条"有字率高"但常把字幕切掉半行，所以完整度（中位字数）权重要给足
        score = 0.35 * text_rate + 0.40 * stability + 0.25 * min(1.0, med / 12) - (0.5 if watermark > 0.6 else 0.0)
        report.append((top, bot, round(text_rate, 2), round(stability, 2), round(watermark, 2), f"中位字数 {med}"))
        if score > best_score:
            best, best_score = (top, bot), score
    return best, report



# ---------------------------------------------------------------- 快速通道：定位行 + 仅识别(rec)

def probe_hardsub(path: str, eng, S, log, upscale: float = 0.0) -> tuple[bool, str]:
    """用**已有的低清文件**（480p/720p）判断画面里有没有烧录字幕。

    为什么要这一步：没有烧录字幕的视频，720p 那一趟下载 + 全片 OCR 全是白跑
    （十几 MB～上百 MB 下载 + 几分钟 CPU）。低清探测只要 24 次 OCR、约 15 秒。
    低清 OCR 认字不准，但"这一条横带有稳定成句的文字"这个判断足够可靠。
    """
    import av
    hdrs = ("User-Agent: Mozilla/5.0 Chrome/131.0.0.0\r\nReferer: https://www.bilibili.com/\r\n"
            if path.startswith("http") else None)
    cap = av.open(path, options={"headers": hdrs} if hdrs else None)
    try:
        dur = float(cap.duration or 0) / 1e6 if cap.duration else 0.0
        if not dur:
            return True, "时长未知，直接按有字幕处理"
        if not upscale:
            try:
                h0 = cap.streams.video[0].codec_context.height
            except Exception:
                h0 = 480
            upscale = 2.0 if h0 <= 540 else 1.0
        best, report = pick_strip(cap, eng, S, dur, upscale=upscale)
    finally:
        cap.close()
    if not best:
        return False, "低清探测：一条候选条带都没有文字"
    row = next((r for r in report if (r[0], r[1]) == tuple(best)), None)
    text_rate = float(row[2]) if row else 0.0
    med = 0
    if row and "中位字数" in str(row[5]):
        try:
            med = int(str(row[5]).split()[-1])
        except Exception:
            med = 0
    ok = text_rate >= 0.5 and med >= 4
    return ok, f"低清探测：条带 {best[0]:.2f}-{best[1]:.2f}，有字率 {text_rate:.0%}，中位字数 {med}"


def rec_only(img, eng) -> tuple[str, float]:
    """只跑识别(rec)，跳过检测(det)：实测 32ms vs 395–563ms（快 12–17 倍）。

    前提是知道字幕行的纵向范围（烧录字幕位置是固定的，取一次就行）。
    """
    from PIL import Image
    import tempfile
    tmp = Path(tempfile.gettempdir()) / f"hsr_{os.getpid()}.jpg"
    Image.fromarray(img).save(tmp, "JPEG", quality=92)
    import time as _t
    _t0 = _t.time()
    try:
        res, _ = eng(str(tmp), use_det=False, use_cls=False, use_rec=True)
    finally:
        tmp.unlink(missing_ok=True)
        STATS["rec"] += 1
        STATS["rec_s"] += _t.time() - _t0
    out, score = "", 0.0
    for it in (res or []):
        if len(it) >= 2 and str(it[0]).strip():
            out += str(it[0]).strip()
            score = max(score, float(it[1]) if len(it) > 1 else 0.0)
    return out, score


def detect_lines(cap, eng, S, strip, duration: float, n: int = 8, upscale: float = 1.0) -> list[dict]:
    """用完整 det+rec 采样若干帧，定位烧录字幕行的纵向范围（条带内相对坐标）。

    烧录字幕的位置在一整条视频里是固定的（偶尔有两行），所以定位一次即可，
    之后逐帧只做 rec-only，速度差十几倍。
    """
    top, bot = strip
    boxes: list[tuple[float, float]] = []
    for i in range(n):
        t = duration * (0.25 + 0.5 * i / max(1, n - 1))
        fr = S._seek_frame(cap, t)
        if fr is None:
            continue
        rgb = fr.to_ndarray(format="rgb24")
        h, w = rgb.shape[:2]
        band = rgb[int(h * top):int(h * bot), int(w * 0.08):int(w * 0.92), :]
        bh = band.shape[0]
        items = ocr_lines(_up(band, upscale), eng)
        main = sorted(items, key=lambda x: -x["cjk"])[:2]
        for it in main:
            if it["cjk"] >= 3:
                boxes.append((it["cy_rel"], it.get("h_rel", 0.12)))
    if not boxes:
        return []
    # 按 cy 聚类（1 或 2 行），每行的纵向范围 = cy ± 0.6*行高（略放宽，避免切字）
    boxes.sort()
    groups: list[list[tuple[float, float]]] = []
    for cy, hh in boxes:
        if groups and abs(cy - groups[-1][-1][0]) <= 0.15:
            groups[-1].append((cy, hh))
        else:
            groups.append([(cy, hh)])
    # 字幕在画面里是最靠下的那一路文字；花字/地点标签通常压在它上面。
    # 所以先按 cy 从下往上取：先要最下面那一簇，再附带紧邻它的上一簇（双行字幕）。
    groups.sort(key=lambda g: -(sum(x[0] for x in g) / len(g)))
    picked = groups[:1]
    if len(groups) > 1:
        cy0 = sum(x[0] for x in picked[0]) / len(picked[0])
        cy1 = sum(x[0] for x in groups[1]) / len(groups[1])
        h1 = sum(x[1] for x in groups[1]) / len(groups[1])
        if abs(cy0 - cy1) <= 0.14 + h1:          # 紧挨着的第二行
            picked.append(groups[1])
    lines = []
    for g in picked:
        cy = sum(x[0] for x in g) / len(g)
        hh = sum(x[1] for x in g) / len(g)
        y0 = max(0.0, cy - 0.75 * hh)
        y1 = min(1.0, cy + 0.75 * hh)
        lines.append({"y0": round(y0, 3), "y1": round(y1, 3), "votes": len(g), "cy": round(cy, 3)})
    lines.sort(key=lambda x: x["y0"])
    return lines


_FALLBACK_BUDGET = {"left": 45}
STATS = {"rec": 0, "rec_s": 0.0, "det": 0, "det_s": 0.0}     # 整条视频允许回退 det 的总次数（超了就不再回退）


def ocr_fast(band, eng, lines: list[dict], upscale: float = 1.0) -> tuple[str, bool]:
    """按定位好的行做 rec-only；只在"确实有字但认得虚"时回退完整 det+rec。

    返回 (文本, 是否回退)。

    ⚠ 别在"rec 没认出任何字"时回退：画面上没有字幕、或条带里只有角标/水印时，
    rec 返回空、置信 0，会触发 det+rec（560ms/帧），把整条视频拖到 1 倍实时以上。
    实测新疆路书 713 秒视频跑了 13 分钟还没完，就是这个原因。
    """
    bh = band.shape[0]
    texts, low = [], False
    for ln in lines:
        y0, y1 = int(bh * ln["y0"]), int(bh * ln["y1"])
        if y1 - y0 < 8:
            continue
        sub = band[max(0, y0):min(bh, y1), :, :]
        crop = _up(sub, upscale)
        t, sc = rec_only(crop, eng)
        if t:
            texts.append(t)
            if sc < 0.80:
                low = True
        elif float(ink_mask(sub).mean()) >= 0.12 and _FALLBACK_BUDGET["left"] > 0:
            _FALLBACK_BUDGET["left"] -= 1
            low = True
    if low or not texts:
        return pick_lines(ocr_lines(_up(band, upscale), eng), 2), low
    return " ".join(texts), False


def extract(cap, eng, S, strip, step: float, log, phash_tol: int = 10, upscale: float = 1.0,
            mae_tol: float = 2.0, mask_tol: float = 0.02, lines: list[dict] | None = None,
            layout_check: int = 20, duration: float = 0.0) -> list[dict]:
    top, bot = strip
    cap.seek(0)          # 关键：pick_strip 已经把游标 seek 到片尾，必须回到片头
    samples, last_m, next_t, n_ocr, mis, n_fallback = [], None, 0.0, 0, 0, 0
    import time as _t0
    _t_start = _t0.time()
    for fr in cap.decode(video=0):
        if fr.time is None or fr.time < next_t:
            continue
        next_t = fr.time + step
        rgb = fr.to_ndarray(format="rgb24")
        h, w = rgb.shape[:2]
        band = rgb[int(h * top):int(h * bot), int(w * 0.08):int(w * 0.92), :]
        # 判"这条字幕还没换"：用**墨迹掩码**差异（Otsu 二值化取少数侧，缩到 192×48 比像素差异）。
        # 踩过两个坑：32×32 pHash 对文字几乎不敏感（换句汉明 0–1，会冻成一句）；
        # 灰度 MAE 被背景运动干扰（同句淡入到 9、换句才 8，分不开）。
        # 掩码实测：同句 0.003–0.006，换句 0.084；阈值 0.02（宁可多 OCR 一次，不能漏句）。
        roi = band
        if lines:
            y0 = int(band.shape[0] * min(l["y0"] for l in lines))
            y1 = int(band.shape[0] * max(l["y1"] for l in lines))
            if y1 - y0 >= 8:
                roi = band[y0:y1, :, :]
        m = ink_mask(roi)
        ink = float(m.mean())
        if ink < 0.02:
            # 掩码墨迹占比极小 → 这一帧根本没有字幕，不用 OCR（省掉 40% 的空转）
            samples.append((round(fr.time, 2), ""))
            last_m = None
            continue
        if last_m is not None and mask_diff(m, last_m) < mask_tol:
            if samples:
                samples.append((round(fr.time, 2), samples[-1][1]))
            continue
        last_m = m
        if lines:                                    # 快速通道：只认字幕行，跳过 det
            text, fb = ocr_fast(band, eng, lines, upscale)
            n_fallback += fb
            # 周期性用完整 det 复核：字幕变宽/变两行/位置漂移时，靠这一步发现并重新定位，
            # **不靠把裁剪窗口收窄**（收窄会把宽字幕切掉）
            if layout_check and n_ocr % layout_check == 0:
                det_text = pick_lines(ocr_lines(_up(band, upscale), eng), 2)
                n_ocr += 1
                if det_text and text and difflib.SequenceMatcher(None, det_text, text).ratio() < 0.75:
                    mis += 1
                    text = det_text                  # 这一帧以检测结果为准
                    if mis >= 2 and duration:
                        new_lines = detect_lines(cap, eng, S, strip, duration, upscale=upscale)
                        if new_lines:
                            lines = new_lines
                            log(f"    布局变化：重新定位字幕行 "
                                + " / ".join(f"{l['y0']:.2f}-{l['y1']:.2f}" for l in lines))
                            mis = 0
                else:
                    mis = max(0, mis - 1)
        else:
            text = pick_lines(ocr_lines(_up(band, upscale), eng), 2)
        n_ocr += 1
        samples.append((round(fr.time, 2), norm(text)))
        if n_ocr % 60 == 0:
            log(f"    ...{fr.time:6.0f}s OCR {n_ocr}")
    log(f"  条带 {top:.2f}-{bot:.2f}，OCR {n_ocr} 次（回退 det {n_fallback} 次），"
        f"耗时 {_t0.time() - _t_start:.0f}s；"
        f"rec {STATS['rec']} 次/{STATS['rec_s']:.0f}s，det {STATS['det']} 次/{STATS['det_s']:.0f}s")
    return samples


def build_blocks(samples, min_votes: int = 1, min_span: float = 0.4, step: float = 0.5) -> list[dict]:
    """把逐帧 OCR 结果合并成字幕块。

    关键：**按相似度合并**，不是按字面相等。同一句字幕在淡入淡出/压缩噪声下每帧都会差一两个字，
    按字面相等合并会把一句话碎成好几个 0.5 秒的块（实测覆盖率被压到 18%）。
    同时容忍空帧：字幕还在、但这一帧 OCR 没认出来时，块继续往后延。
    """
    blocks: list[dict] = []
    for t, txt in samples:
        if len(txt) < 2:
            if blocks and t - blocks[-1]["end"] <= step * 2 + 0.1:
                blocks[-1]["end"] = t                     # 空帧不算断句
            continue
        if blocks:
            prev = blocks[-1]
            sim = difflib.SequenceMatcher(None, prev["text"], txt).ratio()
            if sim >= 0.6 and t - prev["end"] <= max(3.0, step * 4):
                prev["end"] = t
                prev["votes"] += 1
                if len(CJK.findall(txt)) > len(CJK.findall(prev["text"])):
                    prev["text"] = txt                     # 留信息量最全的那一版
                continue
        blocks.append({"start": t, "end": t, "text": txt, "votes": 1})
    return [b for b in blocks if b["votes"] >= min_votes and (b["end"] - b["start"]) >= min_span] or \
           [b for b in blocks if (b["end"] - b["start"]) >= min_span]


def strip_watermark(blocks: list[dict]) -> str | None:
    """块首常见的前缀字符（台标/水印被带进条带）→ 去掉，并返回被去掉的字。"""
    from collections import Counter
    heads = Counter(b["text"][0] if b["text"] else "" for b in blocks)
    if not heads:
        return None
    ch, n = heads.most_common(1)[0]
    if n >= max(3, len(blocks) * 0.4):
        for b in blocks:
            if b["text"].startswith(ch):
                b["text"] = b["text"][1:]
        return ch
    return None


def align_to_rows(rows: list[dict], blocks: list[dict], allow_replace: bool = False) -> tuple[list[dict], dict]:
    """以 ASR 段为骨架，把烧录字幕逐段贴上去（时间轴不动），返回 ops 与统计。"""
    ops, stats = [], {"rows": len(rows), "covered": 0, "replace": 0, "review": 0, "keep": 0}
    sims: list[float] = []
    for idx, r in enumerate(rows, 1):
        hit = [b for b in blocks if b["start"] < r["end"] and b["end"] > r["start"] - 0.5]
        if not hit:
            stats["keep"] += 1
            continue
        stats["covered"] += 1
        dur = max(0.5, r["end"] - r["start"])
        cov = sum(max(0.0, min(b["end"], r["end"]) - max(b["start"], r["start"])) for b in hit) / dur
        hs = "".join(b["text"] for b in sorted(hit, key=lambda x: x["start"]))
        a, b = norm(hs), norm(r["text"])
        if not a or not b:
            stats["keep"] += 1
            continue
        sim = difflib.SequenceMatcher(None, a, b).ratio()
        sims.append(sim)
        # 覆盖不足（烧录缺句/串行）时不要整行替换，否则会把 ASR 里对的部分也冲掉
        if cov < 0.6:
            stats["review"] += 1
            ops.append({"op": "review-row", "line": idx, "t": round(r["start"], 2),
                        "old": r["text"], "new": hs, "level": "M", "valid": False,
                        "evidence": f"hardsub 覆盖 {cov:.0%}，不足以整行替换"})
            continue
        if sim >= 0.5 and 0.4 <= len(a) / max(1, len(b)) <= 2.5 and not allow_replace:
            # 默认：即便覆盖够，也不整行替换（烧录块常只是行的一部分，换掉会丢内容），只记录供参考
            stats["review"] += 1
            ops.append({"op": "review-row", "line": idx, "t": round(r["start"], 2),
                        "old": r["text"], "new": hs, "level": "M", "valid": False,
                        "evidence": f"hardsub 覆盖 {cov:.0%} 相似 {sim:.2f}（整行替换需 --allow-row-replace）"})
            continue
        if sim >= 0.5 and 0.4 <= len(a) / max(1, len(b)) <= 2.5:
            stats["replace"] += 1
            if a != b:
                ops.append({"op": "replace-row", "line": idx, "t": round(r["start"], 2),
                            "old": r["text"], "new": hs, "level": "H", "valid": True,
                            "evidence": f"hardsub {sim:.2f}"})
        elif sim >= 0.3:
            stats["review"] += 1
            ops.append({"op": "review-row", "line": idx, "t": round(r["start"], 2),
                        "old": r["text"], "new": hs, "level": "M", "valid": False,
                        "evidence": f"hardsub 相似度低 {sim:.2f}，需人工"})
        else:
            stats["keep"] += 1
    if sims:
        sims.sort()
        stats["sim_median"] = round(sims[len(sims) // 2], 3)
    return ops, stats


def pysets(ch: str) -> set[str]:
    try:
        from pypinyin import Style, pinyin
        return set(pinyin(ch, style=Style.NORMAL, heteronym=True)[0])
    except Exception:
        return set()


# 单字替换白名单：只有"用法/词性类"的同音错字才允许由烧录字幕改写，
# 专名里的单字一律不动（OCR 对专名的单字误认无法与真实写法区分）
SAFE_SINGLE = {
    "他它", "它他", "他她", "她他", "的得", "得的", "的地", "地的", "在再", "再在",
    "做坐", "坐做", "像向", "向像", "郊交", "交郊", "警景", "景警", "派拍", "拍派",
    "遍片", "片遍", "账帐", "帐账", "份分", "分份", "另令", "令另", "以已", "已以",
    "成城", "城成", "带戴", "戴带", "留学", "学留", "需须", "须需", "做作", "作做",
}


def cue_ops(rows: list[dict], blocks: list[dict]) -> tuple[list[dict], dict]:
    """逐条烧录字幕 vs 它所在的那一段 ASR：只取"同音字替换"的差异做候选。

    为什么不整行替换：ASR 段是 10–20 秒的合并句，烧录字幕是 2 秒一条，
    整行替换会把 ASR 里本来正确的部分也冲掉（实测可替换只剩 1 段，其它全是错位）。
    """
    ops, stats = [], {"cues": len(blocks), "matched": 0, "ops": 0, "skipped_latin": 0}
    corpus = "".join(b["text"] for b in blocks)
    qs: list[float] = []
    for b in blocks:
        mid = (b["start"] + b["end"]) / 2
        row = next((r for r in rows if r["start"] - 1 <= mid <= r["end"] + 1), None)
        if row is None:
            continue
        stats["matched"] += 1
        a, c = row["text"], b["text"]
        sm = difflib.SequenceMatcher(None, a, c, autojunk=False)
        cn = norm(c)
        q = 1.0
        if len(cn) >= 2:      # 质量信号：这条烧录字幕有多少字能在 ASR 段里原样找到
            q = sum(blk.size for blk in sm.get_matching_blocks()) / len(cn)
            qs.append(q)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag != "replace":
                continue
            old, new = a[i1:i2], c[j1:j2]
            if not (1 <= len(old) == len(new) <= 6):
                continue
            if any(ch.isascii() and ch.isalpha() for ch in old + new):
                stats["skipped_latin"] += 1
                continue
            if not all(pysets(x) & pysets(y) for x, y in zip(old, new)) or old == new:
                continue
            # 逐条质量闸：这条烧录字幕和所在 ASR 段只对上不到 55% 时，OCR 本身很可能串了角标/糊字，
            # 它的"候选"会把垃圾灌进字幕（实测伊犁 垃圾→辣鸡、伊宁→一宁 就是这么来的）
            if q < 0.55:
                stats["skipped_lowq"] = stats.get("skipped_lowq", 0) + 1
                continue
            # 单字替换闸：烧录 OCR 对单字的误认是系统性的（同一字反复认错），
            # 「在烧录里出现 ≥2 次」根本挡不住：实测把 可鲁克湖→可鲁可湖、夏塔→下塔、
            # 那拉提→挪拉提、洪洞→红桐 都改坏过。所以单字只放行"安全同音对"白名单。
            if len(old) == 1:
                if not (old + new) in SAFE_SINGLE and not (new + old) in SAFE_SINGLE:
                    stats["skipped_unsafe1"] = stats.get("skipped_unsafe1", 0) + 1
                    continue
            ops.append({"op": "replace-row-span", "line": rows.index(row) + 1, "t": round(row["start"], 2),
                        "old": old, "new": new, "level": "H", "valid": True,
                        "evidence": f"hardsub@{int(b['start'])}s「{b['text'][:18]}」"})
    # 去重（同一 old→new 只留一条，交给一致性清扫铺开）
    seen, uniq = set(), []
    for o in ops:
        k = (o["old"], o["new"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(o)
    stats["ops"] = len(uniq)
    if qs:
        qs.sort()
        stats["cue_match_median"] = round(qs[len(qs) // 2], 3)
        stats["cue_match_mean"] = round(sum(qs) / len(qs), 3)
    return uniq, stats


def download_media(video: str, res: int, log) -> str:
    """把 ≤res p 的视频下载到临时目录（顺序 GET，可续传，比流式 seek 稳）。

    为什么下载而不是流式：条带检测/重跑都要反复跳时间点，流式每次 seek 都是一次 Range 请求；
    本地文件 seek 是微秒级，且重跑不重复拉流。720p 一条 20 分钟视频约 60–120 MB / 10–20 秒。
    """
    import subprocess
    import tempfile
    bv = video
    if "bilibili.com" in video:
        mm = re.search(r"(BV[0-9A-Za-z]{10})", video)
        bv = mm.group(1) if mm else video
    url = bv if bv.startswith("http") else f"https://www.bilibili.com/video/{bv}/"
    tmp = Path(tempfile.mkdtemp(prefix="hs_"))
    ck = Path.home() / ".cookies" / "bilibili.txt"
    out = tmp / "v.%(ext)s"
    cmd = [sys.executable, "-m", "yt_dlp", "-f",
           f"bv*[height<={res}][ext=mp4]/bv*[height<={res}]/b", "-o", str(out), url]
    if ck.exists():
        cmd[3:3] = ["--cookies", str(ck)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    files = sorted(tmp.glob("v.*"))
    if not files:
        log(f"  ✗ 下载失败：{(r.stderr or '')[-300:]}")
        return ""
    log(f"  已下载 ≤{res}p：{files[0].name} {files[0].stat().st_size/1e6:.0f} MB → {tmp}")
    return str(files[0])


def resolve_stream(video: str, res: int, log) -> str:
    """把 B 站链接/BV 号解析成直链（默认 720p）：不落盘，PyAV 用 HTTP Range 直接 seek 读。

    为什么用 720p：实测 480p 会把「梯队」认成「标队/楼队/桃队」，而"第几梯队"是这些视频的关键术语；
    720p 原图就够，不用再放大。1080p 没有额外收益，反而多串入车牌/角标/卡片标题。
    """
    if video.startswith("http") and ("bilivideo" in video or video.endswith(".mp4") or ".m4s" in video):
        return video
    bv = video
    if "bilibili.com" in video:
        mm = re.search(r"(BV[0-9A-Za-z]{10})", video)
        bv = mm.group(1) if mm else video
    url = bv if bv.startswith("http") else f"https://www.bilibili.com/video/{bv}/"
    ck = Path.home() / ".cookies" / "bilibili.txt"
    cmd = [sys.executable, "-m", "yt_dlp", "-f",
           f"bv*[height<={res}][ext=mp4]/bv*[height<={res}]/b", "-g", url]
    if ck.exists():
        cmd[3:3] = ["--cookies", str(ck)]
    import subprocess
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    line = next((l.strip() for l in r.stdout.splitlines() if l.strip().startswith("http")), "")
    if not line:
        log(f"  ✗ 解析直链失败：{r.stderr.strip()[-300:]}")
        return video
    log(f"  已解析 ≤{res}p 直链（{url.rstrip('/').split('/')[-1]}）")
    return line



# ---------------------------------------------------------------- 证据完整性 & 缺口回补

def refine_rows(cap, eng, S, strip, weak: list[dict], log, step: float = 1.0, pad: float = 0.5,
                max_rows: int = 8, upscale: float = 1.5,
                budget_s: float = 90.0) -> list[tuple[list[dict], list[dict]]]:
    """二次识别：对"证据弱"的段用更强的配置重认一遍。

    弱证据的成因通常是掉字/近音（`白竹→白族`、`骨维费→古维费`）。重认用三招：
    裁剪上下各放宽 0.02（防切掉冒头笔画）、2 倍放大、走完整 det+rec（而不是 rec-only）。
    返回 [(该段时间窗, 新块列表)]，由调用方按窗口替换旧块。
    """
    import time as _time
    t_start = _time.time()
    top, bot = strip
    out: list[tuple[list[dict], list[dict]]] = []
    for g in weak[:max_rows]:
        if _time.time() - t_start > budget_s:
            log(f"  二次识别：达到时间预算 {budget_s:.0f}s，停止（还差 {len(weak) - len(out)} 段）")
            break
        t0, t_end = max(0.0, g["start"] - pad), g["end"] + pad
        try:
            cap.seek(int(t0 * 1e6))
        except Exception:
            pass
        samples, next_t = [], t0
        for fr in cap.decode(video=0):
            if fr.time is None:
                continue
            if fr.time > t_end:
                break
            if fr.time < next_t:
                continue
            next_t = fr.time + step
            rgb = fr.to_ndarray(format="rgb24")
            h, w = rgb.shape[:2]
            y0 = int(h * max(0.0, top - 0.02))
            y1 = int(h * min(1.0, bot + 0.02))
            band = rgb[y0:y1, int(w * 0.08):int(w * 0.92), :]
            text = pick_lines(ocr_lines(_up(band, upscale), eng), 2)
            samples.append((round(fr.time, 2), norm(text)))
        nb = [b for b in build_blocks(samples, 1, 0.2, step) if b["text"]]
        if nb:
            out.append(({"start": t0, "end": t_end}, nb))
    if out:
        log(f"  二次识别：{len(out)} 段重认（det+rec + {upscale}× 放大）")
    return out


def replace_window(blocks: list[dict], win: dict, newb: list[dict]) -> list[dict]:
    """用重认结果替换窗口内的旧块。"""
    keep = [b for b in blocks if b["end"] <= win["start"] + 0.05 or b["start"] >= win["end"] - 0.05]
    return sorted(keep + list(newb), key=lambda x: x["start"])


def audit_rows(rows: list[dict], blocks: list[dict]) -> tuple[list[dict], dict]:
    """以 ASR 段为单位算"这句有没有烧录证据"。

    为什么不看"块时长 ÷ 视频时长"：字幕本来就有间隙（实测 56–60% 是正常值），
    那个指标既掩盖冻结段、也冤枉正常的视频。真正的缺陷是"某句话没有证据"。
    """
    ev = []
    for i, r in enumerate(rows, 1):
        hit = [b for b in blocks if b["start"] < r["end"] and b["end"] > r["start"] - 0.5]
        hs = "".join(b["text"] for b in sorted(hit, key=lambda x: x["start"]))
        dur = max(0.5, r["end"] - r["start"])
        cov = sum(max(0.0, min(b["end"], r["end"]) - max(b["start"], r["start"])) for b in hit) / dur
        # 一致率按 cue 级平均：ASR 段常是 15 秒长句，用整串 ratio 会系统性低估
        # （实测「古维费」整段 0.28，但每条烧录字幕其实都对得上）
        a = norm(r["text"])
        per = []
        for b_ in hit:
            c = norm(b_["text"])
            if len(c) >= 2 and a:
                sm = difflib.SequenceMatcher(None, a, c, autojunk=False)
                per.append(sum(x.size for x in sm.get_matching_blocks()) / len(c))
        match = (sum(per) / len(per)) if per else 0.0
        ev.append({"line": i, "start": r["start"], "end": r["end"], "cov": round(cov, 2),
                   "match": round(match, 2), "hs": hs, "asr": r["text"]})
    has = [x for x in ev if x["cov"] >= 0.25 and x["match"] >= 0.35]
    gaps = [x for x in ev if x["cov"] < 0.2]
    stats = {"rows": len(ev), "rows_with_evidence": len(has),
             "hit_rate": round(len(has) / max(1, len(ev)), 3),
             "gap_rows": len(gaps),
             "weak_rows": len([x for x in ev if 0.2 <= x["cov"] < 0.5 or (x["cov"] >= 0.2 and x["match"] < 0.35)])}
    return ev, stats


def recapture(cap, eng, S, strip, gaps: list[dict], log, step: float = 0.4, pad: float = 2.0,
              max_rows: int = 15, mask_tol: float = 0.02, upscale: float = 1.0,
              lines: list[dict] | None = None) -> list[dict]:
    """对"没有证据"的 ASR 段加密重抓（每段只 seek 一次，然后顺序解码）。

    别用 `_seek_frame` 逐帧跳：每个缺口段 15 秒 / 0.25 步长 = 60 次 seek，
    40 段就是 2400 次 seek → 实测多花 15 分钟（视频只有 15 分钟）。
    """
    top, bot = strip
    samples: list[tuple[float, str]] = []
    for g in gaps[:max_rows]:
        n_fb = 0
        t0 = max(0.0, g["start"] - pad)
        t_end = g["end"] + pad
        try:
            cap.seek(int(t0 * 1e6))
        except Exception:
            pass
        next_t, last_m = t0, None
        n_row = 0
        for fr in cap.decode(video=0):
            if fr.time is None:
                continue
            if fr.time > t_end:
                break
            if fr.time < next_t:
                continue
            next_t = fr.time + step
            rgb = fr.to_ndarray(format="rgb24")
            h, w = rgb.shape[:2]
            band = rgb[int(h * top):int(h * bot), int(w * 0.08):int(w * 0.92), :]
            roi = band
            if lines:
                y0 = int(band.shape[0] * min(l["y0"] for l in lines))
                y1 = int(band.shape[0] * max(l["y1"] for l in lines))
                if y1 - y0 >= 8:
                    roi = band[y0:y1, :, :]
            m = ink_mask(roi)
            if last_m is not None and mask_diff(m, last_m) < mask_tol:
                if samples:
                    samples.append((round(fr.time, 2), samples[-1][1]))
                continue
            last_m = m
            text, fb = ocr_fast(band, eng, lines, upscale)
            n_fb += fb
            if not lines:
                # 还没定位到字幕行时，用完整 det 复核一次，取最长两行
                picked = pick_lines(ocr_lines(_up(band, upscale), eng), 2)
                if picked:
                    text = "".join(l["text"] for l in picked)
            n_row += 1
            samples.append((round(fr.time, 2), norm(text)))
        if n_row:
            log(f"    缺口 {int(g['start']) // 60:02d}:{int(g['start']) % 60:02d} 回补 OCR {n_row} 帧"
                f"（det 回退 {n_fb}）")
    if samples:
        log(f"  缺口回补：{min(len(gaps), max_rows)} 段 → {len(samples)} 帧（其中非空 "
            f"{sum(1 for _, t in samples if t)}）")
    return samples


def merge_blocks(base: list[dict], extra: list[dict]) -> list[dict]:
    """把回补块并进原块：时间重叠时保留中文更多的那条。"""
    allb = sorted(base + extra, key=lambda x: (x["start"], -(x["end"] - x["start"])))
    out: list[dict] = []
    for b in allb:
        if out and b["start"] < out[-1]["end"] - 0.2:
            if len(CJK.findall(b["text"])) > len(CJK.findall(out[-1]["text"])):
                out[-1] = {**b, "start": min(b["start"], out[-1]["start"]),
                           "end": max(b["end"], out[-1]["end"])}
            else:
                out[-1]["end"] = max(out[-1]["end"], b["end"])
            continue
        out.append(dict(b))
    return out


def write_evidence(vdir: Path, ev: list[dict], stats: dict, log) -> None:
    p = vdir / "_audit" / "evidence.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    gap = [x for x in ev if x["cov"] < 0.2]
    weak = [x for x in ev if x not in gap and (x["cov"] < 0.5 or x["match"] < 0.35)]
    with p.open("w", encoding="utf-8") as f:
        f.write(f"# 烧录字幕证据覆盖\n\n命中率 {stats['hit_rate']:.0%}"
                f"（{stats['rows_with_evidence']}/{stats['rows']} 段有证据）；"
                f"缺口 {len(gap)} 段；弱证据 {len(weak)} 段\n\n")
        if gap:
            f.write("## 无证据（需要回补/重听）\n\n| # | 时间 | ASR 文本 |\n|---|---|---|\n")
            for x in gap:
                f.write(f"| {x['line']} | {int(x['start'])//60:02d}:{int(x['start'])%60:02d} | {x['asr'][:60]} |\n")
        if weak:
            f.write("\n## 弱证据（覆盖或一致率偏低）\n\n| # | 时间 | 覆盖 | 一致 | ASR | 烧录 |\n|---|---|---|---|---|---|\n")
            for x in weak[:40]:
                f.write(f"| {x['line']} | {int(x['start'])//60:02d}:{int(x['start'])%60:02d} | "
                        f"{x['cov']:.0%} | {x['match']:.2f} | {x['asr'][:40]} | {x['hs'][:40]} |\n")
    log(f"  证据：命中率 {stats['hit_rate']:.0%}（{stats['rows_with_evidence']}/{stats['rows']}），"
        f"缺口 {len(gap)} 段，弱 {len(weak)} 段 → _audit/evidence.md")


def load_rows(vdir: Path) -> tuple[Path | None, list[dict]]:
    srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
    rows = []
    if not srt:
        return None, rows
    for blk in re.split(r"\n\s*\n", srt.read_text(encoding="utf-8", errors="replace").strip()):
        ls = blk.strip().splitlines()
        if len(ls) < 3 or "-->" not in ls[1]:
            continue
        a, e = [x.strip().replace(".", ",") for x in ls[1].split("-->")[:2]]

        def sec(x: str) -> float:
            hh, mm, rest = x.split(":")
            ss, ms = rest.split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000

        rows.append({"start": round(sec(a), 2), "end": round(sec(e), 2), "text": " ".join(ls[2:]).strip()})
    return srt, rows


def srt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="本地视频文件 / B 站链接 / BV 号 / 直链")
    ap.add_argument("--res", type=int, default=720, help="清晰度上限（默认 720）")
    ap.add_argument("--stream", action="store_true",
                    help="不下载，直接流式读直链（默认下载：seek 本地化、可重跑、更稳）")
    ap.add_argument("--keep-media", action="store_true", help="保留下载的视频文件")
    ap.add_argument("--probe", default=None,
                    help="探测有没有烧录字幕：本地低清文件，或 BV/链接（自动走 480p 直链，只抓 8 帧不下整片）")
    ap.add_argument("--probe-only", action="store_true",
                    help="只做探测、打印结果就退出（给 bili_subs 决定下载哪一档用）")
    ap.add_argument("--dir", required=True, help="视频产物目录（读 metadata/bvid，写 _audit/hardsub.*）")
    ap.add_argument("--step", type=float, default=0.5, help="抽帧间隔（秒）")
    ap.add_argument("--phash-tol", type=int, default=10, help="保留参数（已改用灰度 MAE 判重）")
    ap.add_argument("--mae", type=float, default=2.0, help="（保留）旧灰度 MAE 阈值")
    ap.add_argument("--layout-check", type=int, default=20,
                    help="每 N 个采样点用完整 det 复核一次（0=关）：发现字幕变宽/变两行/漂移就重新定位")
    ap.add_argument("--mask-diff", type=float, default=0.02,
                    help="墨迹掩码差异阈值：小于它视为同一句（同句 0.003–0.006，换句 0.084）")
    ap.add_argument("--min-votes", type=int, default=1,
                    help="同句至少出现几帧才采纳（默认 1，配合 min-span 0.4 实际要求多帧）")
    ap.add_argument("--min-span", type=float, default=0.4, help="字幕块最短时长（秒）")
    ap.add_argument("--strip", default=None, help="手动指定条带，如 0.78-0.92；默认自动检测（有历史结果会沿用）")
    ap.add_argument("--redetect", action="store_true", help="忽略 metadata 里记录的条带，重新检测（省 90 秒/次）")
    ap.add_argument("--merge", action="store_true", help="与现有 ASR 逐段对齐并产出 ops")
    ap.add_argument("--audit-only", action="store_true",
                    help="只按已有 _audit/hardsub.jsonl 重算证据完整性（不碰视频/OCR）")
    ap.add_argument("--from-samples", action="store_true",
                    help="跳过抽帧/OCR，用 _audit/hardsub_samples.jsonl 重建字幕块（调参用，秒级）")
    ap.add_argument("--from-blocks", action="store_true",
                    help="跳过抽帧/OCR，直接用 _audit/hardsub.jsonl 做对齐（改对齐逻辑时省 5 分钟）")
    ap.add_argument("--recapture", dest="recapture", action="store_true", default=True,
                    help="对没有烧录证据的 ASR 段加密回补（默认开）")
    ap.add_argument("--no-recapture", dest="recapture", action="store_false")
    ap.add_argument("--max-recap", type=int, default=15, help="最多回补多少段（每段顺序解码一次）")
    ap.add_argument("--refine", dest="refine", action="store_true", default=True,
                    help="对弱证据段做二次识别（det+rec+放大，默认开）")
    ap.add_argument("--no-refine", dest="refine", action="store_false")
    ap.add_argument("--max-refine", type=int, default=20, help="最多二次识别多少段")
    ap.add_argument("--refine-upscale", type=float, default=1.5)
    ap.add_argument("--refine-budget", type=float, default=0.0,
                    help="二次识别总时间预算（秒）：0=按视频时长自动（max(60, 0.2×时长)，上限 600）")
    ap.add_argument("--allow-row-replace", action="store_true",
                    help="允许按 ASR 段整行替换（默认关闭：烧录块常只是行的一部分）")
    ap.add_argument("--upscale", type=float, default=0.0,
                    help="字幕条放大倍数；0=自动（视频高度 ≤540 用 2.0，否则 1.0）")
    ap.add_argument("--min-sim", type=float, default=0.5, help="烧录文本与 ASR 的中位相似度门槛")
    ap.add_argument("--min-covered", type=float, default=0.3, help="覆盖率低于此值判为“无烧录字幕”")
    a = ap.parse_args()

    vdir = Path(a.dir)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import shots as S
    import av
    import rapidocr_onnxruntime as ro

    def log(m: str):
        print(m, flush=True)

    eng = make_engine()
    up = a.upscale or 1.0
    if a.audit_only:
        bj = vdir / "_audit" / "hardsub.jsonl"
        if not bj.exists():
            log("  ✗ 没有 _audit/hardsub.jsonl")
            return 2
        blocks = [json.loads(l) for l in bj.read_text(encoding="utf-8").splitlines() if l.strip()]
        _srt_p, rows = load_rows(vdir)
        if not rows:
            log("  ✗ 目录里没有中文字幕")
            return 2
        ev, st = audit_rows(rows, blocks)
        write_evidence(vdir, ev, st, log)
        meta_p = vdir / "metadata.json"
        if meta_p.exists():
            m = json.loads(meta_p.read_text(encoding="utf-8"))
            m.setdefault("hardsub", {}).update(st)
            meta_p.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    if a.from_samples:
        sp = vdir / "_audit" / "hardsub_samples.jsonl"
        if not sp.exists():
            log("  ✗ 没有 hardsub_samples.jsonl，先跑一次完整提取")
            return 2
        samples = [(json.loads(l)["t"], json.loads(l)["text"]) for l in sp.read_text(encoding="utf-8").splitlines() if l.strip()]
        blocks = build_blocks(samples, a.min_votes, a.min_span, a.step)
        wm = strip_watermark(blocks)
        log(f"  复用 {len(samples)} 个逐帧样本 → 字幕块 {len(blocks)}（水印字符 {wm}）")
        rows_srt, rows = load_rows(vdir)
        if rows and a.merge:
            ops, stats = align_to_rows(rows, blocks, a.allow_row_replace)
            c_ops, c_stats = cue_ops(rows, blocks)
            ldir = vdir / "_audit" / "llm"; ldir.mkdir(parents=True, exist_ok=True)
            (ldir / "hardsub_ops.json").write_text(json.dumps({"ops": [o for o in ops if o["valid"]] + c_ops},
                                                              ensure_ascii=False, indent=1), encoding="utf-8")
            dur = sum(b["end"] - b["start"] for b in blocks)
            log(f"  覆盖 {dur:.0f}s；对齐：覆盖 {stats['covered']}/{stats['rows']} 段，"
                f"整行替换 {stats['replace']}，cue 候选 {c_stats['ops']}")
        with (vdir / "_audit" / "hardsub.srt").open("w", encoding="utf-8") as f:
            for i, b in enumerate(blocks, 1):
                f.write(f"{i}\n{srt_ts(b['start'])} --> {srt_ts(b['end'])}\n{b['text']}\n\n")
        return 0
    if a.from_blocks:
        blocks = [json.loads(l) for l in (vdir / "_audit" / "hardsub.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        log(f"  复用已有 {len(blocks)} 个字幕块（--from-blocks）")
        rows_srt, rows = load_rows(vdir)
        if not rows:
            log("  ✗ 目录里没有中文字幕")
            return 2
        ops, stats = align_to_rows(rows, blocks, a.allow_row_replace)
        c_ops, c_stats = cue_ops(rows, blocks)
        ldir = vdir / "_audit" / "llm"; ldir.mkdir(parents=True, exist_ok=True)
        (ldir / "hardsub_ops.json").write_text(json.dumps({"ops": [o for o in ops if o["valid"]] + c_ops},
                                                          ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"  整行替换候选 {stats['replace']}（覆盖率门槛 60%），cue 级同音候选 {c_stats['ops']}")
        for o in c_ops[:8]:
            log(f"    [{o['line']}] {o['old']} → {o['new']}   ({o['evidence']})")
        meta_p = vdir / "metadata.json"
        m = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
        m["hardsub"] = {**m.get("hardsub", {}), **stats, "cue_ops": c_stats["ops"]}
        meta_p.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    src = a.video
    tmp_media = ""
    if a.probe:
        pv = a.probe
        if not Path(pv).exists():
            pv = resolve_stream(pv, 480, log)   # 480p 直链：只抓几帧，不下整片
        has_hs, why = probe_hardsub(pv, make_engine(), S, log)
        log("  " + why)
        print(f"[probe] has_hardsub={'yes' if has_hs else 'no'} {why}")
        if a.probe_only:
            return 0
        if not has_hs:
            log("  判定：这条视频画面里没有烧录字幕 → 跳过 720p 下载与全片 OCR")
            meta_p0 = vdir / "metadata.json"
            m0 = json.loads(meta_p0.read_text(encoding="utf-8")) if meta_p0.exists() else {}
            m0["hardsub"] = {**m0.get("hardsub", {}), "verdict": "no-hardsub",
                             "probed": True, "probe_note": why, "blocks": 0}
            meta_p0.write_text(json.dumps(m0, ensure_ascii=False, indent=2), encoding="utf-8")
            return 0
    if not Path(src).exists() and (src.startswith("http") or src.startswith("BV")):
        if a.stream:
            src = resolve_stream(src, a.res, log)
        else:
            got = download_media(src, a.res, log)
            if not got:
                log("  下载失败，退回流式直链")
                got = resolve_stream(src, a.res, log)
            src = got
            tmp_media = got
    hdrs = "User-Agent: Mozilla/5.0 Chrome/131.0.0.0\r\nReferer: https://www.bilibili.com/\r\n"
    cap = av.open(src, options={"headers": hdrs} if src.startswith("http") else None)
    if not a.upscale:      # 480p 下「梯→标/楼/桃」「景→骨」这类密集笔画会认错，放大后再 OCR
        try:
            h0 = cap.streams.video[0].codec_context.height
        except Exception:
            h0 = 1080
        up = 2.0 if h0 <= 540 else 1.0
        log(f"  源分辨率 {h0}px → 字幕条放大 {up}×")
    duration = float(cap.duration or 0) / 1e6 if cap.duration else 0.0
    saved_strip = None
    meta_p0 = vdir / "metadata.json"
    if meta_p0.exists():
        try:
            saved_strip = json.loads(meta_p0.read_text(encoding="utf-8")).get("hardsub", {}).get("strip")
        except Exception:
            saved_strip = None
    if a.redetect:
        saved_strip = None
    if a.strip:
        pass
    elif saved_strip:
        strip = (float(saved_strip[0]), float(saved_strip[1]))
        log(f"  沿用上次检测到的条带 {strip[0]:.2f}-{strip[1]:.2f}（--redetect 可重新检测）")
    elif strip := (tuple(float(x) for x in a.strip.split("-")) if a.strip else None):
        log(f"  使用指定条带 {strip[0]:.2f}-{strip[1]:.2f}")
    else:
        strip, report = pick_strip(cap, eng, S, duration, upscale=up)
        for top, bot, tr, st, wm, note in report:
            log(f"    候选 {top:.2f}-{bot:.2f}: 有字率 {tr:.2f} 稳定 {st:.2f} 单文本占 {wm:.2f} {note}")
        if strip is None:
            log("  ✗ 没找到字幕带（这个视频可能没有烧录字幕）")
            cap.close()
            return 2
        log(f"  选中条带 {strip[0]:.2f}-{strip[1]:.2f}")
    lines = detect_lines(cap, eng, S, STRIP_WIDE, duration, upscale=up)
    if lines:                      # 行定位成功 → OCR 窗口放宽（窄带只用来判断"有没有字幕"）
        strip = STRIP_WIDE
        log(f"  OCR 窗口放宽到 {strip[0]:.2f}-{strip[1]:.2f}（按定位到的 {len(lines)} 行裁剪）")
    if lines:
        log(f"  字幕行定位：{len(lines)} 行 " + " / ".join(f"{l['y0']:.2f}-{l['y1']:.2f}({l['votes']}票)" for l in lines))
        log("  之后逐帧只做 rec（跳过 det，实测快 12–17 倍）")
    samples = extract(cap, eng, S, strip, a.step, log, a.phash_tol, up, a.mae, a.mask_diff, lines,
                      layout_check=a.layout_check, duration=duration)

    blocks = build_blocks(samples, a.min_votes, a.min_span, a.step)
    long_blk = [b for b in blocks if b["end"] - b["start"] >= 8]
    if blocks and len(long_blk) / len(blocks) > 0.08:
        log(f"  ⚠ 有 {len(long_blk)}/{len(blocks)} 个块≥8 秒（最长 "
            f"{max(b['end'] - b['start'] for b in blocks):.1f}s），可能判重失效：先看 `--mask-diff` 是否过松")
    wm = strip_watermark(blocks)
    if wm:
        log(f"  去掉块首水印字符「{wm}」")

    rows: list[dict] = []
    if a.merge:
        _srt_p, rows = load_rows(vdir)
        if not rows:
            log("  ✗ 目录里没有中文字幕，无法对齐")
    ev, ev_stats = audit_rows(rows, blocks) if rows else ([], {})
    if rows:
        log(f"  证据（初扫）：命中率 {ev_stats['hit_rate']:.0%}"
            f"（{ev_stats['rows_with_evidence']}/{ev_stats['rows']} 段），缺口 {ev_stats['gap_rows']} 段")
        if a.recapture and ev_stats["gap_rows"]:
            gaps = [x for x in ev if x["cov"] < 0.2]
            extra_s = recapture(cap, eng, S, strip, gaps, log, step=0.4, pad=2.0,
                               max_rows=a.max_recap, mask_tol=a.mask_diff, upscale=up, lines=lines)
            if extra_s:
                blocks = merge_blocks(blocks, build_blocks(extra_s, 1, 0.2, 0.4))
                ev, ev_stats = audit_rows(rows, blocks)
                log(f"  证据（回补后）：命中率 {ev_stats['hit_rate']:.0%}，缺口 {ev_stats['gap_rows']} 段")
        if a.refine and rows:
            weak = [x for x in ev if x["cov"] < 0.6 or x["match"] < 0.45]
            if weak:
                budget = a.refine_budget or min(600.0, max(60.0, 0.2 * duration))
                log(f"  二次识别预算：{budget:.0f}s（{duration / 60:.1f} 分钟视频 × 0.2，"
                    f"弱证据 {len(weak)} 段）")
                for win, nb in refine_rows(cap, eng, S, strip, weak, log,
                                           max_rows=a.max_refine, upscale=a.refine_upscale,
                                           budget_s=budget):
                    # 重认块和旧块按时间合并（重叠时留中文字多的），避免重认更细的块把覆盖打出空洞
                    old_in = [b for b in blocks if b["end"] > win["start"] and b["start"] < win["end"]]
                    blocks = replace_window(blocks, win, merge_blocks(old_in, nb))
                ev, ev_stats = audit_rows(rows, blocks)
                log(f"  证据（二次识别后）：命中率 {ev_stats['hit_rate']:.0%}，弱 {ev_stats['weak_rows']} 段")
    cap.close()

    adir = vdir / "_audit"
    adir.mkdir(parents=True, exist_ok=True)
    with (adir / "hardsub_samples.jsonl").open("w", encoding="utf-8") as f:
        for t, txt in samples:
            f.write(json.dumps({"t": t, "text": txt}, ensure_ascii=False) + "\n")
    with (adir / "hardsub.jsonl").open("w", encoding="utf-8") as f:
        for b in blocks:
            f.write(json.dumps(b, ensure_ascii=False) + "\n")
    with (adir / "hardsub.srt").open("w", encoding="utf-8") as f:
        for i, b in enumerate(blocks, 1):
            f.write(f"{i}\n{srt_ts(b['start'])} --> {srt_ts(b['end'])}\n{b['text']}\n\n")
    cover = sum(b["end"] - b["start"] for b in blocks) / max(1.0, duration)
    log(f"  字幕块 {len(blocks)}，时长覆盖 {cover:.0%}（{duration / 60:.1f} 分钟视频）")

    meta_p = vdir / "metadata.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    meta["hardsub"] = {"blocks": len(blocks), "coverage": round(cover, 3), "strip": list(strip),
                       "watermark_char": wm, "step": a.step, "upscale": up,
                       "min_votes": a.min_votes, "min_span": a.min_span,
                       "mask_diff": a.mask_diff, "recapture": bool(a.recapture),
                       "lines": lines,
                       "refine": bool(a.refine), "layout_check": a.layout_check,
                       **{k: v for k, v in (ev_stats or {}).items()}}
    if rows and ev:
        write_evidence(vdir, ev, ev_stats, log)
    ops, stats = [], {}
    if a.merge and rows:
        ops, stats = align_to_rows(rows, blocks, a.allow_row_replace)
        meta["hardsub"].update(stats)
        c_ops, c_stats = cue_ops(rows, blocks)
        q = c_stats.get("cue_match_median", stats.get("sim_median", 0))
        meta["hardsub"]["cue_match_median"] = c_stats.get("cue_match_median")
        if q < 0.5:
            meta["hardsub"]["verdict"] = "bad-ocr"
            log(f"  ⚠ 烧录文本与 ASR 的 cue 匹配率中位只有 {q:.2f}（<0.5）：OCR 没认对，判为不可用，只留档不采用")
        elif stats["covered"] / max(1, stats["rows"]) < a.min_covered:
            meta["hardsub"]["verdict"] = "no-hardsub"
            log(f"  ⚠ 覆盖率 {stats['covered'] / max(1, stats['rows']):.0%} < {a.min_covered:.0%}：按无烧录字幕处理，不采用")
        else:
            meta["hardsub"]["verdict"] = "usable"
            ldir = adir / "llm"
            ldir.mkdir(parents=True, exist_ok=True)
            (ldir / "hardsub_ops.json").write_text(
                json.dumps({"ops": [o for o in ops if o["valid"]] + c_ops}, ensure_ascii=False, indent=1),
                encoding="utf-8")
            log(f"  cue 级比对：{c_stats['matched']}/{c_stats['cues']} 条落在某段 ASR 内，"
                f"同音差异候选 {c_stats['ops']} 条（含拉丁字母跳过 {c_stats['skipped_latin']}）")
            log(f"  对齐：ASR {stats['rows']} 段，覆盖 {stats['covered']}，可替换 {stats['replace']}，"
                f"待审 {stats['review']}，保留 {stats['keep']}")
    meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if tmp_media and not a.keep_media:
        try:
            import shutil as _sh
            _sh.rmtree(Path(tmp_media).parent, ignore_errors=True)
            log("  已删除下载的视频（--keep-media 可保留）")
        except Exception:
            pass
    if ops:
        log("  样例（前 5 条）：")
        for o in [x for x in ops if x["valid"]][:5]:
            log(f"    [{o['line']}] {o['old'][:34]}  →  {o['new'][:34]}   ({o['evidence']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
