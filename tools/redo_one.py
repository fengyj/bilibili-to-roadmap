#!/usr/bin/env python3
"""重跑单条视频的烧录字幕 + 纠错 + 标点（--dir 指定视频目录，--bv 指定 BV）。"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--bv", required=True)
    a = ap.parse_args()
    proj = Path(__file__).resolve().parent.parent
    PY = str(proj / ".venv/bin/python")
    T = str(proj / "tools")
    vdir = Path(a.dir)
    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    def run(args: list[str], t: int = 3600) -> str:
        r = subprocess.run([PY, "-u"] + args, capture_output=True, text=True, timeout=t, env=env)
        out = (r.stdout or "") + (r.stderr or "")
        print(f"$ {' '.join(Path(x).name if x.startswith('/') else x for x in args)[:110]}\n{out.strip()[-700:]}\n", flush=True)
        return out

    run([T + "/hardsub.py", "--video", a.bv, "--dir", str(vdir), "--merge"])
    run([T + "/llm_pass.py", "--dir", str(vdir)])
    run([T + "/correct_apply.py", "--dir", str(vdir), "--ops", str(vdir / "_audit/llm/llm_corrections.json"),
         "--min-level", "M", "--no-sweep"])
    run([T + "/hardsub.py", "--video", "x", "--dir", str(vdir), "--from-blocks", "--merge"])
    run([T + "/correct_apply.py", "--dir", str(vdir), "--ops", str(vdir / "_audit/llm/hardsub_ops.json"),
         "--min-level", "H", "--no-sweep"])
    run([T + "/third_vote.py", "--dir", str(vdir), "--apply"])
    run([T + "/num_norm.py", "--dir", str(vdir), "--apply"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
