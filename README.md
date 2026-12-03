# bilibili-to-roadmap

把 B 站视频 / 合集批量转成**带时间码的字幕**，给 RAG 用：每条字幕段落都带视频深链，能反查「这句话在视频第几秒」。

- 有 AI 字幕 → 只下字幕，不下视频
- 没字幕 → **只下音频轨**做 ASR → 480p 直链流式探测有没有烧录字幕（只抓 8 帧）
  → 有：下 **720p 一份**（烧录 OCR + 截图检测共用，跑完删）；没有：要截图才下一份 **480p**
  → 任何一条视频最多下载一份视频
- 每处理完一条立刻删除媒体文件，只留字幕与元数据

## B站 cookie（要登录才有的东西）

**放这里**：`~/.cookies/bilibili.txt`（Netscape 格式，权限 600；`--cookies` 可改路径）。
仓库里不要放。Windows 侧路径：`\\wsl.localhost\Ubuntu\home\eric\.cookies\bilibili.txt`。

需要哪些字段（缺 DedeUserID 时 B 站容易判未登录）：

```
SESSDATA      ← HttpOnly，只能在浏览器 DevTools 里复制
bili_jct      ← csrf token
DedeUserID
buvid3
```

两种给法：

```bash
# 1) Cookie-Editor / EditThisCookie 导出 JSON → 自动转 Netscape（补 HttpOnly 前缀、改 600、备份旧文件）
uv run python tools/cookie_import.py --json ~/Downloads/cookies.json

# 2) 从 DevTools 复制整条 Cookie 请求头字符串
uv run python tools/cookie_import.py --header "SESSDATA=...; bili_jct=...; DedeUserID=...; buvid3=..."
```

**处理前先验（第 0 步）**（别信文件里写的过期时间，那是导出工具写死的）：

```bash
uv run python tools/bili_subs.py --check-cookie   # 0=已登录，2=未登录，3=网络无法确认
```

确认未登录时三件事同时变差，所以 `bili_subs.py` 会**以退出码 2 拒绝开工**（`--allow-anonymous` 可强制匿名跑）。
网络/VPN 无法确认登录态时返回 3（`--check-cookie`）或只警告并继续（正常跑），
**不要把网络失败误判成 cookie 失效**。匿名跑出的低清产物也会进索引，之后修好 cookie
要用 `--force` 重做，否则会被当成已完成跳过：

| 影响 | 后果 |
|---|---|
| 清晰度 | 最高只有 480P（852×480）→ `snap/` 截图糊 |
| 字幕 | 无 `ai-zh`/`ai-en` 轨 → 只能 ASR，且失去 ai-en 校对 |
| OCR | 低清帧把“九寨沟”认成“九容沟”，污染地名纠错 |

## LLM（热词 / 纠错 / 复审）

这些步骤需要 `OPENCODE_GO_API_KEY`（环境变量，或写在 `~/.hermes/.env` / `~/.env`）。
默认端点是 `https://opencode.ai/inference/go/openai/v1`，默认模型 `deepseek-v4.1-flash`。
缺 key 时热词/纠错会自动跳过，流程仍会报“成功”——属于**降级**，不是真正跑过纠错。

每条视频的 `metadata.llm_usage` 会分别记录 `hotwords` / `correction` / `total` 的
prompt/completion/total token 与 cost；`logs/download/run-*.log` 也会按条打印，并在末尾汇总。

## 标点：整篇打，段末句号才算真句号

- `asr_funasr.py --punc` 先整篇拼起来打一次标点，再按各段字数切回 → 段末是「。？！」代表句子真的结束，
  「，」是被切开处（自动去掉），没有标点代表下段接着讲。
- 已有字幕重打标点（不动时间码）：
  ```bash
  "${FUNASR_PYTHON:-$HOME/.venvs/asr-test/bin/python}" tools/repunct.py --dir "<合集目录>"
  uv run python tools/correct_apply.py --dir "<视频目录>" --resync-only     # 别忘了刷截图索引
  ```
- 实测张家界 305 段：段末句号 300 → 55（其余是真句末/问号）。

## 英文：真英文保留，粘连碎片才删

| 情况 | 判断 | 处理 |
|---|---|---|
| 有空格、平均词长 ≥3（`That's where we will go.`） | 真英文句子 | 保留，记 `_audit/latin_keep.jsonl` |
| 字母 <8（`OK/GDP/Wi-Fi/SUV/GoPro`） | 正常缩写术语 | 保留 |
| 驼峰单名（`Instagram/Bilibili/WeChat`） | 专名 | 保留 |
| 无空格长串（`Lookatthestorage…`） | ASR 语种误判 | 删除，记 `_audit/latin_clean.jsonl` |
| 空格碎片、平均词长 <3（`G ogo go`） | 误判碎片 | 删除 |

整段是英文（中文 <5 字）不动。

## 流水线顺序与"疑点 → OCR 确认"

