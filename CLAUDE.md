# CLAUDE.md — bilibili-to-roadmap

本仓库的 agent 规则只写在一个地方：**`AGENTS.md`**（另有产物结构与参数说明在 `README.md`）。
先读这两份，不要在本文件里找规则。

最快路径：

```bash
uv sync
uv run python tools/bili_subs.py "<B站合集或单视频链接>"     # 字幕优先；无字幕则只下音频 ASR + 按需 480/720p 视频做截图/硬字幕
```

- 不要自己写下载/转写脚本，也不要手工拼 yt-dlp 命令。
- 逐条处理、处理完删媒体、遇风控即停；产物布局：根目录 `metadata.json` + 字幕 + `snap/`，其余进 `_audit/`。
- 跑完只报告成功/跳过/失败条数、失败原因、产物根目录。
