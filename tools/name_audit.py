#!/usr/bin/env python3
"""name_audit.py — 不靠模型，用热词表把「同音错写」全篇扫出来（含近似音）。

用途：模型可能漏提（`葬寨`、`苏正沟`、`愈旺季` 就是这么剩下的）。
本脚本把字幕里所有 2–6 字片段与热词表逐一比拼音：
- 拼音完全一致但字面不同 → H（高置信错写）
- 只是平翘舌/前后鼻音/鼻边音相近（zh/z、ch/c、sh/s、ing/in、eng/en、l/n）→ M（可疑）

用法：
    python3 tools/name_audit.py --dir <视频目录或合集目录> [--fix] [--report]

输出：`_audit/name_audit.md`（人读）+ 终端摘要；`--fix` 直接改 `.srt/.jsonl` 并重同步截图索引。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
CJK = re.compile(r"[\u4e00-\u9fff]")


def norm_py(ch: str) -> set[str]:
    try:
        from pypinyin import Style, pinyin
        vals = pinyin(ch, style=Style.NORMAL, heteronym=True)[0]
    except Exception:
        return set()
    return {v for v in vals}


def near_py(ch: str) -> set[str]:
    out = set()
    for v in norm_py(ch):
        v = v.replace("zh", "z").replace("ch", "c").replace("sh", "s")
        v = v.replace("ing", "in").replace("eng", "en").replace("ang", "an")
        if v.startswith("l"):
            v = "n" + v[1:]
        out.add(v)
    return out


def load_hot(vdir: Path) -> list[str]:
    out: list[str] = []
    mf = vdir / "metadata.json"
    if mf.exists():
        out += [str(x).strip() for x in (json.loads(mf.read_text(encoding="utf-8")).get("hotwords") or [])]
    hw = vdir / "_audit" / "hotwords.txt"
    if hw.exists():
        out += [l.strip() for l in hw.read_text(encoding="utf-8").splitlines()
                if l.strip() and not l.strip().startswith("#")]
    return [w for w in dict.fromkeys(out) if 2 <= len(w) <= 6 and all(CJK.match(c) for c in w)]


def srt_rows(path: Path) -> list[dict]:
    rows = []
    for blk in re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace").strip()):
        ls = blk.strip().splitlines()
        if len(ls) < 3 or "-->" not in ls[1]:
            continue
        t = ls[1].split("-->")[0].strip()
        hh, mm, rest = t.replace(".", ",").split(":")
        ss, ms = rest.split(",")
        rows.append({"start": int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000,
                     "text": " ".join(ls[2:]).strip()})
    return rows


def audit(rows: list[dict], hot: list[str]) -> list[dict]:
    py_hot = {w: [norm_py(c) for c in w] for w in hot}
    near_hot = {w: [near_py(c) for c in w] for w in hot}
    # 降噪：2 字热词的同音碰撞大多是常用词（可以/不足/一般/新建…），按出现次数过滤
    freq: dict[str, int] = {}
    for r in rows:
        for w in hot:
            if len(w) == 2:
                freq[w] = freq.get(w, 0) + r["text"].count(w)
    hits = []
    for r in rows:
        txt = r["text"]
        for i in range(len(txt)):
            for L in range(2, 7):
                seg = txt[i:i + L]
                if len(seg) < L or not all(CJK.match(c) for c in seg):
                    break
                for w in hot:
                    if len(w) != L or seg == w:
                        continue
                    if L == 2 and freq.get(w, 0) > 2:
                        continue  # 常用词同音，不报
                    if all(a & b for a, b in zip([norm_py(c) for c in seg], py_hot[w])):
                        hits.append({"t": round(r["start"], 2), "found": seg, "should": w,
                                     "level": "H", "ctx": txt[max(0, i - 10):i + L + 10]})
                    elif all(a & b for a, b in zip([near_py(c) for c in seg], near_hot[w])):
                        hits.append({"t": round(r["start"], 2), "found": seg, "should": w,
                                     "level": "M", "ctx": txt[max(0, i - 10):i + L + 10]})
    # 去重（同一 t + found + should）
    seen, out = set(), []
    for h in hits:
        k = (h["t"], h["found"], h["should"])
        if k in seen:
            continue
        seen.add(k)
        out.append(h)
    return out


def main() -> int:
    try:
        import pypinyin  # noqa: F401
    except Exception:
        print("name_audit 需要 pypinyin：请用 `uv run python tools/name_audit.py ...`，"
              "不要用系统 python3（否则会静默产出空报告）", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--fix", action="store_true",
                    help="把 H 级直接改到字幕里（⚠ 有误报：2 字同音碰撞、常见词同音，务必先看 name_audit.md）")
    ap.add_argument("--level", default="H", choices=["H", "M"])
    a = ap.parse_args()

    root = Path(a.dir)
    vdirs = [root] if (root / "metadata.json").exists() else sorted(p.parent for p in root.rglob("metadata.json"))
    grand = {"H": 0, "M": 0}
    for vdir in vdirs:
        srt = next((p for p in vdir.glob("*.srt") if "ai-en" not in p.name), None)
        hot = load_hot(vdir)
        if not srt or not hot:
            continue
        rows = srt_rows(srt)
        hits = audit(rows, hot)
        for h in hits:
            grand[h["level"]] += 1
        h_cnt = sum(1 for h in hits if h["level"] == "H")
        m_cnt = len(hits) - h_cnt
        print(f"  {vdir.name[:34]:36s} 热词 {len(hot):3d} → H {h_cnt:2d} / M {m_cnt:2d}")
        adir = vdir / "_audit"
        adir.mkdir(parents=True, exist_ok=True)
        lines = [f"# 同音错写审计：{vdir.name}", "",
                 "| 时间 | 字幕里写的 | 应为 | 级别 | 上下文 |", "|---|---|---|---|---|"]
        for h in sorted(hits, key=lambda x: x["t"]):
            mm, ss = divmod(int(h["t"]), 60)
            lines.append(f"| {mm:02d}:{ss:02d} | {h['found']} | {h['should']} | {h['level']} | …{h['ctx']}… |")
        (adir / "name_audit.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        with (adir / "name_audit.jsonl").open("w", encoding="utf-8") as f:
            for h in hits:
                f.write(json.dumps(h, ensure_ascii=False) + "\n")

        if a.fix:
            fixable = [h for h in hits if h["level"] == a.level]
            if not fixable:
                continue
            txt_all = "\n".join(r["text"] for r in rows)
            ops = [{"op": "replace", "old": h["found"], "new": h["should"], "level": h["level"],
                    "evidence": f"name_audit {mmss(h['t'])} 同音", "line": 0, "t": h["t"], "valid": True}
                   for h in fixable if h["found"] in txt_all]
            ops_p = adir / "llm" / "name_audit_ops.json"
            ops_p.parent.mkdir(parents=True, exist_ok=True)
            ops_p.write_text(json.dumps({"ops": ops}, ensure_ascii=False, indent=2), encoding="utf-8")
            subprocess.run([sys.executable, str(TOOLS / "correct_apply.py"), "--dir", str(vdir),
                            "--ops", str(ops_p), "--min-level", a.level], check=False)
    print(f"\n合计：H {grand['H']} / M {grand['M']}（明细见各视频 _audit/name_audit.md）")
    return 0


def mmss(t: float) -> str:
    m, s = divmod(int(t), 60)
    return f"{m:02d}:{s:02d}"


if __name__ == "__main__":
    raise SystemExit(main())
