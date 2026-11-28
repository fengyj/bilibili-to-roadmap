# 坑与状态泄漏

## Cookie / 登录

- **别把 `#HttpOnly_` 行当注释跳过**：Netscape 格式里 HttpOnly cookie（`SESSDATA` 就是）
  写作 `#HttpOnly_.bilibili.com\tTRUE\t/\t…`，它仍是有效数据行。
  解析前先剥掉 `#HttpOnly_` 前缀，否则会“明明给了 SESSDATA 却报缺字段”。
- **`--header "SESSDATA=…; bili_jct=…"` 必须整条用双引号包住**：
  不加引号 shell 会在 `;` 处切断参数，后半截被当成新命令执行。
  稳妥做法是 `--header-file cookie.txt`。
- **cookie 文件里的过期时间不算数**：常见是导出工具写死的 2036 年。真实有效期在服务端，
  退出登录、改密、安全验证、换浏览器登录都会轮换 SESSDATA；判断只看 `nav` 接口。
- `--check-cookie` 返回 2 是确定未登录；返回 3 是网络/VPN 无法确认。
  3 不要当成 cookie 失效，不要急着重导。
- **未登录不要开工**：最高 480P、拿不到 `ai-zh`/`ai-en`、低清 OCR 会把“九寨沟”认成“九容沟”。
  确实匿名跑才加 `--allow-anonymous`；匿名产物也会进索引，之后修好 cookie 要 `--force` 重做。
- **cookie 只用副本**：脚本复制到临时目录再传给 yt-dlp（它会写回文件，可能删掉 SESSDATA）。

## 并发 / 运行环境

- **不要并发跑**：`subtitles/.run.lock` 是互斥锁，第二个进程会直接退出（exit 2）。
  并发会重复下载、互相覆盖 `index.json`，也更容易触发风控。
- Hermes 的终端后端如果是 docker/远程，宿主的 `~/code/bilibili-to-roadmap` 在容器里不存在：
  用 `browser_exec` 执行同一条命令，或把仓库目录映射进容器。
- 不需要 ffmpeg：视频轨、音频轨分开下载，ASR 吃音频轨、OCR 用 PyAV 解码视频轨。
  不要引入 `bv+ba` 合并，容器里通常没有 ffmpeg。

## 状态泄漏 / 重复请求（已踩过）

### 1. 热词表被整条合集共用

旧 `auto_hotwords()` 把生成结果写回 `args.hotwords`，而它自己的“是否已有热词”判断
也读 `args.hotwords`：

```python
if not hotwords_auto or args.hotwords or args.hotwords_file:
    return None
...
args.hotwords = " ".join(words)
```

→ 单进程跑合集时**只有第一条生成热词**，后面每条都被判成“已有热词”，全程共用第一条。
实测：111 条视频只有 16 套热词，其中 82 条整个「国内景区点评」共用「昆明 大理 丽江 曲靖…」。

修法：

- 启动时 `args.hotwords_user = args.hotwords`（用户显式 `--hotwords` 才留）。
- 守卫只看 `hotwords_user` / `hotwords_file`。
- 每条视频进入处理前 `args.hotwords = args.hotwords_user`（复位运行时值）。

自查：比对 `metadata.json` 的 `hotwords`，相同集合条数 > 1 基本就是中招。

### 2. 合集元数据每轮重复补取

空间页 season 列表只给 BV 号，`resolve()` 要逐条 `--dump-json` 补标题/时长
（133 条 ≈ 6 分钟、133 次请求）。旧实现不落盘，每次调用（包括 `--dry-run`）都重来。

修法：`subtitles/.cache/video_meta.json`（bvid→title/duration/ts，TTL 7 天），
并且**只有“补标题”那条路径用薄缓存**（`thin_ok=True`）——真正处理视频时必须拿完整元数据，
否则会误判“无字幕”全走 ASR。日志会打印「缓存命中 N / 需要请求 M 次」。

### 3. 下载阶段日志静默

下载调用带 `--no-progress` 且捕获输出 → 慢速下载 10 分钟日志一行不动，看起来像卡死。
改成 `_download_with_heartbeat()`：每 20 秒写「音频-中 67.9 MB（+16.8）」。

## ASR / 语言

- **ASR 会混进成串英文**：口音/语种误判时中文段里冒出
  `Lookatthestorage.That'swherewewillgo.`。程序化清理（≥8 字母且该段中文 ≥5 字才删，
  保住 OK/GDP/Wi‑Fi），明细写 `_audit/latin_clean.jsonl`。
- **简体/繁体**：whisper 不加提示词会整篇漂成繁体（实测 9 条里有 3 条）。已用
  `initial_prompt="以下是普通话的句子，请用简体中文转写。"` 锁简体；批量跑完仍要抽查
  繁体占比（数“這麼來個們說”这类字），超标就对该条 `--force --collection <合集>` 重跑。
- ASR 同音错字**不保证全部自动修**（华棚沟→毕棚沟、鲁维海→芦苇海 仍可能漏），看
  `_audit/name_audit.md` / `_audit/review.md`，或换 `--model medium` 重跑。
- 合集标题可能是 `默认合集`/空 → 回退成 `系列_<sid>`。

## 风控与交付

- 遇 412 / 访问频繁 / 403 时**别重试刷请求**，停下来报告；重跑会跳过已完成的。
- **“成功”不等于质量步骤都成功**：hardsub/纠错/截图失败会被 catch 掉并继续，仍记入索引。
  报告前抽检 `metadata.hardsub.verdict`、`correction`、`shots`；降级要明确说降级。
- 匿名/低清产物、失败后留下的产物都会进索引；修复后要用 `--force` 重做。
- **改完字幕必须重同步截图索引**：`llm_pass` 是“纠错 + 挑截图”同一次请求返回的，
  `snap/shots.jsonl` 的 `sub_cur/sub_before/sub_after` 和 `shots.md` 的上下文都是纠错前文本。
  管线已内置；手工改过字幕就跑
  `uv run python tools/correct_apply.py --dir "<视频目录>" --resync-only`。
- 回滚只认手工快照 `_audit/snaprev_<时间戳>.srt`，不要依赖会被覆盖的 `subtitle.raw.*`。
