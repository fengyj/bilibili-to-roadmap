---
name: bilibili-to-roadmap
displayName: Bilibili to Roadmap
description: "B站视频/合集 → 带时间码字幕 + 语义截图（RAG）。批量、增量、完即删媒体。"
version: 1.2.0
author: Eric Feng
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [bilibili, subtitle, asr, ocr, rag, collections]
    related_skills: [bilibili-video-text, shijian-trip-plan-maker]
---

# B站视频/合集 → 字幕（RAG 用）

把一条 B 站**合集链接**或**单视频链接**里的视频逐个转成带时间码的字幕：
合集落到 `subtitles/<up主>/<合集>/<视频标题>/`，单视频落到 `subtitles/<up主>/<视频标题>/`。
每条处理完立即删除媒体文件，只留字幕、截图与元数据。

> 职责边界：本 skill 负责**批量 CLI、目录约定、增量/停止/截图**；更细的抓源/ASR/OCR 小抄
> 另见 `bilibili-video-text`（若已安装）。本仓库的 `references/` 仍保留自包含版本，
> 便于仓库单独分发。

**主入口是一条命令**，不要自己写下载/转写逻辑：

```bash
# 在仓库根目录执行（路径按你的克隆位置改）
uv sync                                  # 首次
uv run python tools/bili_subs.py "<链接>"
```

后处理脚本（`repunct_llm` / `review_pass` / `name_audit` 等）**不在主命令里**，
见 `references/commands.md`，不要声称主命令已经做过它们。

## When to Use

- 用户给 B 站合集链接，要里面的**全部字幕**（RAG、知识库、检索、二次加工）。
- 用户给单条 B 站视频链接，要字幕文件。
- 字幕要能反查到「这句话在视频第几秒」。

## 不要用

- 用户要把视频做成 trip 计划 → 用 `shijian-trip-plan-maker`。
- 用户只想看某个视频讲什么（一次性的）→ 直接下字幕读，不必建目录结构。
- 用户要视频文件本身 → 这是别的事。

## 0. 开工前

```bash
uv run python tools/bili_subs.py --check-cookie   # 0=已登录，2=未登录，3=网络无法确认
```

- 返回 2：不要开工，先修 cookie。未登录只有 480P，拿不到 `ai-zh`/`ai-en`，
  低清 OCR 还会把“九寨沟”认成“九容沟”。（`--reindex` 是本地重建，不检查 cookie。）
- 返回 3：网络/VPN 问题，**不是 cookie 失效**，不要急着重导。
- 确实要匿名跑（接受低清）才加 `--allow-anonymous`；匿名产物会进索引，
  之后修好 cookie 要用 `--force` 重做。
- 需要 LLM 的步骤（热词/纠错/复审）读 `OPENCODE_GO_API_KEY`
  （环境变量或 `~/.hermes/.env` / `~/.env`）。缺 key 会跳过并仍报“成功”，属于降级。
- 不要并发跑：`subtitles/.run.lock` 互斥，第二个进程会 exit 2。

cookie 怎么来/放哪/怎么修见 `README.md` 的「B站 cookie」一节。

## 它会做什么

1. 枚举：`--flat-playlist` 拿合集/系列/多P/单视频的全部条目。
2. 官方/`ai-zh` 字幕 → 直接当成品，只下字幕，不下视频、不跑 ASR/OCR。
3. 只有 `ai-en` → 只下音频 → 自动热词 → paraformer ASR → 480p 流式探测硬字幕；
   有硬字幕下 720p 一份（OCR + 截图共用），没有则按需下 480p（仅截图检测）→
   再用 `ai-en` 做一次纠错。
4. 什么字幕都没有 → 同上走 ASR；低清全帧 OCR **默认关**（`--ocr` 才开），
   画面文字证据优先用 720p 硬字幕；有可用硬字幕时纠错默认跑。