```
纠错（模型给 old→new） → 硬校验 → 落盘
疑点（模型只报不改，每块配额 max(2, 5%×块行数)） → 画面 OCR 定向确认 → 命中才改，没命中进 _audit/review.md
截图（最后：模型只给时间轴，上下文按定稿字幕现取）
```
- `llm_pass` 除了 `corrections` 还会输出 `review`（`{line,type,why}`，type 限定 疑似听错/漏字多字/前后矛盾/术语不一致/语义断裂）
- `tools/ocr_confirm.py`：每个疑点在 `t−1 ~ t+4` 抓 3 帧 1080P（远端 seek，不下整片）做 OCR，
  只有「画面上真写着另一种同音写法」才生成候选；没命中不改
- 收益实测：九寨沟极简 3 个疑点 → OCR 命中 0（该段画面无字），全部进 review；这条链路的价值在于
  **不猜**：没有画面证据就不动字幕，避免了模型凭语感改写
- 开关：`--ocr-confirm/--no-ocr-confirm`、`--max-issues 8`

## 烧录字幕（hardsub）作为第三个证据源

画面里烧录的字幕是创作者手写的，比 ASR 准（`二级`/`禾木`/`y 型`/`叠瀑` 都是烧录才对）。

```bash
uv run python tools/hardsub.py --video "<720p 本地文件或直链>" --dir "<视频目录>" --merge --step 0.7
```
- 抽取：多帧投票锁字幕带 + 细条裁剪 + 帧指纹复用 + 默认 step 0.7 / min_span 0.4 实际要求多帧（8 分钟视频约 5 分钟 CPU）
- 证据优先级：官方/ai-zh > **hardsub** > ai-en 译文 > ASR
- 不整行替换（粒度不匹配），而是：① 作 llm_pass 硬证据 ② cue 级同音 diff 出候选 ③ 覆盖低/相似度低进 review

## 重复吐字只按证据合并

`米米 / 隧隧 / 段段 / 毁毁 / 住宿宿` 这类是 ASR 分段拼接残留。**不能全局合并**（会打死
`心心念念 / 一点点 / 前前后后 / 岷山山脉 / 一九九五年`）。规则：
只在模型标了 `漏字多字` 的行（±1 行）上合并，数字/量词/常见叠词有白名单，明细写 `_audit/dedup.jsonl`。

## 纠错的三道保险（都是踩坑后加的）

1. **热词默认加载**：`llm_pass` 不传 `--hotwords-file` 时也会读 `metadata.hotwords` 与 `_audit/hotwords.txt`；
   否则热词为空 → 所有纠正都被"新词无出处"拒掉。
2. **同音判断支持多音字 + 近似音**：`藏` 可读 cang/zang（葬寨→藏寨 要能过）；zh/z、ch/c、sh/s、
   ing/in、eng/en、l/n 互通的近似音也接受，但**降级为 M**（H 只留给热词/ai-en/标题等硬证据）。
3. **一致性清扫 + 英文清理**：一条纠正过了校验，全篇同错写一起改；ASR 语言误判混进来的成串英文
   （`Lookatthestorage…`）按规则删掉（≥8 字母且中文 ≥5 字才删，保住 OK/GDP/Wi-Fi），明细进 `_audit/latin_clean.jsonl`。

## 字幕从哪来：四级分支（按可信度从高到低）

| 情况 | 做法 | 用不用模型 |
|---|---|---|
| ① 官方字幕 / `ai-zh` | **直接当成品**：只下字幕，不下视频、不跑 ASR、不做 OCR | 不用 |
| ② 只有 `ai-en` | 只下音频 → ASR 出稿 → 按需探测/下载硬字幕视频 → **用 ai-en（时间窗对齐）校正**：`llm_pass` 提议（硬校验）→ `correct_apply` 落盘；地名拿不准时再看画面 OCR | 1 次/条 |
| ③ 什么字幕都没有 | ASR + 热词；低清全帧 OCR 默认关（`--ocr` 才开），画面文字证据优先用 720p 硬字幕。有可用硬字幕时纠错默认会跑 | 有硬字幕/ai-en 时 1 次；都没有则 0 次（`--correct-always` 可加 1 次） |

共同点：
- **只要走 ASR，就先做热词预判**（`hotwords_gen.py`，一次调用）
- OCR 只作候选证据（画面字会认错），ai-en 只作译文证据（不是原声）
- 纠错只应用过硬校验的条目（`hotwords / ai-en 文本 / 同拼音 / 漏字修复 / 标题合集专名`），原始稿备份在 `_audit/subtitle.raw.srt`

