# AGENTS.md — bilibili-to-roadmap

给任何 AI agent（OpenCode / Codex / Copilot / Claude Code / Hermes）看的操作说明。
**唯一可执行的入口是命令，不是技能文件**：所有逻辑都在 `tools/bili_subs.py`，文档只是说明书。

## 这个仓库做什么

B 站视频 / 合集 → 带时间码的字幕（RAG 用）：`subtitles/<up主>/<合集>/<视频标题>/<视频标题>.srt`。
规则与产物结构见 `README.md`。

**本仓库只生成数据，不实现生产索引服务**：生产 D1 / Vectorize / Worker / 发布在另一个项目。
数据契约见 `docs/data-handoff.md`，schema 见 `docs/knowledge-schema.sql`。
生产分词用 **bigram**，向量用 **qwen3-embedding-8b @1024**；jieba 只做本地对照。
`knowledge/*.db`、`export/`、`*.npz` 等二进制产物**不入 Git**，放 R2/S3/Releases。

## 执行任务时怎么做

1. 用户给的是 **B 站链接**（合集或单视频）时，直接跑：

   ```bash
   uv sync                                     # 首次
   uv run python tools/bili_subs.py "<链接>"
   ```

   不要自己去写下载/转写脚本，也不要手工调 yt-dlp —— 脚本已经处理了：字幕优先、
   无字幕则只下音频 → ASR → 480p 直链流式探测硬字幕 → 有则下 720p 一份（OCR+截图共用）、
   无则按需下一份 480p（仅截图检测）；处理完删除媒体、幂等跳过、限速。

2. 跑完只报告三件事：**成功/跳过/失败各几条**、失败原因、产物根目录。不要复述日志全文。

3. 需要核对时看 `logs/download/run-*.log`、`logs/download/manifest.jsonl` 和 `subtitles/**/metadata.json`。
4. 想知道已下载合集有没有新视频：`uv run python tools/kb_collections.py check`
   （每个合集 1 次列表请求；有新增时退出码 1）。

## 硬规则（改代码或手工操作时也不要违反）

- **开工前先验 cookie**：`uv run python tools/bili_subs.py --check-cookie` 返回 0 才能确认已登录。
  返回 2 是未登录；返回 3 是网络/VPN 无法确认，不是 cookie 失效，先查网络、别急着重导。
  未登录只会得到 480P：截图糊、OCR 认错字、还拿不到 ai-zh/ai-en 字幕。已内置为默认拦截（`--allow-anonymous` 可绕过）。
- **一条一条处理**，处理完删除视频/音频文件，仓库里只留字幕与元数据（避免磁盘压力和风控）。
- **有 AI 字幕就不下视频**；必须 ASR 时**只下音频**，视频按需且最多一份（有硬字幕=720p，无=480p 仅截图）。
- 字幕来源按可信度取：官方/`ai-zh` → 直接用；只有 `ai-en` → ASR 出稿后**必须**用它纠错；
  都没有 → ASR（默认 Fun-ASR-Nano）+ 热词；低清全帧 OCR 默认关（`--ocr` 才开），画面文字证据优先用 720p 硬字幕。
  只要走 ASR 就先做热词预判（管线内置，别手工跳过）。
- **“成功”不等于质量步骤都成功**：hardsub/纠错/截图失败会被 catch 掉并继续，仍记入索引。
  报告前抽检 `metadata.degraded`、`metadata.hardsub.verdict`、`correction`、`shots`；
  降级要明确说降级（日志汇总也会写「成功 N（其中降级 M）」）。
- **不合并、不转码**：不要引入 ffmpeg 依赖（音频轨/视频轨分开下载即可）。
- **幂等**：已有 `<视频标题>.srt` 且 `metadata.json` 的 bvid 一致 → 跳过。
- **只导入近 3 年**：`bili_subs.py` / `bili_opus.py` 默认 `--max-age-years 3`
  （视频按发布日期、文章按 `publish_time`），更早的直接跳过；要补历史才用 `0`。
- **遇风控就停**：412 / 访问频繁 / 403 → 停止后续处理并报告，不要重试刷请求。
- **cookie 只用副本**：永远复制一份到临时目录再传给 yt-dlp（它会写回文件，可能删掉 SESSDATA）。
- 命名规则：非法字符替换为 `_`、截断 80 字符、单视频链接不进合集目录（见 README）。

## 环境

- Python 3.10+，依赖见 `pyproject.toml`（`uv sync` 安装；用 `uv run python`，不要用系统 `python3`；
  `repunct.py` 例外，用 funasr 解释器 `~/.venvs/asr-test/bin/python`）
- B 站需关闭 VPN；`ai-zh` 字幕需要 `~/.cookies/bilibili.txt`
- 热词/纠错/复审需要 `OPENCODE_GO_API_KEY`（环境变量或 `~/.hermes/.env` / `~/.env`）；缺 key 会跳过，属于降级
- 不要并发跑：`subtitles/.run.lock` 互斥，第二个进程会 exit 2
- 不需要 ffmpeg

## 其他 agent 的入口文件

规则只在 `AGENTS.md` + `README.md` 写一遍，下面这些都只是薄壳入口（别在里面重复规则）：

| agent | 入口文件 |
|---|---|
| opencode / Codex / Amp / Jules 等（AGENTS.md 标准） | `AGENTS.md` |
| GitHub Copilot | `.github/copilot-instructions.md` |
| Claude Code | `CLAUDE.md` |
| Gemini CLI | `GEMINI.md` |
| Cursor | `.cursor/rules/bilibili-to-roadmap.mdc` |
| Hermes | `.hermes/skills/bilibili-to-roadmap/SKILL.md`（**项目级**，随仓库走） |

Hermes 原生支持仓库内技能：它会扫描 `./.hermes/skills`（以及 `./.agents/skills`），
但出于安全默认不加载**未经信任**的项目。克隆后在本仓库根执行一次即可，之后不需要任何用户级安装：

```bash
hermes skills trust          # 信任当前仓库，写入 ~/.hermes/config.yaml 的 skills.trusted_project_dirs
hermes skills list           # 应能看到 bilibili-to-roadmap ... project / local / enabled
```

注意两点：
- 项目级技能**只在 Hermes 以该项目为工作目录时生效**（`cd` 进仓库再启动，或 agent 在该仓库内运行）。
- 不要再用 `ln -s` 装到 `~/.hermes/skills/`：那是用户级/机器级安装，和“随仓库分发”冲突。

其他 agent 都不读 `.hermes/`，所以那边只放 Hermes 专用的注意事项，通用规则一律指向本文件。
