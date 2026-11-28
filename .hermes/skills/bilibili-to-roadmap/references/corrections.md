# 纠错、专名、英文、标点、语义复审

## 1. LLM 纠错链路

- 模型只提议，`correct_apply` 只应用过硬校验的条目。
- 证据优先级：热词表 / `ai-en` 文本 / 同拼音 / 漏字修复 / 标题合集专名。
- 原始稿备份在 `_audit/subtitle.raw.srt|jsonl`。
- 有 `ai-en` 或可用硬字幕时，纠错默认跑；都没有时需要 `--correct-always`。
- 缺 `OPENCODE_GO_API_KEY` 时 `llm_pass` 返回 2，管线只记日志并继续——属于降级。
- 纠错默认做**一致性清扫**：一条 `old→new` 过了硬校验后，全篇剩余同错写一起改；
  `--no-sweep` 可关。
- 同拼音校验用多音字集合：`lazy_pinyin('藏')` 默认给 `cang`，`藏寨/葬寨` 会被判成不同音；
  逐字取 `heteronym=True` 求交集。近似音（zh/z、ch/c、sh/s、ing/in、eng/en、l/n）
  命中时**级别降 M**，H 只留给硬证据。

### 不要反复重跑纠错

每一轮 `correct_apply` 都会把当前版本备份成 `_audit/subtitle.raw.*` 并覆盖上一份。
拿不同轮次的备份来回滚，修好的地方会被翻回错写（实测：宗喀巴→中哈巴、大柴旦→大彩蛋）。

正确做法：

- 每条视频的纠错**只跑一遍**：`llm_pass` → apply M → `--from-blocks` 重算 → apply H。
  `num_norm` 已在写盘时做过，不要再重复。
- 重审前先 `cp 字幕 _audit/snaprev_<时间戳>.srt`。回滚只认快照，不要依赖 `subtitle.raw.*`。
  仓库里没有自动生成 `snaprev_*` 的工具，这步要手工做。
- 再跑前先确认“这一轮要解决什么”，跑完核对样例；不要连续跑三轮。

## 2. 热词

- 只要走 ASR，就先自动生成热词（`hotwords_gen.py`，标题 + 简介 + tags + UP + 合集名），
  一次调用，落 `_audit/hotwords.txt`。
- `llm_pass` 默认读 `metadata.hotwords` + `_audit/hotwords.txt`；没有显式给
  `--hotwords-file` 也不会为空。
- `--hotwords-file` 优先，且给了就不再自动生成。
- `--no-llm-auto` 同时关闭自动热词与纠错（整条管线不调模型）。
- 热词表必须**每条视频独立**。旧实现把生成结果写回 `args.hotwords`，导致整条合集共用
  第一条的词表；详见 `pitfalls.md` 的“状态泄漏”。
- 不要预设 `ai-en` 有错：B 站英文字幕对专名相当准（`Honghua Lang` = 红花郎，
  错的是 ASR 的“红花囊”）。它是最强纠错依据；只有英文自相矛盾/与画面冲突/断句错乱才降级。

## 3. 重复吐字只按证据合并

ASR 分段拼接会吐出相邻重复字。**不要全局无脑合并**——会打死正常叠词和数字：
`心心念念→心念念`、`一点点→一点`、`前前后后→前后`、`岷山山脉→岷山脉`、
`一九九五年→一九五年`。

`correct_apply.dedup_flagged`：

- 只在模型标了「漏字多字」的行（及其前后各一行）上合并。
- 数字/量词/常见叠词首字有白名单（`DEDUP_PROTECT_CH` + `DEDUP_PROTECT_WORDS`）。
- 每条改动写 `_audit/dedup.jsonl`（行号/时间/原文/位置），可回溯。

## 4. 专名同音错写：兜底扫描

模型可能漏提（`葬寨`、`苏正沟`、`甲德峪` 都漏过），所以另有一个纯拼音扫描：

```bash
uv run python tools/name_audit.py --dir "<视频或合集目录>"      # 只出报告
uv run python tools/name_audit.py --dir "<目录>" --fix --level H # 确认后再改
```

- 把所有 2–6 字片段与热词表比拼音：完全同音 → H；平翘舌/前后鼻音相近 → M。
- 输出 `_audit/name_audit.md` + `name_audit.jsonl`（带时间与上下文）。
- **默认不自动改**：2 字同音碰撞误报多（`可以`↔`革一`、`祖母屋`↔`木屋`），
  只当人工复核清单。
- 系统 `python3` 缺 `pypinyin` 时会直接报错；请用 `uv run python`。

## 5. 英文：真英文保留，粘连碎片才删

| 情况 | 判断 | 处理 |
|---|---|---|
| 有空格、平均词长 ≥3（`That's where we will go.`）| 真英文句子 | 保留，记 `_audit/latin_keep.jsonl` |
| 字母 <8（`OK/GDP/Wi-Fi/SUV/GoPro`）| 正常缩写术语 | 保留 |
| 驼峰单名（`Instagram/Bilibili/WeChat`）| 专名 | 保留 |
| 无空格长串（`Lookatthestorage…`）| ASR 语种误判 | 删除，记 `_audit/latin_clean.jsonl` |
| 空格碎片、平均词长 <3（`G ogo go`）| 误判碎片 | 删除 |

