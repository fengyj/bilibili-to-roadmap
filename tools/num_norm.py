#!/usr/bin/env python3
"""num_norm.py — 把中文数字规范化成阿拉伯数字（确定性规则，不调模型）。

为什么需要：ASR（FunASR）几乎全写汉字数字（`二幺五国道`、`百分之八十`、`一九五四年`），
而创作者手写稿基本写阿拉伯数字（`215国道`、`95%`、`1954年`）。实测 5 条视频：
ASR 含数字行 0–1%，烧录块 6–13%。RAG 里同一实体两种写法会毁掉检索。

口径（用户 2026-11-16 定："尽量用阿拉伯数字，尤其长数字、道路编号、百分数、车次类、日期"）
  转：道路/线路编号、百分数、年月日、时刻、车次航班、≥4 位精确数、千/万级、概数
  不转：序数（第一个 / 第三梯队）、十以内小数目（三个大门 / 两条路 / 五年）、
        "一点"（可能是"稍微"）、"两"（两=二 或 计量词）、"一两"（1~2 也不好写）

概数写法：一千三四 → 1300多，三四次 → 3-4次，七八月 → 7-8月，一百多 → 100多

用法：
    from num_norm import normalize            # 转一条文本
    python3 tools/num_norm.py --text "沿着二幺五国道走" --explain
    python3 tools/num_norm.py --dir <视频目录> --check   # 只报告会改什么（不落盘）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CN = "〇零一二三四五六七八九十百千万亿两幺"
D = "〇零一二三四五六七八九两幺"
_DIGIT = {"〇": 0, "零": 0, "一": 1, "幺": 1, "二": 2, "两": 2, "三": 3, "四": 4,
          "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_UNIT = {"十": 10, "百": 100, "千": 1000}
_BIG = {"万": 10 ** 4, "亿": 10 ** 8}


def cn2int(s: str) -> int | None:
    """中文数字 → 整数。支持 十/百/千/万/亿、两、零、〇、幺、以及"三五"这种连写数字。

    连写（如 一九五四、二幺五）按逐位拼：这是道路编号/年份最常见的写法，不能当加法算。
    """
    s = s.strip()
    if not s:
        return None
    if all(c in _DIGIT for c in s):            # 逐位拼：一九五四 → 1954，二幺五 → 215
        return int("".join(str(_DIGIT[c]) for c in s))
    total, section, num = 0, 0, 0
    for c in s:
        if c in _DIGIT:
            num = _DIGIT[c]
        elif c in _UNIT:
            section += (num or 1) * _UNIT[c]
            num = 0
        elif c in _BIG:
            section = (section + num) * _BIG[c]
            total += section
            section, num = 0, 0
        else:
            return None
    return total + section + num


# ---------------------------------------------------------------- 规则（顺序即优先级）
RULES: list[tuple[str, str, re.Pattern]] = [
    # 道路/线路编号：二幺五国道 → 215国道；三四七国道 → 347国道；四三四省道 → 434省道
    ("road", r"([{d}]{{1,4}})(?=\s*(?:国道|省道|县道|乡道|高速))".format(d=D), "road"),
    # 字母+编号：S幺零幺 → S101；G幺二零八 → G1208；X765 已经是数字不动
    ("code", r"(?<![A-Za-z])([GDCKZTSFXA])([{d}]{{2,5}})(?![A-Za-z])".format(d=D), "code"),
    # 百分数：百分之八十 → 80%；百分之九十五 → 95%
    ("pct", r"百分之([{c}]+)".format(c=CN), "pct"),
    # 年月日：一九五四年 → 1954年；二〇二五年 → 2025年
    ("year", r"([{d}]{{4}})年".format(d=D), "year"),
    ("year2", r"([{d}]{{2}})年(?!级|代)".format(d=D), "year2"),
    # 月日：十一月十六号 → 11月16号
    ("md", r"([{c}]{{1,3}})月([{c}]{{1,3}})(号|日)".format(c=CN), "md"),
    # 时刻：十三点半 → 13点半；十六点 → 16点；三点二十 → 3点20
    ("time", r"([{c}]{{1,3}})点(?![点儿些小])(半|[{c}]{{1,3}}分|[{c}]{{2}})?".format(c=CN), "time"),
    # 概数·连写：三四次 → 3-4次；七八月 → 7-8月（只处理相邻且不同的两个位数字）
    ("approx2", r"(?<![{d}])([{d}])([{d}])(?=(?:次|天|个|条|种|人|座|月|年|小时|公里|米))"
     .format(d="一两二三四五六七八九"), "approx2"),
    # 概数·带"多/几/来"：一百多 → 100多；五千多公里 → 5000多公里
    ("approx_duo", r"([{c}]{{1,6}})(多|几|来)".format(c=CN), "approx_duo"),
    # 概数·一千三四 → 1300多（千位 + 后两位省略）
    ("approx_k", r"([一二三四五六七八九])千([一二三四五六七八九])([一二三四五六七八九])(?![{d}])"
     .format(d=D), "approx_k"),
    # 千/万级精确数：七千三百 → 7300；一万 → 10000；五千六百八十 → 5680
    ("big", r"([一二两三四五六七八九][{c}]{{0,7}}[千万][{c}]{{0,5}})(?![{c}])".format(c=CN), "big"),
    # 百级精确数（≥100 且不含"多/来/几"）：一百八十天 → 180天；两百五十 → 250
    ("hundred", r"([一二两三四五六七八九][{c}]{{0,6}})(?![{c}])".format(c=CN), "hundred"),
]


def _road(m: re.Match) -> str | None:
    n = cn2int(m.group(1))
    return str(n) if n is not None else None


def _code(m: re.Match) -> str | None:
    n = cn2int(m.group(2))
    return f"{m.group(1)}{n}" if n is not None else None


def _pct(m: re.Match) -> str | None:
    n = cn2int(m.group(1))
    return f"{n}%" if n is not None else None


def _year(m: re.Match) -> str | None:
    n = cn2int(m.group(1))
    return f"{n}年" if n is not None and 1000 <= n <= 2100 else None


def _year2(m: re.Match) -> str | None:
    n = cn2int(m.group(1))
    if n is None or not (10 <= n <= 99):
        return None
    # "一六年" 这种：口语里几乎都指 2016，写成 16年 更安全（不臆造世纪）
    return f"{n}年"


def _md(m: re.Match) -> str | None:
    mo, da = cn2int(m.group(1)), cn2int(m.group(2))
    if mo is None or da is None or not (1 <= mo <= 12) or not (1 <= da <= 31):
        return None
    return f"{mo}月{da}{m.group(3)}"


_TIME_CUE = ("上午", "下午", "晚上", "早上", "早晨", "中午", "凌晨", "傍晚", "夜里", "晚", "早", "到", "在", "于")


def _time(m: re.Match) -> str | None:
    raw_ctx = m.string[max(0, m.start() - 3):m.start()]
    if m.string[m.end():m.end() + 2] in ("一线", "两点"):     # 三点一线、两点一线 是成语
        return None
    hh = cn2int(m.group(1))
    if hh is None or not (0 <= hh <= 24):
        return None
    # 个位数小时、又没有"半/分/两位分钟"时，"一点/两点/三点"多半是"一点儿/两点/三点一线"这种，
    # 只有前面出现时间线索词（下午/晚上/到…）才认为真的是时刻
    if not m.group(2) and hh < 10 and not any(c in raw_ctx for c in _TIME_CUE):
        return None
    tail = m.group(2) or ""
    if tail and not tail.endswith("分") and tail != "半":
        mm = cn2int(tail)
        return f"{hh}点{mm}" if mm is not None and 0 <= mm < 60 else None
    if tail == "半":
        return f"{hh}点半"
    if tail.endswith("分"):
        mm = cn2int(tail[:-1])
        if mm is not None and 0 <= mm < 60:
            return f"{hh}点{mm}分"
        return None
    return f"{hh}点"


def _approx2(m: re.Match) -> str | None:
    a, b = _DIGIT[m.group(1)], _DIGIT[m.group(2)]
    if a is None or b is None or a == b or abs(a - b) != 1:
        return None
    return f"{min(a, b)}-{max(a, b)}"


def _approx_duo(m: re.Match) -> str | None:
    n = cn2int(m.group(1))
    if n is None or n < 100:          # 十以内（五年多/两个几）不转
        return None
    return f"{n}{m.group(2)}"


def _approx_k(m: re.Match) -> str | None:
    a, b, c = (_DIGIT[x] for x in m.groups())
    if None in (a, b, c):
        return None
    return f"{a * 1000 + b * 100}多"


def _big(m: re.Match) -> str | None:
    raw = m.group(1)
    # "一万二/三千五" 这类省略了后一级单位：一万二 = 12000、三千五 = 3500
    # 省略末级单位（口语极常见）：三千八=3800、三千四百六=3460、四千六百八=4680、一万二=12000
    # 规则：末位是数字、且它前面最后一个单位是 十/百/千/万 → 这个数字落在"下一级"上
    if len(raw) >= 2 and raw[-1] in _DIGIT:
        for i in range(len(raw) - 2, -1, -1):
            if raw[i] in _UNIT or raw[i] in _BIG:
                unit = _BIG.get(raw[i]) or _UNIT[raw[i]]
                base = cn2int(raw[:-1])
                if base is None:
                    break
                return str(base + _DIGIT[raw[-1]] * (unit // 10))
    n = cn2int(raw)
    return str(n) if n is not None and n >= 1000 else None


def _hundred(m: re.Match) -> str | None:
    raw = m.group(1)
    if not any(u in raw for u in ("百", "十")):
        return None                       # 只处理带"十/百"的整段，避免"三个/两条"这种
    n = _big(m) if any(u in raw for u in ("千", "万")) else cn2int(raw)
    if n is None:
        return None
    if not (100 <= n < 1000):
        return None                       # ≥1000 交给 big；<100 保留汉字（口径：小数目不转）
    return str(n)


_FN = {"road": _road, "hundred": _hundred, "code": _code, "pct": _pct, "year": _year, "year2": _year2,
       "md": _md, "time": _time, "approx2": _approx2, "approx_duo": _approx_duo,
       "approx_k": _approx_k, "big": _big}


def normalize(text: str, explain: list | None = None) -> str:
    """把一条文本里的中文数字按口径转成阿拉伯数字。返回新文本。"""
    if not text:
        return text
    out = text
    for name, pat, fn_key in RULES:
        fn = _FN[fn_key]

        def repl(m: re.Match, fn=fn, name=name, out_list=explain) -> str:
            got = fn(m)
            if got is None or got == m.group(0):
                return m.group(0)
            if out_list is not None:
                out_list.append({"rule": name, "from": m.group(0), "to": got})
            return got

        out = re.sub(pat, repl, out)
    out = out.replace("多左右", "左右").replace("多上下", "上下")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--text")
    ap.add_argument("--dir", help="视频目录：只检查（不落盘）")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--apply", action="store_true", help="就地改写 srt + jsonl（备份到 _audit/subtitle.prenum.*）")
    a = ap.parse_args()
    if a.text:
        ch: list = []
        print(normalize(a.text, ch))
        if a.explain:
            for x in ch:
                print("   ", x)
        return 0
    if a.dir:
        vdir = Path(a.dir)
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        if not srt:
            print("没有字幕")
            return 2
        n_lines = n_changed = 0
        changes: list[dict] = []
        for line in srt.read_text(encoding="utf-8").splitlines():
            if "-->" in line or not line.strip() or line.strip().isdigit():
                continue
            n_lines += 1
            ch: list = []
            new = normalize(line, ch)
            if new != line:
                n_changed += 1
                changes.extend({**x, "line_before": line[:60]} for x in ch)
                if n_changed <= 25:
                    for x in ch:
                        print(f"  {x['rule']:10s} {x['from']} → {x['to']}")
        print(f"[num_norm] {n_lines} 行，会改写 {n_changed} 行")
        adir = vdir / "_audit"
        adir.mkdir(exist_ok=True)
        (adir / "num_norm.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in changes) + ("\n" if changes else ""),
            encoding="utf-8")
        if a.apply and n_changed:
            import shutil as _sh
            for suf in (".srt", ".jsonl"):
                src_p = next(iter(vdir.glob(f"*{suf}")), None)
                if src_p:
                    _sh.copy2(src_p, adir / f"subtitle.prenum{suf}")
            txt_out, cnt = [], 0
            for line in srt.read_text(encoding="utf-8").splitlines():
                if "-->" in line or not line.strip() or line.strip().isdigit():
                    txt_out.append(line)
                else:
                    txt_out.append(normalize(line))
                    cnt += 1
            srt.write_text("\n".join(txt_out) + "\n", encoding="utf-8")
            jl = next((x for x in vdir.glob("*.jsonl")), None)
            if jl:
                rows = []
                for line in jl.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    o = json.loads(line)
                    o["text"] = normalize(o.get("text", ""))
                    rows.append(o)
                jl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                              encoding="utf-8")
            print(f"[num_norm] 已改写 {srt.name} 与 {jl.name if jl else '-'}（原文备份在 _audit/subtitle.prenum.*）")
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
