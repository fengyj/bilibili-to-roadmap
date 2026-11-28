# RAG 检索与 rerank 评估报告

> 对象：`bilibili-to-roadmap` 旅游规划知识库
> 日期：2026-11-26
> 结论先行：**hybrid 检索 + JEV rerank 明显优于纯 RRF；在 363 条 query 上，JEV 的 nDCG@5 提升 +0.079，top1 从 2.74 提升到 2.90。**

---

## 1. 摘要

本次评估回答三个问题：

1. 当前知识库的检索基线（FTS / 向量 / hybrid）到底怎么样；
2. 是否值得引入 rerank；
3. 如果引入，JEV、LLM listwise、BGE cross-encoder 哪个更合适。

核心结果：

| 结论 | 数据 |
|---|---|
| hybrid 是最好的基线 | R@10 0.849，MRR 0.967，nDCG@10 0.855 |
| JEV rerank 有明显收益 | nDCG@5 +0.079，nDCG@10 +0.058，top1 +0.157 |
| JEV top-10 保留大部分收益 | nDCG@5 0.912，调用数减半 |
| Luna listwise / BGE 收益小 | 均不足以抵消延迟和复杂度 |
| 363 条下主要指标显著 | 95% CI 均不跨 0 |

生产建议：

```text
快速模式：hybrid + RRF，召回 k_send 条，不 rerank
质量模式：hybrid 召回 k_retrieve（1.5–2× k_send），JEV 重排，取 top k_send
```

---

## 2. 背景

目标不是“视频搜索”，而是给旅行规划 agent 提供证据：

- 目的地推荐；
- 行程安排；
- 门票、交通、季节、住宿、体力约束；
- 回答必须能回到视频时间码。

数据规模：

```text
163 个视频
1,655 个 section
2,823 个 passage
742 张截图（本次不参与检索评估）
```

> 后续导入了 21 篇专栏文章（42 section / 150 passage），当前库是 2,973 条；
> 本报告指标仍基于导入文章之前的 2,823 条视频 passage，文章未参与标注。

检索单元是 `passage`，ID 为：

```text
BILI:{bvid}:{section_id}-p{passage_id}
```

---

## 3. 评估集是怎么造的

### 3.1 语料与切分

```text
subtitles/                原始字幕 + metadata
derived/segments/         section + passage
knowledge/knowledge.db    passages / FTS / embeddings
```

每个视频先切成 section，再切成 300–500 字的 passage。
评估只使用 `passages`，截图暂不参与。

### 3.2 query 来源

363 条 query 来自 163 个视频的 section：

```text
每个视频取第 2–4 个 section（避开纯开场）
把 section 标题 + 摘要 + 正文给模型
让模型写一条用户会问的旅行规划问题
要求：包含目的地、20–40 字、不照抄标题、能由该 section 回答
```

生成模型：

```text
glm-5.3-flash
mimo-v2.6-flash
qwen3.8-flash
deepseek-v4.1-flash
```

去重：

```text
规范化字符串 + 字符 bigram Jaccard > 0.75 视为重复
```

最终：

```text
363 条 query
fact         130
comparison   102
itinerary     56
season        45
constraint    30
```

### 3.3 初始 ground truth

每个 query 对应一个 section，初始相关段落 = 该 section 下所有 passage。

优点：快、确定。
缺点：会漏掉跨 section 的正确答案。

例如：

```text
query: 周庄古镇商业化严重还值得去吗？
初始 rel: BILI:BV1GhN2zjEk1:s001-p001
但 BILI:BV1GhN2zjEk1:s002-p001 也有一段在讲周庄
```

所以必须做 pooling。

### 3.4 pooling + 多模型标注

对每条 query：

```text
1. fts_jieba top-10
2. fts_bigram top-10
3. vector top-10
4. hybrid top-10
5. 加上初始 rel
6. 去重，最多 20 条候选
```

三个模型独立打 0–3 分：

```text
deepseek-v4.1-flash
glm-5.3-flash
mimo-v2.6-flash
```

评分标准：

```text
0 = 完全无关，或只提到地名
1 = 沾边但不能回答
2 = 有参考价值，能部分回答
3 = 能直接回答
```

聚合：

```text
graded = 三模型分数中位数
rel    = 至少 2 个模型给 >=2 分
```

### 3.5 标注一致性

```text
exact    0.580
within1  0.986
conflict 0.014
```

含义：

- `exact`：三个分数完全一致；
- `within1`：最大最小差 ≤1；
- `conflict`：最大最小差 ≥2。

`within1 = 98.6%`，说明三个模型基本只在 1 分内分歧。
MiMo 有 34/6505 个候选缺失（0.5%），其余正常。

这不是人工金标准，但比单模型标注稳。