```bash
# 已经处理过的视频，只想用新拿到的 AI 字幕刷一遍（不下视频）
uv run python tools/bili_subs.py --refresh-subs "百大&超小众景区怎么玩"

# 段末句号：ct-punc 会给每段补「。」，而分段是人造的 → 默认剥掉，--keep-trailing-period 可保留
--keep-trailing-period

--correct / --no-correct          有 ai-en 时是否自动纠错（默认开）
--correct-always                  没有 ai-en 也纠错（多一次模型调用）
--correct-min-level H|M|L         只应用该级别以上（默认 M）
--no-llm-auto                     整条管线不调任何模型（热词/纠错都跳过）
```

## 快速开始（任何 agent / 人都一样）

```bash
uv sync                                   # 建 .venv 并装依赖（首次几十秒）
uv run python tools/bili_subs.py "<合集或视频链接>"
```

已有 venv 时也可以直接：

```bash
.venv/bin/python tools/bili_subs.py "<链接>" [更多链接...]
```

常用参数：

```bash
--out subtitles         # 输出根目录（默认仓库下 subtitles/）
--height 480            # 无烧录字幕时那份视频的高度（只服务截图检测；ASR 用音频轨）
--model small           # faster-whisper 档位：small / medium（地名密集换 medium）
--ocr                   # 低清全帧抽帧 OCR（默认关；画面文字证据优先用 720p 硬字幕）
--no-ocr                # 显式关闭低清 OCR（默认已是关）
--txt                   # 额外输出纯文本（去时间码）
--dry-run               # 只枚举，打印将要处理什么（标注 新/旧）
--reindex               # 只从 metadata.json 重建索引；不处理视频、不访问 B 站
--collection "合集名"    # 单视频链接时强制归入该合集目录（补跑用，不产生第二套结构）
--force                 # 已处理也重做（默认跳过）
--shots-only            # 只给已处理视频补截图，不重跑 ASR/烧录
--max-age-years 3       # 只处理最近 N 年发布的视频（默认 3；0=不限）
--stop-file PATH        # 优雅停止（默认 logs/STOP）：存在则处理完当前条后退出
--sleep-min 10 --sleep-max 20   # 每条之间的随机间隔（防风控）
```

## 合集台账与增量检查

`subtitles/index.json` 已经记了每个合集的来源链接与 BV 列表，`tools/kb_collections.py` 基于它出台账、查新增：

```bash
uv run python tools/kb_collections.py list --md    # 台账 → subtitles/collections.md
uv run python tools/kb_collections.py check        # 每个合集 1 次列表请求，列出新增
uv run python tools/kb_collections.py check --only 海南   # 只查名字含「海南」的合集
```

`check` 会按 3 年规则判断新视频会不会被处理；**退出码 1 = 有新增**，可以直接挂定时任务。

## ASR 引擎（v2：双引擎 + 热词）

```
--engine paraformer   FunASR paraformer-zh（默认）：CPU 13–16x 实时，支持热词，段落带标点
--engine whisper      faster-whisper：多语视频/需要英文时用
--engine both         两个都跑，保留两版原始转写（.engine-paraformer.jsonl / .engine-whisper.jsonl）
--hotwords "九寨沟 箭竹海 …"     直接给热词
--hotwords-file hw.txt          一行一个/空格分隔，支持 # 注释（推荐：同合集共用一份）
--funasr-python PATH            装了 funasr+torch 的解释器（默认 ~/.venvs/asr-test/bin/python
                                 或 $FUNASR_PYTHON；这个 bin/python 是软链，断了只重指软链别重装）
--threads N                     ASR 线程数（默认 min(4, CPU)）
--max-gap 600                   paraformer 切段间隙（毫秒）
--punc / --no-punc              paraformer 段落加标点（默认开）
```

实测（九寨沟极简，486 秒音频，16 线程 CPU，同一段音频）：

| 引擎 | 耗时 | 实时倍率 | 标点/百字 | 地名命中 |
|---|---|---|---|---|
| whisper small（旧默认，2 线程） | 239s | 2.0x | 0.0 | 8/21 |
| whisper small，8 线程 | 123s | 4.0x | 0.0 | 8/21 |
| whisper large-v3-turbo int8 | 162s | 3.0x | 1.6 | 8/21 |
| paraformer-zh | 29s | 16.5x | 9.5 | 11/21 |
| **paraformer-zh + 热词** | **30s** | **16.1x** | **9.5** | **16/21** |

结论：whisper 换大模型救不了中文专名（turbo 仍 8/21），真正的杠杆是中文原生模型 + 热词。
paraformer 的短板是数字输出为中文（“一点七公里”），whisper 输出阿拉伯数字（“1.7公里”）——
双引擎时保留阿拉伯数字，热词与 ai-en 负责纠名。

热词表怎么来：**自动生成，每条视频一份**。`hotwords_gen.py` 把 标题 + 简介 + tags + UP + 合集名
喂给模型（一次约 400 in / 220 out token，实测 5–6 秒），让它按“地名/景点 → 系列名/票务说法 → 菜品物产”
列 30–60 个中文专名，写进 `_audit/hotwords.txt`（含来源注释，可人工增删后复用）。
**不依赖第一遍转写的文本**（否则错字会被自举放大）。

