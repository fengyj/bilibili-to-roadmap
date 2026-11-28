#!/bin/bash
# 先给「国内景区点评」82 条跑语义复审（review_pass --apply），跑完接着开新合集
set -u
PROJ=/home/eric/code/bilibili-to-roadmap
cd "$PROJ" || exit 1
export PYTHONPATH=""
set -a; . "$HOME/.hermes/.env"; set +a
PY=$PROJ/.venv/bin/python
COLL="https://space.bilibili.com/570095551/lists/7757243?type=season"

echo "===== 阶段 A：语义复审 82 条  $(date '+%F %T') ====="
# 先建快照（review 会改字，回滚只认快照）
"$PY" - <<'PYEOF'
import glob, os, shutil, time
root = "/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/国内景区点评"
ts = time.strftime("%Y%m%d-%H%M%S")
n = 0
for d in sorted(glob.glob(root + "/*/")):
    srt = [p for p in glob.glob(d + "*.srt") if "ai-en" not in p]
    if not srt:
        continue
    shutil.copy2(srt[0], d + "_audit/snaprst_" + ts + ".srt")
    jl = glob.glob(d + "*.jsonl")
    if jl:
        shutil.copy2(jl[0], d + "_audit/snaprst_" + ts + ".jsonl")
    n += 1
print(f"快照 {n} 条 → snaprst_{ts}")
PYEOF

for d in "$PROJ"/subtitles/开元心旅行/国内景区点评/*/; do
  echo "### $(basename "$d")"
  "$PY" -u tools/review_pass.py --dir "$d" --apply 2>&1 | grep -E "可落地|✓|块 " || true
done
echo "===== 阶段 A 完成 $(date '+%F %T') ====="

echo "===== 阶段 B：新合集 133 条  $(date '+%F %T') ====="
"$PY" -u tools/bili_subs.py "$COLL"
echo "===== 全部完成 $(date '+%F %T') ====="
