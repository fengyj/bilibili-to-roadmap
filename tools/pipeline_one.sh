#!/bin/bash
# 一条龙：商务链（ASR+烧录+纠错+截图）→ 标点两级 → 全局语义复审 → 刷新截图索引
set -u
PROJ=/home/eric/code/bilibili-to-roadmap
cd "$PROJ" || exit 1
PY=$PROJ/.venv/bin/python
ASRPY=/home/eric/.venvs/asr-test/bin/python
export PYTHONPATH=""
set -a; . "$HOME/.hermes/.env"; set +a

for BV in "$@"; do
  echo "=========== $BV $(date '+%H:%M:%S') ==========="
  $PY -u tools/bili_subs.py "https://www.bilibili.com/video/$BV/" --collection "路书&每月去哪儿玩"
  DIR=$($PY - "$BV" <<'EOF'
import glob, json, os, sys
bv = sys.argv[1]
for d in glob.glob("/home/eric/code/bilibili-to-roadmap/subtitles/*/*/*/"):
    p = os.path.join(d, "metadata.json")
    if not os.path.exists(p):
        continue
    try:
        if json.load(open(p, encoding="utf-8")).get("bvid") == bv:
            print(d.rstrip("/"))
            break
    except Exception:
        pass
EOF
)
  if [ -z "${DIR:-}" ]; then echo "!! 没找到目录 $BV"; continue; fi
  echo "--- 标点两级：$DIR"
  $ASRPY tools/repunct.py --dir "$DIR" --dry-run
  $PY    tools/repunct_llm.py --dir "$DIR"
  $PY    tools/trim_tail.py --root "$PROJ" | grep -E "Segment|段末|合计" || true
  echo "--- 全局语义复审"
  $PY -u tools/review_pass.py --dir "$DIR" --apply
  echo "--- 刷新截图索引"
  $PY tools/correct_apply.py --dir "$DIR" --resync-only
done
echo "=========== 全部完成 $(date '+%H:%M:%S') ==========="