```bash
# 默认开：无字幕、要 ASR 时自动生成，无需任何参数
tools/bili_subs.py "<链接>" --engine paraformer
# 关掉，或改用人工词表（给了 --hotwords-file 就不再自动生成）
--no-hotwords-auto   |   --hotwords-file <合集>/hotwords.txt
```

实测（贵州红阳苗寨 8:56，同引擎同音频 A/B）：带自动热词命中 25 次专名 vs 无热词 23 次；
prompt 补上“系列名/节目名也要列”之后，“闭市旅行 → 避世旅行”这类同音错误从 2 处降到 1 处。
meta 里记 `hotwords_source = llm:title+desc+tags`，`hotwords` 存全表，便于回溯。
每轮结束的 `logs/download/run-*.log` 会打一行汇总：`字幕轨 N / ASR N / 自动热词 N（token in A / out B）/ LLM token in A / out B / $cost / 截图 N 张`；
`logs/download/manifest.jsonl` 每条记录带 status/source/segments/path/degraded/llm_usage，降级条目在汇总里单独计数。

## 截图（信息卡 / 表格 / 地图）

字幕只能覆盖口播，画面里的行程表、站点图、价格表、景区地图是另一类高价值信息。
`tools/shots.py` 与转写同一个流程内跑（复用已下载的视频），默认开启。

```bash
--shots / --no-shots        是否截图（默认开）
--shots-step 5              抽样步长（秒）
--shots-height 1080         截图用高清源上限（默认 1080；0=用已下载的低清视频，更糊）
```

**为什么不用帧差 / SSIM 做主触发**：景区攻略是实拍+航拍+白底卡片混排，镜头一直在动，
帧差和 SSIM 会把每个运镜都当成“画面变化”，触发率接近 100%；PPT 场景的
video-slide-extractor / slide-detect 假设“机位固定 + 讲者小窗”，这里不成立。
真正的判据是“画面里有没有可读的结构化文字”，而管线里本来就有 OCR。

触发逻辑（v2，四道闸）：
1. **检测 OCR 只取中间带**（默认 0.06–0.80）：把底部烧进画面的字幕条和顶部角标排除在识别之外，
   但**不硬裁图**——卡片/地图常压到底边，硬裁会切掉下沿；截图始终保存整帧。
2. **字幕语义先验**（`--srt`）：该时刻 ±4 秒字幕里出现 地图/表格/价格/门票/公里/车点/站点/停车场/
   梯队/行程 等词，prior ≥0.66 就把这一帧列为候选——即使画面文字很少。
3. **版面分**（`layout`）：短标签数量、散布范围、平均长度。地图/示意图的特征不是“字多”，
   而是“很多短标签散开在整幅画面上”。实测九寨沟 06:25 的站点图是**压在虚化实拍上的彩色标签+浅蓝线条**，
   背景根本不是白的 —— 所以原来那套“白底卡片分”判别不了地图，已降级为辅助信号。
4. **高清确认**：弱候选（字幕先验触发但低清 OCR 字少）用 1080p 直链重抓、重新 OCR，
   字 ≥8 或版面分 ≥0.5 才保留，否则丢弃并删图。这一条专门解决“地图字少”的漏检。

去重：8×8 感知哈希，汉明距离 ≤6 视为同图；同卡片 90 秒内且距离 ≤14 也算同一张，保留字最多的帧。

两版对比（同一条视频、同一段音频）：

| 版本 | 张数 | 平均字数 | 抓到的东西 | 耗时 |
|---|---|---|---|---|
| v1（字数+白底卡分） | 16 | 32 | 四大沟图、梯队卡、五花海站点图、停车场图 | 45s |
| **v2（中间带+字幕先验+版面分+高清确认）** | **15** | **38** | 多了三处 v1 完全漏掉的：**包车价格表（中巴 21/23 座 4800/车、大巴 44 座 9600/车、商务小巴 11 座、商务车 7 座）**、天鹅海/草海/剑岩站点列表、1.8KM/1.5KM 距离示意图 | 65s |

两个关键实测发现：
- 07:20 的包车价格表是**压在航拍环岛画面上的半透明浮层**（视觉模型确认过），v1 一个字都没抓到，
  v2 靠“17 个短标签散开 + 版面分 0.97”抓到，OCR 出 84 字。
- 07:30 那张图整幅只有“景区大门 / 1.8KM / 1.5KM / 停车场名”几个字（字少），
  靠字幕先验（prior 0.67）触发 + 1080p 确认留下。