### 3.6 相关段落分布

```text
中位数 4
平均   4.55
P90    9
最大   13
157/363 条 query 有 >=5 个相关段落
30/363 条 query 有 >=10 个相关段落
```

所以 R@5 低不一定是检索差，可能只是“相关的东西本来就多”。

---

## 4. 检索配置与指标

### 4.1 配置

| 名称 | 说明 |
|---|---|
| fts_jieba | jieba.cut_for_search + 自定义词典 |
| fts_bigram | CJK 单字 + 双字 |
| vector | qwen3-embedding-8b @1024 |
| hybrid | fts_jieba + vector，RRF 融合 |

### 4.2 指标

| 指标 | 含义 |
|---|---|
| R@k | 前 k 条里命中的相关段落 / 全部相关段落 |
| P@5 | 前 5 条里相关段落的比例 |
| MRR@10 | 第一个相关结果排名的倒数均值 |
| nDCG@5/10 | graded 0–3，奖励高价值结果排在前面 |
| top1 | 第一条结果的平均相关度（0–3） |

`top1` 比 R@5 更接近“首屏价值”。

---

## 5. 基线结果

363 条 query，top-20：

| 配置 | R@5 | R@10 | R@20 | P@5 | MRR@10 | nDCG@5 | nDCG@10 | top1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **hybrid_bigram（生产）** | **0.729** | **0.849** | **0.915** | **0.538** | 0.964 | **0.843** | **0.855** | 2.73 |
| hybrid_jieba（对照） | 0.719 | **0.850** | 0.914 | 0.529 | **0.967** | 0.835 | **0.856** | **2.74** |
| vector | 0.709 | 0.847 | 0.908 | 0.527 | 0.953 | 0.818 | 0.841 | 2.67 |
| fts_bigram | 0.671 | 0.794 | 0.858 | 0.484 | 0.939 | 0.790 | 0.808 | 2.63 |
| fts_jieba | 0.664 | 0.764 | 0.839 | 0.474 | 0.926 | 0.772 | 0.784 | 2.57 |

解读：

- `hybrid_bigram` 和 `hybrid_jieba` 基本持平；生产选 bigram（TS/Workers 可复现）；
- vector 明显强于纯 FTS；
- 专名型 query 多，FTS 仍有价值；
- hybrid 的价值是“两边都覆盖”，不是单边碾压。

### 5.1 分词器对比

当前只对比了两套分词器：

| 分词器 | 说明 | R@10 | MRR@10 | nDCG@10 |
|---|---|---:|---:|---:|
| fts_jieba | `cut_for_search` + 自定义词典 | 0.764 | 0.926 | 0.784 |
| fts_bigram | CJK 单字 + 双字 | **0.794** | **0.939** | **0.808** |

结论：

- 这批 query 上 **bigram 略好**；
- jieba 对专名和词级匹配仍然重要，hybrid 里两套都用；
- `trigram` 已经移除（中文 2 字词弱）；
- `pkuseg` 没进 363 对比：安装依赖旧 NumPy/C 扩展，在新 Python 上不稳定；
- 因此“不同分词器”的结论只覆盖 jieba / bigram，**不是完整的分词器横评**。

### 5.2 embedding 模型与维度

363 条 query，top-20：

| 配置 | 维度 | R@5 | R@10 | P@5 | MRR@10 | nDCG@5 | nDCG@10 | top1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| hybrid qwen8b | 1024 | 0.719 | **0.849** | 0.529 | **0.967** | **0.835** | **0.855** | **2.74** |
| hybrid qwen8b | 512 | **0.720** | 0.845 | **0.531** | 0.965 | 0.833 | 0.851 | 2.72 |
| hybrid gemini-2 | 1024 | **0.720** | 0.843 | 0.532 | 0.954 | 0.825 | 0.839 | 2.66 |
| vector qwen8b | 1024 | 0.709 | 0.847 | 0.527 | 0.953 | 0.818 | 0.841 | 2.67 |
| vector qwen8b | 512 | 0.692 | 0.825 | 0.513 | 0.942 | 0.799 | 0.820 | 2.63 |
| vector gemini-2 | 1024 | 0.688 | 0.800 | 0.513 | 0.926 | 0.783 | 0.794 | 2.52 |

结论：

- **Qwen 8B 1024 vs 512**：
  - hybrid 下几乎一样（nDCG@10 0.855 vs 0.851）；
  - 纯向量下 1024 更好（0.841 vs 0.820）；
  - 512 省一半向量存储，适合作为默认或低成本档。
- **Gemini 2 1024**：
  - 比 Qwen 8B 差（hybrid nDCG@10 0.839 vs 0.855）；
  - 成本约 20 倍；
  - 不选。
