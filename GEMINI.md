# GEMINI.md — bilibili-to-roadmap

规则与流程以 **`AGENTS.md`** 为准（产物结构/参数见 `README.md`），本文件只是入口。

```bash
uv sync
uv run python tools/bili_subs.py "<B站合集或单视频链接>"
```

- 入口是 CLI，不要自己实现下载或转写。
- 逐条处理、完即删媒体、遇 412/风控停止。
- 产物：`<视频>/metadata.json`、`<视频>/<标题>.srt|.jsonl`、`<视频>/snap/`；审计产物在 `_audit/`；日志在 `logs/download/`、切分日志在 `logs/segments/`（不入库）。