产物：
```
<视频目录>/
  snap/0001_000040.jpg …      截图（整帧，1080p，文件名含时间码秒；不入库，R2 备份）
  snap/shots.jsonl             每行见下
  snap/shots.md                人读索引（时间深链 / 类型 / 字数 / 价值 / 描述）
  metadata.json                shots, shot_step_s, shot_height, vision
```
图片文件（`snap/*.jpg`）不进 git，仓库只保留 `shots.jsonl` / `shots.md`（含远程 URL）；
需要图片本体时从 R2 取。这样 clone 不会拖几百 MB 二进制。
shots.jsonl 字段：`t, file, chars, score（白底卡分）, diag（旧结构分）, layout（版面分）, boxes（文字块数）,
prior（字幕先验）, kw, sub_cur / sub_before / sub_after（上下文字幕）, kind, phash, text, url,
hi_res, frame_wh, vision`

## 截图视觉解读（可选）

OCR 只能拿到“画面上的字”，读不出“这张图对排行程有什么用”。`tools/shots_vision.py`
用视觉模型给每张截图写一段面向旅行规划的 `description`（300–600 字），并打价值分：

```bash
# 先抽 20 张验收（跨视频、按表格/清单/其他分层）
uv run python tools/shots_vision.py --all --sample 20 --dry-run
uv run python tools/shots_vision.py --all --sample 20

# 全量（已有且图片哈希一致的会跳过）
uv run python tools/shots_vision.py --all --concurrency 6

# 正常下载时顺带跑（默认关，会产生 API 成本）
uv run python tools/bili_subs.py "<链接>" --vision --vision-concurrency 4
```

- 默认模型 `gpt-6-luna`；实测 742 张约 **$0.43**，约 16 分钟（并发 6）；
- 价值分 `0` 纯风景/转场、`1` 口播带地名、`2` 清单/地图、`3` 表格/价格/政策/路线图；
- 只写 `description + value + confidence + uncertain`，不存 summary/key_points/visible_text；
- 幂等键 `(image_sha256, model, prompt_version)`，重跑只补没做的；
- 结果写回 `snap/shots.jsonl` 的 `vision` 子对象，并重写 `snap/shots.md`（含完整描述）。

判断一张图值不值得入规划库，看 `vision.value >= 2`；`0/1` 保留但默认不召回。

## 语义 cue 窗口（v3：口播说“看这张图”的地方）

模型（`llm_pass.py`）给出 `llm_shots.json` 后，`shots.py --cues` 会在每个 cue 附近做窗口取样：

```bash
--cues <视频目录>/_audit/llm/llm_shots.json --cue-before 1 --cue-after 6 --max-per-cue 5
```

- 窗口 **[t−1s, t+6s]，步长 0.5s**，一次 seek + 顺序解码（**仍不下整片**）
- 逐帧算中心带（去掉上下 18% 字幕/角标）灰度差 d，切成三种状态：

  | d | 含义 | 处理 |
  |---|---|---|
  | > 25 | 硬切换图 | 新状态，留一帧 |
  | 3.5–25 | 同图加注/箭头/高亮 | 留 **1 张**（最有解释力的那张，d≥8 才算有效加注） |
  | < 1.5 连续 ≥1 秒 | 幻灯片静止 | 留一帧（取静止段中段，避开切换残影） |

- 既**不静止**又没文字/版面分的状态直接丢（实拍运镜），每个 cue 最多 5 张
- 与 OCR 版面路径取**并集**：语义路管“口播提到的图”，OCR 路管“口播没提但画面有大量文字”
- 去重：phash ≤6 / 25 秒内 phash ≤14 / 文本相似度 ≥0.90；`variant` 豁免文本去重（否则加注版会被当成重复）

**分辨率**：默认按 1080P 取直链（`--shots-height 1080`，远端 seek 不增加下载量）。
B 站**未登录**（cookie 过期）时最高只给 480P（852×480），截出来的字会糊、AI 字幕也拿不到——
脚本每轮开头会调 `nav` 接口检查登录态并告警，抓完帧还会打印成品分辨率，`shots.jsonl` 里每张都有 `frame_wh`。

**喀纳斯实测**（模型 4 个 cue，共 6 张）：

| cue | 抓到的东西 | 数量 |
|---|---|---|
| 03:08 | 阿勒泰交通图底图 + 加注版（三条红色箭头指向喀纳斯） | 2 |
| 03:57 | 包车信息：白哈巴 7 座 70 元 / 喀纳斯 32 座 80 元 / 禾木 4-8 座 280 元 | 3 |
| 08:29 | 实拍运镜，无静止段、无文字 → **自动丢弃** | 0 |
| 13:55 | 禾木餐厅价格公示表（700 字 OCR） | 1 |

耗时：4 个 cue 窗口 23–31 秒（远端 1080p，零全片下载）。

## 阶段 3–4：分歧裁决（模型只做选择，不做创作）

```bash
# 1) 生成裁决请求：只含“非一致窗口”+ 机器算出的可疑专名（实测 22 KB，一条视频一次）
uv run python tools/adjudicate.py build --dir "<视频目录>" [--hotwords-file hw.txt]

# 2) 写 decisions.json（人或 LLM 填），再打补丁
uv run python tools/adjudicate.py apply --dir "<视频目录>" --decisions decisions.json
```

