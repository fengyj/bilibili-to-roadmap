# 执行细节：字幕分支、流水线、截图、增量

主入口仍是：

```bash
uv run python tools/bili_subs.py "<合集或单视频链接>"
```

## 1. 字幕来源分支

1. **官方字幕 / `ai-zh`**：直接当成品。只下字幕，不下视频、不跑 ASR/OCR。
2. **只有 `ai-en`**：只下音频 → 自动热词 → paraformer ASR → 480p 直链流式探测硬字幕。
   - 有硬字幕：下 720p 一份，烧录 OCR 与截图检测共用，跑完删除。
   - 无硬字幕：截图需要时才下一份 480p，仅用于检测；成品帧走远端 1080p 直链。
   - 再用 `ai-en` 按时间窗对齐做一次纠错（`llm_pass` → `correct_apply`），原稿备份在
     `_audit/subtitle.raw.srt`。
3. **什么字幕都没有**：同上走 ASR。
   - 低清全帧 OCR **默认关**，只有 `--ocr` 才打开；画面文字证据优先用 720p 硬字幕。
   - 有可用硬字幕时纠错默认会跑；既无 `ai-en` 又无硬字幕时，才需要 `--correct-always`。

共同点：

- 只要走 ASR，就先做热词预判（`hotwords_gen.py`，一次调用）。
- OCR 只作候选证据；`ai-en` 只作译文证据，不是原声。
- 纠错只应用过硬校验的条目，见 `corrections.md`。
- 每条处理完删除视频/音频；已存在且 bvid 一致则跳过；条间默认随机 10–20 秒。
- 遇 412 / 访问频繁 / 403 停止，不重试刷请求。

## 2. 自动流水线

```
枚举
  → 字幕来源分支
  → 数字规范（write_outputs 内，num_norm）
  → hardsub（有则；见 hardsub.md）
  → 纠错（llm_pass → correct_apply）
  → 硬字幕候选 / third_vote
  → 疑点（llm_pass 产出 review）→ OCR 定向确认（ocr_confirm）
  → 截图（shots，必须最后）
```

注意顺序：

- `num_norm` 在写盘时执行，**在纠错之前**；手工后处理不要再重复跑。
- 截图必须最后，因为 `llm_shots.json` 只给行号/时间，字幕上下文要按定稿 srt 现取。
- `repunct_llm` / `review_pass` / `name_audit` / `trim_tail` **不在主命令里**，见
  `commands.md` 与 `corrections.md`。

## 3. 疑点与 OCR 定向确认

- `llm_pass` 除 `corrections` 外还输出 `review`：`{line, type, why}`。
- `type` 限定：疑似听错 / 漏字多字 / 前后矛盾 / 术语不一致 / 语义断裂。
- **只报不改**：禁止给新写法，改写属于创作。产出 `_audit/llm/llm_issues.json`。
- `tools/ocr_confirm.py` 对每个疑点在 `[t−1, t+4]` 抓 3 帧 1080P（远端 seek）：
  - 画面文字与该行做同音/近音比对；
  - `old` 必须真出现在该行，`new` 该行不能有，才生成候选；
  - 命中才改，没命中只写 `_audit/review.md`。没确认就不改。
- 开关：`--ocr-confirm/--no-ocr-confirm`（默认开）、`--max-issues 8`。
- 疑点配额按块给：`max(2, 5%×块行数)`。

## 4. 截图（信息卡/表格/地图）

`--shots` 默认开，产物落 `snap/`（图 + `shots.jsonl` + `shots.md`）。触发不用帧差/SSIM
（实拍运镜会让它们全部触发），用四道闸：

1. **检测 OCR 只取中间带**（默认 `--detect-crop 0.06,0.80`），避开底部字幕条和顶部角标；
   截图仍保存整帧，不硬裁。
2. **字幕语义先验**（`--srt`）：该时刻 ±4 秒字幕出现 地图/表格/价格/门票/公里/车点/站点/
   停车场/梯队/行程 等词，prior 高就列为候选。
3. **版面分 layout**：短标签数量、散布范围、平均长度。地图/示意图的特征是
   “很多短标签散开”，不是“字多”。
4. **高清确认**：弱候选用 1080p 直链重抓、重新 OCR，字 ≥8 或 layout ≥0.5 才保留。

语义 cue 窗口（`--cues <视频>/_audit/llm/llm_shots.json`）：

- 窗口 `[t−1, t+6]`，步长 0.5s；
- 按中心区灰度差切状态：换图 `d>25` / 加注 `3.5–25` / 静止 `<1.5 持续`；
- 每个状态留一帧，加注只留 1 张；既不动又没文字的实拍状态直接丢；
- 与 OCR 版面路径取并集；去重见 `shots.py` 的 phash / 文本相似度规则。

高清帧走 `yt-dlp -g` 直链 + PyAV HTTP Range 远端 seek，不下整片。
给 CDN 带 Cookie 头会被拒 HTTP 400，只发 UA + Referer。

## 5. 刷新、增量、补截图、优雅停止

```bash
# 只下 AI 字幕刷新已有产物（不下视频、不跑 ASR）
uv run python tools/bili_subs.py --refresh-subs "合集名或目录"

# 只重建索引（本地，不访问 B 站）
uv run python tools/bili_subs.py --reindex

# 只补截图（已处理过的视频）
uv run python tools/bili_subs.py --shots-only "<链接>"

# 处理完当前条后退出：创建 logs/STOP（或 --stop-file 指定文件）
touch logs/STOP
```

`--refresh-subs` 分支：

- 有 `ai-zh`：直接替换字幕，原稿备份 `_audit/subtitle.raw.*`，重同步截图索引。
- 只有 `ai-en`：用它纠错现有 ASR 稿（`llm_pass` + `correct_apply`，含剥段末句号与索引重同步）。
- 两者都没有：只做段末句号整理 + 索引重同步。

增量：`subtitles/index.json` 以 BV 号为主键；重跑同一合集只处理新增条目。
索引丢了用 `--reindex` 从 `metadata.json` 重建；视频与合集分组可重建，
`source_url` / `last_checked` 只能从旧索引沿用。

## 6. 产物与 RAG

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
`url = https://www.bilibili.com/video/<BV>?t=<秒>`。把 `url` 一起写进向量库元数据，
回答时就能给出「详见视频第 1:44」。

## 7. 报告与验收

跑完只报告：成功/跳过/失败条数、失败原因、产物根目录。不复述日志。

**“成功”不等于质量步骤都成功**：`process()` 对 hardsub、纠错、截图的异常大多是
catch + log 后继续，仍会写索引并返回 ok。报告前抽检：

- `metadata.degraded`：非空就是有步骤失败（`hardsub-failed` / `hardsub-bad-ocr` /
  `correction-failed` / `shots-no-video` / `shots-failed`）。
- `metadata.hardsub.verdict`：`bad-ocr` 才是降级；`no-hardsub` 是正常无硬字幕。
- `metadata.correction.applied`：没有 key 或没有证据时会为 0。
- `metadata.shots`：0 张不一定是错，但要能解释。
- 主循环汇总会写「成功 N（其中降级 M）」；匿名/低清产物也会进索引，之后修好 cookie 要用 `--force` 重做。