- **维度结论只覆盖 1024 / 512**；没有测 256，也没有测 Gemini 降维。

成本参考（2,823 passage）：

```text
qwen3-embedding-8b @1024   $0.0052
qwen3-embedding-8b @512    $0.0057
gemini-embedding-2 @1024   $0.1205
```

注意：

- 这些差异里 0.01 级别的部分可能不显著；
- 363 条能看出“Gemini 更差、512 够用”这种方向，但不能精确到 0.005；
- 分词器和模型对比都只覆盖了当前可用的配置，不是穷举。

---

## 6. JEV rerank

### 6.1 方法

对 hybrid top-20 的每条候选：

```text
state: 用户问题 + 候选段落
question: score，criteria = [无关, 沾边, 有用, 直接回答]
```

JEV 返回连续分数（例如 1.16、2.94），按分数降序重排。

### 6.2 结果

| 方案 | R@5 | R@10 | R@20 | P@5 | MRR@10 | nDCG@5 | nDCG@10 | top1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| RRF 基线 | 0.720 | 0.850 | 0.922 | 0.529 | 0.967 | 0.836 | 0.856 | 2.74 |
| **JEV top-20** | **0.782** | **0.888** | 0.922 | **0.592** | **0.993** | **0.915** | **0.914** | **2.90** |
| JEV top-10 | 0.775 | 0.850 | 0.922 | 0.588 | 0.996 | 0.912 | 0.895 | 2.91 |

> 这批 JEV 结果基于 `hybrid_jieba`。生产基线 `hybrid_bigram` 与它几乎持平
> （nDCG@10 0.855 vs 0.856），JEV 在 bigram 上的重跑因 VPN 中断暂未完成；
> 预计收益接近，但上线前应补一次 bigram + JEV 的确认。

提升：

```text
R@5      +0.062
R@10     +0.038
P@5      +0.062
MRR      +0.026
nDCG@5   +0.079
nDCG@10  +0.058
top1     2.74 → 2.90
```

### 6.3 置信区间

95% bootstrap（3,000 次，按 query 重采样）：

| 指标 | 差值 | 95% CI | P(diff>0) |
|---|---:|---|---:|
| R@5 | +0.062 | [+0.047, +0.076] | 1.00 |
| R@10 | +0.038 | [+0.026, +0.050] | 1.00 |
| P@5 | +0.062 | [+0.048, +0.077] | 1.00 |
| MRR@10 | +0.026 | [+0.012, +0.041] | 1.00 |
| nDCG@5 | +0.079 | [+0.065, +0.094] | 1.00 |
| nDCG@10 | +0.058 | [+0.047, +0.069] | 1.00 |
| top1 | +0.157 | [+0.102, +0.218] | 1.00 |

所有主要指标区间不跨 0。363 条足以判断 0.03 以上的差异。

### 6.4 分类型

nDCG@10：

| 类型 | n | RRF | JEV | 提升 |
|---|---:|---:|---:|---:|
| itinerary | 56 | 0.794 | 0.884 | +0.090 |
| season | 45 | 0.812 | 0.901 | +0.090 |
| constraint | 30 | 0.840 | 0.896 | +0.056 |
| fact | 130 | 0.868 | 0.915 | +0.046 |
| comparison | 102 | 0.899 | 0.940 | +0.042 |

行程和季节类提升最大，符合 JEV 擅长“意图相关度”的预期。

### 6.5 成本与延迟

```text
363 query × 20 candidate = 7,260 次 JEV 调用
list cost: $0.2086
平均:      $0.00057/query
Go 额度覆盖时实际 $0
耗时:      约 15–20 分钟（workers=8）
```

JEV 依赖地区：不开 VPN 时返回 `403 RegionError`。

---

## 7. 其他 rerank 方案

在 54 条 pilot 上测试过：

| 方案 | nDCG@10 | top1 | 结论 |
|---|---:|---:|---|
| RRF | 0.814 | 2.20 | 基线 |
| Luna listwise | ≈0.814* | 2.20 | 无收益 |
| BGE cross | 0.833 | 2.17 | 小幅提升，CPU 3.8s/query |
| JEV top-20 | 0.873 | 2.30 | 最好 |

\* Luna 那次没有重算 nDCG；从 P@5 / MRR / top1 看基本不变。

在 363 条上只完整跑了 JEV。
Luna/BGE 没有重跑，因为 54 条上收益已经明显小于 JEV。

---

## 8. 结果解读

### 8.1 为什么 JEV 有效

JEV 是 pointwise 判别模型，不是生成模型：

```text
输入：query + 单条候选
输出：0–3 的相关度分数
```

它比 embedding 多做了 query-passage 交互，又比 LLM listwise 稳定：