decisions.json 只允许三种 op：

```json
{"op":"replace","old":"日泽沟","new":"日则沟","level":"H","evidence":"ai-en 00:32 Rize Valley"}
{"op":"choose","t0":32.0,"t1":40.0,"source":"B","level":"H","evidence":"B 整句更完整"}
{"op":"review","old":"外形","candidates":["Y形","外形"],"why":"ai-en 说 Y shape，但拿不准"}
```

程序强制校验（不靠模型自觉）：`new` 必须来自热词表 / 另一引擎文本 / 同拼音 / 漏字修复；
`choose` 只能整窗采用 A 或 B 原文；`review` 不改正文，只进 `review.md` 且受预算限制
（≤ max(3, 3%×非一致窗口数)）。产出 `patches.jsonl`（每处 old→new→依据→置信度→是否应用）+ `review.md`。

九寨沟极简实测（同一段音频）：
  旧 whisper-only        5/21 地名词表命中、0 标点
  paraformer+热词         16/21
  + 双引擎裁决 8 处补丁    **19/21**（只剩“老虎海/盆景滩”未命中，ai-en 也没提到，视频确实没讲）
  改动构成：4 处 H（日则沟、九寨沟、则查洼寨、天鹅海）+ 4 处 M（树正寨、箭竹海、芳草海 ×2）
  拒绝 0、待确认 1 条（“外形”应为 Y 形，超出自动判定能力）

## 两个引擎的分歧分析（决定何处让模型出手）

```bash
uv run python tools/ab_compare.py --a A.jsonl --b B.jsonl --ai-en subtitle.ai-en.srt --out ab_report.md
```

按 8 秒窗口对齐两版转写，算相似度：≥0.85 一致（不必再看）、0.6–0.85 小异、<0.6 分歧。
输出 `ab_report.md`（分歧窗口 + 同时间窗的 ai-en）+ `ab_report.json`（机器读）。
实测九寨沟极简：61 窗里一致 25（41%）、小异 28、**分歧只有 8 个** —— 也就是后续只把这 8 个窗口
交给模型/OCR，token 成本和误改风险都可控。

## 增量处理（合集有更新时）

`subtitles/index.json` 以 **BV 号**为主键记录处理过的视频（url/标题/时长/段数/来源/路径/处理时间），
`subtitles/index.md` 是人读版表格。所以：

- **重跑同一条合集命令只会处理新增条目**，已处理的直接跳过（日志会写“已处理 6 / 新增 3”）；
- 想强制重做某条：`--force`（会连字幕带 OCR 全部重算）；
- 索引丢了不用慌：`--reindex` 会扫所有 `metadata.json` 重建，不访问 B 站、不重算；
  但 `source_url` / `last_checked` 只能从旧索引沿用，索引完全丢失时这两项无法恢复；
- 判断某个合集有没有更新：看 `index.json` 里 `collections.<up/合集>.last_checked` 和 `bvid_list`，
  重跑一次命令即可（枚举本身很轻，9 条约 20 秒）。

## 专栏文章（B 站 opus）

除了视频字幕，`tools/bili_opus.py` 会抓取指定 UP 的专栏/opus，筛选旅游线路/景点类文章，
按“作者/文章”分目录保存：

```bash
uv run python tools/bili_opus.py --mid 570095551 --out articles --sleep 10   # 开元心旅行
uv run python tools/bili_opus.py --mid 353700880 --out articles --sleep 10   # 自驾攻略
```

默认只导入最近 3 年发布的文章（`--max-age-years 3`，`0` 为不限）；输出目录默认取作者名，
也可用 `--uploader` 指定。

产物：

```text
articles/开元心旅行/
  _catalog.json                 # 抓到的列表（含过滤结果）
  _index.md                     # 人读索引
  <opus_id>_<标题>/
    article.md                  # Markdown（含图片远程链接）
    article.txt                 # 纯文本（RAG 友好）
    metadata.json
    image_urls.json
```

注意：

- 需要有效 cookie；`--check-cookie` 返回 2 时先重导；
- B 站有 509 限流，`--sleep` 不要太小；
- 文章是否入库由外部索引项目负责；schema 扩展见 `docs/data-handoff.md`。

导入本地知识库：

```bash
uv run python tools/import_articles.py
uv run python tools/kb_index.py embed --specs "qwen3-embedding-8b:1024"

# 文章图片：下载 + Luna 描述
uv run python tools/article_images.py --concurrency 4
uv run python tools/import_media.py --embed
```

当前已导入 21 篇 → 42 section / 150 passage。
文章图片 154 张 + 视频截图 742 张统一进 `media` 表（896 条，含描述和 Qwen 1024 向量）。

## 产物结构