5. 写 `metadata.json`（bvid/url/up/时长/来源/files/hardsub/shots…）。
6. 删除媒体；已存在且 bvid 一致则跳过；条间随机 10–20 秒；遇 412/风控即停。
7. 维护 `subtitles/index.json` + `index.md`，重跑同一合集只处理新增条目。

支持优雅停止：创建 `logs/STOP`（或 `--stop-file` 指定文件，与 `--log-dir` 无关），
处理完当前条后退出。

## 产物与 RAG

```
subtitles/<up主>/<合集>/<视频标题>/
  metadata.json  <视频标题>.srt  <视频标题>.jsonl   ← 根目录只放 RAG 三件套
  snap/*.jpg + shots.jsonl + shots.md                ← RAG 截图
  _audit/ …                                          ← 审计，RAG 忽略
subtitles/<up主>/<视频标题>/…                         ← 单视频链接
logs/download/run-*.log  logs/download/manifest.jsonl
logs/segments/run-*.log  logs/segments/manifest.jsonl
```

`.jsonl` 每行一个 chunk：`{start,end,text,t,url}`，
`url = https://www.bilibili.com/video/<BV>?t=<秒>`。
把 `url` 一起写进向量库元数据，回答时就能给出「详见视频第 1:44」。

## 常用参数

```
--height 480      无硬字幕时那份视频的高度（只服务截图检测；ASR 用音频轨）
--model small     small/medium（地名密集换 medium）
--ocr             低清全帧抽帧 OCR（默认关；画面文字证据优先用 720p 硬字幕）
--txt             额外输出纯文本
--dry-run         只枚举（标注 新/旧）
--reindex         只重建索引；不处理视频、不访问 B 站
--collection "合集名"  单视频补跑时强制归入该合集
--force           已处理也重做
--refresh-subs "合集名"  只下 AI 字幕刷新已有产物（不下视频）
--shots-only      只给已处理视频补截图
--stop-file       优雅停止标记文件（默认 logs/STOP，与 --log-dir 无关）
--sleep-min/max   条间间隔
```

完整参数与后处理命令见 `references/commands.md`。

## 流水线

```
枚举 → 字幕来源分支 → num_norm → hardsub(有则) → 纠错 → 硬字幕候选/第三票
     → 疑点 OCR 确认 → 截图
```

- `num_norm` 在写盘时执行，**在纠错之前**；手工后处理不要再重复。
- **截图必须最后**：字幕上下文要按定稿 srt 现取。
- 疑点只报不改；`ocr_confirm` 没命中画面证据就只进 `_audit/review.md`。

细节：`references/execution.md`。

## 报告与验收

跑完只报告：成功/跳过/失败条数、失败原因、产物根目录。不复述日志。

**“成功”不等于质量步骤都成功**：hardsub/纠错/截图失败会被 catch 后继续，仍写索引。
报告前抽检：

- `metadata.degraded`：非空就是有步骤失败（`hardsub-failed` / `hardsub-bad-ocr` /
  `correction-failed` / `shots-no-video` / `shots-failed`）。
- `metadata.hardsub.verdict`：`bad-ocr` 才是降级；`no-hardsub` 是正常无硬字幕。
- `metadata.correction.applied`：没有 key/证据时为 0。
- `metadata.shots`：0 张不一定是错，但要能解释。
- 主循环汇总会写「成功 N（其中降级 M）」；匿名/低清产物之后要用 `--force` 重做。

## 参考（按需读取）

- `references/execution.md`：字幕分支、流水线、OCR 确认、截图、刷新/增量/停止。
- `references/hardsub.md`：烧录字幕证据、调参、质量闸、第三票、分辨率与速度。
- `references/corrections.md`：纠错、热词、重复吐字、专名扫描、英文、标点、语义复审。
- `references/pitfalls.md`：cookie、并发、状态泄漏、重复请求、语言/风控坑。
- `references/commands.md`：完整参数与后处理命令速查。

通用规则仍以仓库根的 `AGENTS.md` + `README.md` 为准；本 skill 是执行入口和细节索引。
