# 命令速查

主入口：

```bash
uv run python tools/bili_subs.py "<合集或单视频链接>"
uv run python tools/bili_subs.py --check-cookie
uv run python tools/bili_subs.py --reindex
uv run python tools/bili_subs.py --refresh-subs "合集名或目录"
uv run python tools/bili_subs.py --shots-only "<链接>"
```

`repunct.py` 例外：它需要 funasr 解释器，不用 `uv run`：

```bash
"${FUNASR_PYTHON:-$HOME/.venvs/asr-test/bin/python}" tools/repunct.py --dir "<目录>"
```

## 主命令常用开关

```bash
--height 480              # 无硬字幕时那份视频的高度（只服务截图检测）
--engine paraformer|whisper|both
--hotwords "九寨沟 箭竹海 …"
--hotwords-file hw.txt
--ocr                     # 低清全帧 OCR，默认关
--hardsub / --no-hardsub  # 默认开
--hardsub-res 720         # 默认 720
--shots / --no-shots      # 默认开
--shots-height 1080       # 默认 1080；0=用已下载的低清视频
--correct-always          # 无 ai-en/硬字幕也纠错
--no-llm-auto             # 整条管线不调模型（热词/纠错都跳过）
--ocr-confirm / --no-ocr-confirm
--max-issues 8
--correct-min-level H|M|L
--keep-trailing-period
--num-norm / --no-num-norm
--allow-anonymous
--stop-file PATH          # 默认 logs/STOP；存在则处理完当前条退出
--force
--dry-run
```

## 烧录字幕

```bash
uv run python tools/hardsub.py --video BV1boxD64E1Y --dir "<视频目录>" --merge --step 0.7
uv run python tools/hardsub.py --video "<本地文件或直链>" --dir "<视频目录>" --merge --step 0.7
uv run python tools/hardsub.py --video x --dir "<视频目录>" --merge --from-blocks
uv run python tools/hardsub.py --video x --dir "<视频目录>" --merge --from-samples
uv run python tools/hardsub.py --video x --dir "<视频目录>" --probe-only
```

## 纠错 / 标点 / 专名

```bash
uv run python tools/correct_apply.py --dir "<视频目录>" --min-level M
uv run python tools/correct_apply.py --dir "<视频目录>" --ops "<目录>/_audit/llm/hardsub_ops.json"
uv run python tools/correct_apply.py --dir "<视频目录>" --resync-only
uv run python tools/correct_apply.py --dir "<视频目录>" --check-only

uv run python tools/name_audit.py --dir "<视频或合集目录>"
uv run python tools/name_audit.py --dir "<目录>" --fix --level H

uv run python tools/repunct_llm.py --dir "<视频或合集目录>"
uv run python tools/repunct_llm.py --dir "<目录>" --check-only
uv run python tools/trim_tail.py --root "<合集根目录>"
```

## 第三票 / 语义复审 / 分歧分析

```bash
uv run python tools/third_vote.py --dir "<视频目录>" --apply

uv run python tools/review_pass.py --dir "<视频目录>"
uv run python tools/review_pass.py --dir "<视频目录>" --apply

uv run python tools/ab_compare.py --a A.jsonl --b B.jsonl --ai-en subtitle.ai-en.srt --out ab_report.md
```

## 裁决（人工或 LLM 填 decisions）

```bash
uv run python tools/adjudicate.py build --dir "<视频目录>" [--hotwords-file hw.txt]
uv run python tools/adjudicate.py apply --dir "<视频目录>" --decisions decisions.json
```

## 截图 / OCR 确认

```bash
uv run python tools/shots.py --video "<本地视频>" --out "<snap 目录>" --step 5
uv run python tools/ocr_confirm.py --dir "<视频目录>" --max 8 --apply
```

注意：

- `repunct_llm` / `review_pass` / `name_audit` / `trim_tail` / `third_vote` **不在**
  `bili_subs.py` 主命令里，是补跑/复审步骤。
- 所有模型步骤都受 `OPENCODE_GO_API_KEY` 控制；缺 key 会跳过或返回 2。
- 改完字幕记得 `correct_apply --resync-only` 刷新截图索引。