**硬约定**：视频根目录只放三类 RAG 可直接吃的东西——`metadata.json`、字幕、`snap/`；
其余（校对参考、OCR、LLM 审计、调试）全部收进 `_audit/`。RAG 索引时只需扫根目录 + `snap/`。

```
subtitles/
  index.json                       # 索引：BV 号 → url/标题/段数/路径/处理时间 + collections 快照
  index.md                         # 索引的人读版（按 up/合集分组的表格）
  <up主>/
    <合集名>/                      # 合集链接才有这一层
      <视频标题>/
        metadata.json              # 唯一元数据：bvid/url/up/时长/字幕来源/截图数/files 清单
        <视频标题>.srt             # RAG 字幕（时间码）
        <视频标题>.jsonl           # RAG 分段，每行 {start,end,text,t,url}
        snap/                      # RAG 截图
          *.jpg                    #   1080p 整帧，文件名含秒数
          shots.jsonl              #   截图索引：t/file/chars/kind/文本/深链/cue 上下文
          shots.md                 #   人读版（时间深链 + 类型 + 打分）
        _audit/                    # 审计与中间产物，RAG 忽略
          subtitle.ai-en.srt       #   B站英文字幕（地名校对参考）
          ocr.txt                  #   抽帧 OCR 文字（60 秒一帧）
          *.engine-*.jsonl         #   双引擎各自的原始转写（不一致性比较）
          <视频标题>.txt           #   --txt 导出的纯文本
          snap_debug.jsonl         #   cue 窗口状态分段决策（每状态 d/静止/字数/去留）
          llm/                     #   LLM 通读产物
            llm_pass.raw.json      #     prompt + 原始回复 + token/成本
            llm_corrections.json   #     纠错提议（含过硬校验结果）
            llm_shots.json         #     截图候选（喂 snap）
            llm_review.md          #     人工复核表（纠错 + 截图，时间可点）
    <视频标题>/                    # 单视频链接走这层
logs/                             # 相对仓库根目录，可 gitignore
  download/
    run-<时间戳>.log               # 每轮明细：枚举/下载/热词 token/ASR 段数与倍速/OCR/截图/失败原因
    manifest.jsonl                 # 一行一条：bvid/title/up/collection/at/status/source/segments/path/degraded/llm_usage
  segments/
    run-<时间戳>.log               # 切分阶段
    manifest.jsonl                 # 每视频：video_id/段数/token/cost/状态
```

单视频链接即使属于某合集，也按 `[up主]/[视频标题]/` 存放，不进合集目录。
目录名有非法字符会替换；同名不同视频追加 ` [BV尾4位]`。

## 知识库切分（`tools/kb_segment.py`）

把字幕转成给 RAG 用的两层语料：**section（章节）→ passage（300–500 字检索段）**。
切分默认用 `deepseek-v4.1-flash`（OpenCode Go，`OPENCODE_GO_API_KEY`）；
向量化模型另行选择（例如 Qwen embedding），两者不要混用。

```bash
# 先看会处理什么
uv run python tools/kb_segment.py --dry-run --limit 3

# 处理一条 / 前两条 / 全部
uv run python tools/kb_segment.py --bvid BV1boxD64E1Y
uv run python tools/kb_segment.py --limit 2
uv run python tools/kb_segment.py

# 已切分的默认跳过；重做加 --force
uv run python tools/kb_segment.py --bvid BV1boxD64E1Y --force
```

输出是**中间结果**，镜像 `subtitles/`；`derived/` 表示“从字幕派生、尚未建最终索引”，
最终索引在 `knowledge/`（`tools/kb_index.py` 建库/检索）。完整设计见 [`docs/rag.md`](docs/rag.md)。
`knowledge/*.db` 和 `export/` 是本地/对象存储产物，**不入 Git**；生产导入见
[`docs/data-handoff.md`](docs/data-handoff.md) 和 [`docs/knowledge-schema.sql`](docs/knowledge-schema.sql)。

```
derived/segments/
  index.json                 # 按 BILI:{bvid} 记录 source_hash / 模型 / 段数 / token / 状态
  <up主>/<合集>/<视频>/
    segments.json            # 嵌套 sections + passages（带 video_id/start/end/url）
    passages.jsonl           # 扁平 passage，可直接喂 FTS/向量库

logs/segments/
  run-<时间戳>.log           # 本阶段明细
  manifest.jsonl             # 每视频：video_id / 段数 / token / cost / 状态
```

每个视频的唯一标识是 `video_id = BILI:{bvid}`；passage 另有 `(video_id, passage_id)`。

- `raw_text` 是原始字幕拼接，`clean_text` 是模型轻微顺句后的版本；
- passage 不再单独生成 title/summary，`passages.jsonl` 里用 `section_title`/`section_summary` 即可；
- 数字/文本相似度校验不过时，`clean_text` 回退 `raw_text`，并写 `fallback-raw` 警告；
- `--passage-min/max`、`--single-passage-max` 可调段落长度；
- 失败记录会写进 `index.json`，修好后直接重跑，已成功的会跳过。