整段是英文（中文 <5 字）不动。

## 6. 标点

ASR 的标点是**逐段**打的（段＝静音切分，不是句子边界），所以每段末尾都带「。」、
句中断错。两条路，都不许改字：

### 6.1 本地 ct-punc

```bash
"${FUNASR_PYTHON:-$HOME/.venvs/asr-test/bin/python}" tools/repunct.py --dir "<目录>"
```

- 去掉全部标点 → 整篇重打 → 按字数切回各段。
- `asr_funasr.py --punc` 也是整篇拼起来打一次再切回；段末是「。？！」代表真句末，
  「，」是切断处（会被去掉），没标点说明下段接着讲。
- 旧实现两个坑，已修：
  - `bare()` 用“非单词字符即标点”的写法，会把 `%`、`-` 一起吃掉（`80%`→`80`、`3-4次`→`34次`）。
  - 直接按模型输出重排，模型漏字时会丢字（实测 7 条各丢 1–3 个字）；
    现在 `reinsert()` 以原文为骨、只搬标点。
- 段末判定落 `_audit/repunct_ctpunc.json`，供第二级复用。

### 6.2 LLM 重打

```bash
uv run python tools/repunct_llm.py --dir "<视频目录或合集目录>"
uv run python tools/repunct_llm.py --dir "<目录>" --check-only
```

- 输入**先去掉标点**再交模型（保留原标点它就不改了）。
- 无损校验：去标点后的字符序列必须与原文完全一致，否则该行退回原标点。
- `--tail-guard`：段末「。？！」的取舍听 ct-punc 的。
- 踩过坑：`"" in "。？！"` 是 True（空串是任意串的子串），必须写
  `guard[i] and guard[i] in KEEP_TAIL`。

### 6.3 批量收敛

```bash
uv run python tools/trim_tail.py --root "<合集根目录>"
```

按 guard 批量收敛段末多余句号。

### 6.4 顺序

- **自动管线**：`write_outputs` 先做 `num_norm` → hardsub → 纠错 →
  烧录候选/第三票 → 疑点 OCR → 截图。`num_norm` 在纠错之前。
- **手工后处理**：`repunct_llm`（标点）→ `correct_apply --resync-only`。
  标点放最后，因为它会重排整段标点；数字规范化在前面做的 `%`、`-` 会被无损保留。

⚠ `repunct_llm` / `review_pass` / `name_audit` / `trim_tail` **不在** `bili_subs.py`
主命令里，是补跑/复审用的可选步骤；只跑主命令不要声称这些已经做过。

## 7. 全局语义复审（review_pass.py）

前四类证据（原生/ai 字幕、烧录 OCR、热词表、同音候选）都有共同盲区：
烧录 OCR 糊了 + 没有 `ai-en` + 热词表没这词 + 单字被闸挡 → 错误原样留在字幕里。

典型：3 月那条「开元寺的樱花也开了，股市配樱花很出片」（股市→古寺）、
「三阶区平面」（→三级夷平面）。

```bash
uv run python tools/review_pass.py --dir "<视频目录>"            # 只产 ops，不改字幕
uv run python tools/review_pass.py --dir "<视频目录>" --apply     # 产 ops 并应用 M 及以上
```

流程三段：

1. **通读**：整篇字幕只给「行号|正文」，不给时间轴/URL；120 行/块、块间重叠 10 行；
   **跑 2 遍取并集**（模型有随机性，单遍召回不稳）。
2. **取证**：
   - 该行时间窗内烧录块：新词必须**真的出现在**块里才算 H；只凭音近就放行会把
     「泉州→全州」这种模型臆想当成硬证据。
   - `ai-en`：只取 `[A-Z][a-z]+` 形态的拼音 token，要求“对得上新词、且对不上旧词”。
3. **三闸**：等长替换 + 同音/形近 +（有硬证据 或 全片用法支持 或 语义明显不通 conf≥0.9）。
   - 事实类（kind B：时间/数量矛盾）无硬证据时只记 L 级清单，不自动改。
   - 同形扩散：同音等长替换且新词全片已用 ≥2 次 → 把所有同形旧词一起改
     （「年位×5→年味」「赛尼木湖×2→赛里木湖」都是这样补全的）。

⚠ 坑：`llm_pass.near_pinyin()` 要求**恰好 1 处不同**，完全同音（bad=0）会返回 False，
所以 `位→味`、`猪酵→猪叫` 这类完美同音会被拒；`review_pass` 用
`homophone()`（same/close/near 三者取或）。

成本量级：2 遍/条约 $0.005；23 条约 $0.12、约 20 分钟。落地率约 15%，
已知误报约 3–5%（口语夸张句、专名的“半个词”替换），靠手工 `_audit/snaprev_*.srt` 回滚。