- 不需要生成排序列表；
- 不会编造 id；
- 分数连续，适合排序；
- 每次只看一条候选，不受其他候选干扰。

### 8.2 为什么 top-10 也够

```text
top-10：nDCG@5 0.912，top1 2.91
top-20：nDCG@5 0.915，top1 2.90
```

top-10 已经拿到大部分收益，调用数减半。
如果延迟敏感，优先 top-10；如果追求 nDCG@10，选 top-20。

### 8.3 什么时候值得 rerank

只有当：

```text
k_retrieve > k_send
```

才有“筛选”价值。
如果召回多少就发多少，rerank 只是改顺序，收益小。

建议：

```text
k_retrieve >= 1.5–2 × k_send
```

才启用 JEV。

例子：

| k_send | k_retrieve | 是否 rerank |
|---:|---:|---|
| 5 | 5 | 否 |
| 5 | 10 | 是 |
| 8 | 10 | 否/边缘 |
| 8 | 20 | 是 |
| 10 | 20 | 是 |

---

## 9. 局限与风险

### 9.1 标注不是人工金标准

- 363 条由三个模型标注；
- `within1 = 98.6%`，但仍有噪声；
- 没有人工抽检；
- 可能把“提到地名”标成“能回答”。

### 9.2 query 分布偏差

- 主要来自 section；
- 偏目的地/章节型；
- 缺少：
  - 无答案/否定；
  - 极端口语；
  - 多跳对比；
  - 价格时效变化；
  - 带老人/亲子/预算等约束。

### 9.3 pooling 偏差

标注只覆盖四个系统 top-10 的并集。
如果正确答案在候选池之外，会被当成不相关，低估 Recall。
相对比较（同一候选池下的 RRF vs JEV）受影响较小。

### 9.4 地区与延迟

- JEV 依赖 VPN/支持地区；
- 20 条候选约 3–7 秒；
- 生产必须考虑超时、降级和缓存。

### 9.5 成本口径

- Go 额度覆盖时实际 $0；
- list cost 仍按 $0.042/M input 计；
- 如果换付费路由，363 条约 $0.21。

---

## 10. 生产建议

### 10.1 检索

```text
hybrid_bigram：bigram + qwen3-embedding-8b@1024
RRF k=60
```

`hybrid_jieba` 与 bigram 基本持平，保留为本地对照。
生产选 bigram，因为 TS/Workers 可以直接复现同一套 tokenizer。

### 10.2 rerank

```text
默认关闭
质量模式开启：
  k_retrieve = 10–20
  JEV top-10 或 top-20
  k_send = 5–8
```

### 10.3 触发条件

```text
if k_retrieve <= k_send:
    不 rerank
elif k_retrieve < 1.5 * k_send:
    不 rerank
else:
    JEV rerank
```

### 10.4 缓存

对 `(query, passage_uid)` 缓存 JEV 分数：

- 同一 query 重复出现；
- 同一 passage 被多次召回；
- 可把延迟和成本降到接近 0。

### 10.5 上线策略

1. feature flag 控制；
2. 先 5% 流量；
3. 监控：
   - 首条相关率；
   - 用户追问率；
   - 平均延迟；
   - JEV 失败率；
4. 再逐步放量。

---

## 11. 复现实验

### 11.1 生成 query

```bash
# 363 条 seed 已生成
ls tools/eval_queries_v2_seed.json
```

### 11.2 多模型标注

```bash
uv run python tools/build_eval_labels_v2.py \
  --concurrency 6 --pool 20 --batch 10
```

### 11.3 基线

```bash
uv run python tools/kb_eval.py \
  --cases tools/eval_queries_v2_labeled.json --k 20
```

### 11.4 JEV rerank

```bash
uv run python tools/kb_rerank_eval.py \
  --cases tools/eval_queries_v2_labeled.json \
  --method jev --topk 20 --jev-candidates 20 --jev-workers 8
```

### 11.5 关键文件

```text
tools/eval_queries_v2_seed.json
tools/eval_queries_v2_labeled.json
tools/build_eval_labels_v2.py
tools/kb_eval.py
tools/kb_rerank_eval.py
docs/rag.md
```

---

## 12. 结论

```text
1. hybrid_bigram 是生产基线；hybrid_jieba 与它基本持平
2. JEV 是目前唯一有明显收益的 rerank
3. JEV top-10 性价比最高，top-20 指标略好
4. 363 条下主要提升显著，但仍需补负样本和线上 A/B
5. 生产先做 feature flag，不要一次性全量
6. 数据导入/发布见 docs/data-handoff.md
```

一句话：

> **JEV 值得上，但只在“召回多于发送”时上；它的价值是筛选和排序，不是替代检索。**