## RAG 用法

完整设计、运维与常见问题见 [`docs/rag.md`](docs/rag.md)，评估报告见 [`docs/rag-eval-report.md`](docs/rag-eval-report.md)。
给外部索引/发布项目的数据契约见 [`docs/data-handoff.md`](docs/data-handoff.md)：

```bash
# 导出可发布包（向量不重新生成；媒体默认只带 value >= 2）
uv run python tools/export_bundle.py --out export/knowledge-20261126
# 需要全部媒体（含 value 0/1）时：
# uv run python tools/export_bundle.py --out export/knowledge-20261126 --min-media-value 0
```

`*.jsonl` 每行就是一个 chunk，`url` 是可直接点开的深链（`...?t=123` → 第 123 秒）：

```json
{"start": 104.2, "end": 110.8, "text": "五花海黄湖栈道一共是1.7公里", "t": 104, "url": "https://www.bilibili.com/video/BVxxxxxxx?t=104"}
```

索引时把 `url` 一起写进文档元数据，回答里就能给出「详见视频第 1:44」。

## 依赖与网络

- Python 3.10+，`uv sync` 会装 `yt-dlp` / `faster-whisper` / `av==16.0.0` / `rapidocr-onnxruntime` / `pillow` / `numpy`
- **不需要 ffmpeg**：视频轨、音频轨分开下载，ASR 吃音频轨、OCR 用 PyAV 解码视频轨
- B 站访问需要**关闭 VPN**（国内直连）；trip/海外源才需要开
- `ai-zh` 字幕需要 cookie：`~/.cookies/bilibili.txt`（Netscape 格式，第一行 `# Netscape HTTP Cookie File`）。
  脚本每次都复制一份临时副本用，不会写坏主文件
- 首次 ASR 会从 `hf-mirror.com` 下载模型到 `~/.cache/fw`（small ≈ 480 MB）

## 换一个 agent / 换一台机器跑之前，先过这张清单

1. **Python 版本**：`.python-version` 固定 3.12，用 `uv sync`（`av` 等是二进制包，3.13/3.14 可能没有轮子）。不要用系统 python 或全局装的 yt-dlp。
2. **只在宿主跑**：容器/远程后端的 agent 看不到 `~/code`，要么在宿主机执行，要么把仓库映射进容器。
3. **VPN 必须关**：开着 VPN 访问 B 站常 412/超时；报 `HTTP Error 412` 时先查这个。
4. **cookie**：`~/.cookies/bilibili.txt` 需要 `SESSDATA`（否则 AI 字幕不可见，全部退化成 ASR，速度慢 5–10 倍）。脚本启动会打印这条警告。
5. **不要并发跑**：`subtitles/.run.lock` 是互斥锁，第二个进程会直接退出（exit 2）。两个 agent 同时跑会重复下载、互相覆盖 `index.json`。
6. **不要随手 `--force`**：默认跳过已处理的；`--force` 会重算整条（20 分钟视频 ≈ 10 分钟 ASR）。
7. **模型缓存**：`~/.cache/fw` 已有 small 模型（464 MB）。换了 HOME 会重新下，可用 `FW_CACHE_DIR` 指到本地已有目录。

## 临时文件与清理（默认全自动）

- 视频/音频下到系统临时目录的 `bili_xxxx/`，处理完在 `finally` 里整目录删除 —— 仓库里永远只有字幕，
  实测跑完 9 条后临时目录 0 残留、仓库 0 个 mp4/m4a。
- cookie 副本 `bili_ck_<pid>.txt`（600 权限）整轮只建一份，进程退出时**先覆写再删除**（`atexit` + SIGTERM/SIGHUP 处理）。
- OCR 抽帧临时图 `ocr_<pid>.jpg` 在抽帧结束后立刻删除。
- 被 `kill -9` / 断电等异常中断时可能留下上述文件，下次启动会自动清理超过 6 小时的残留（`prune_temp`，会打出“清理了 N 个”）。
- 想保留媒体调试用 `--keep-media`（此时 `bili_xxxx/` 目录会留下，脚本结束不会删）。

## 已知边界

- 合集枚举取决于链接形态：合集（collection）、系列（series）、多 P（`?p=`）、收藏夹都能枚举，具体见 `logs` 里的枚举输出
- 多 P 视频会处理成 `<up主>/<视频标题>/P1-xxx/`，每个分 P 一个目录
- 标题里非法字符（`/ \ : * ? " < > |`）替换为 `_`，超长截断 80 字符
- 被风控（412 / 访问频繁）时脚本**停止**而不是硬刷，已完成的保留，重跑会跳过已完成
- ASR 的专有名词错字（同音字）不会自动修：看 `ocr.txt` 对照，或换 `--model medium` 重跑那一条
