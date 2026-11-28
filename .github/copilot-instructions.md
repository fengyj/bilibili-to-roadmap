# Copilot instructions — bilibili-to-roadmap

把 B 站视频/合集转成带时间码字幕（RAG 用）。**先读 `AGENTS.md` 和 `README.md`，规则只在那边写一份。**

快速做法：

```bash
uv sync
uv run python tools/bili_subs.py "<B站合集或视频链接>"
```

- 不要自己写下载/转写脚本，也不要手工拼 yt-dlp 命令：脚本已处理字幕优先、无字幕则只下音频 ASR、按需 480/720p 视频做截图/硬字幕、处理完删媒体、幂等、限速。
- 产物：`subtitles/<up主>/<合集>/<视频标题>/`，含 `.srt` + `.jsonl`（带视频深链）+ `metadata.json`。
- 一次性处理，逐条下载、逐条删除，不要在仓库里留视频。
- 遇 412/风控直接停止并报告，不要重试。
- 跑完只报告成功/跳过/失败条数与产物根目录。
