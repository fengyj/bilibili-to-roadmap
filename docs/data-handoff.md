# 数据交付说明（给外部索引/发布项目）

这个仓库只负责**生成数据**：字幕、切分、全文索引、Qwen 向量、截图描述、评估集。
**不实现生产索引服务**。生产环境的 D1 / Vectorize / Worker / 发布流程由另一个项目负责。

本文件是数据契约，帮助外部 agent 正确导入和发布。

---

## 1. 产物一览

| 路径 | 内容 | 是否进 Git |
|---|---|---|
| `subtitles/` | 原始字幕、metadata、截图、审计 | 是 |
| `articles/` | 开元心旅行专栏文章 Markdown + catalog | 是 |
| `derived/segments/` | section / passage 切分结果 | 是 |
| `knowledge/knowledge.db` | 本地 SQLite 索引（FTS + 向量） | **否** |
| `export/` | 发布包（manifest + passages + vectors） | **否** |
| `docs/knowledge-schema.sql` | 生产库 schema | 是 |
| `tools/export_bundle.py` | 生成发布包 | 是 |

数据库、向量包、导出目录都在 `.gitignore` 里。
发布包放 R2 / S3 / GitHub Releases，不放 Git。

当前数据规模：

```text
sources   184（163 视频 + 21 文章）
videos    163
articles   21
sections 1,697
passages 2,973（2,823 视频 + 150 文章）
qwen3-embedding-8b @1024  2,973 条
bigram FTS                2,973 行
media                        896（742 视频截图 + 154 文章图片）
media_embeddings @1024       896
```

---

## 2. 数据模型

完整 schema 见 `docs/knowledge-schema.sql`。

核心表：

```text
sources      来源（B 站视频）
videos       视频级元数据
sections     章节
passages     段落原文 + 元数据（检索单元）
passages_fts_bigram   bigram 倒排索引
embeddings   Qwen 向量
```

ID：

```text
video_id    = BILI:{bvid}
section_uid = video_id:s001
passage_uid = video_id:s001-p002
```

对外统一用 `passage_uid`，不要用自增 ID。

### 2.1 文章如何接入

FTS 和向量表本身**不关心来源**，只认 `passage_uid`。
但当前本地库的 `videos` / `sections.video_id` 是视频导向的；接文章时要把 source 维度泛化。

推荐 ID：

```text
article_id  = BILI:article:{cv_id}     # 当前 21 篇用的是专栏 cv_id
              # 或 BILI:opus:{opus_id}  # 拿到 opus_id 时
section_uid = article_id:s001
passage_uid = article_id:s001-p001
```

为什么不直接用 `BILI:{id}`：

- `BILI:{bvid}` 已经是视频命名空间（BV 开头）；
- 文章/opus 是数字 ID，混在一起虽然暂时不冲突，但单看 ID 分不清来源；
- `source_type` 字段也会记录 `article`，但 ID 前缀能让日志、引用、删除都更直观。

这是命名约定，不是技术限制；如果外部项目坚持 `BILI:{id}`，只要保证全局唯一和 `source_type` 正确即可。

生产 schema（`docs/knowledge-schema.sql`）已经预留：

```sql
sections.source_type / source_id
passages.source_type / source_id
articles(article_id, opus_id, title, author, url, published_at, ...)
```

文章字段约定：

```text
source_type = 'article'
source_id   = article_id
url         = https://www.bilibili.com/opus/{opus_id}
start/end   = NULL
text        = 按标题/段落切出的 300–500 字段落
published_at= 文章发布日期
```

文章切分建议：

```text
1. 按 h1/h2/h3 分 section
2. 每个 section 再按段落切成 300–500 字 passage
3. 同一套 bigram 分词 + Qwen 1024 向量
```

FTS/向量表不需要改：

```text
passages_fts_bigram(passage_uid, tokens)
embeddings(passage_uid, model, dim, vector, norm)
```

当前这个仓库只把文章整理成 Markdown；入库/导入由外部项目按上面的 schema 做。

---

## 3. 分词：bigram

生产使用 **bigram**，不再依赖 jieba。

### 3.1 算法

```text
1. 把文本切成两类连续段：
   - ASCII/数字：[A-Za-z0-9]+
   - CJK：[\u3400-\u4dbf\u4e00-\u9fff]+
2. ASCII 段：整段小写，作为一个 token
3. CJK 段：
   - 先输出每个单字
   - 再输出所有相邻双字
4. 用空格连接
```

例子：

```text
原文：九寨沟包车多少钱
tokens：
九 寨 沟 包 车 多 少 钱
九寨 寨沟 沟包 包车 车多 多少 少钱
```

### 3.2 TypeScript 参考实现

```ts
const CJK_RE = /[\u3400-\u4dbf\u4e00-\u9fff]+/g;

export function bigramTokens(text: string): string[] {
  const out: string[] = [];
  const parts = text.match(/[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+/g) ?? [];
  for (const part of parts) {
    if (/^[A-Za-z0-9]+$/.test(part)) {
      out.push(part.toLowerCase());
      continue;
    }
    const chars = [...part];
    out.push(...chars);
    for (let i = 0; i < chars.length - 1; i++) {
      out.push(chars[i] + chars[i + 1]);
    }
  }
  return out;
}
```

### 3.3 FTS5 约定

```sql
CREATE VIRTUAL TABLE passages_fts_bigram USING fts5(
  passage_uid UNINDEXED,
  tokens,
  tokenize='unicode61'
);
```

写入：

```text
tokens = bigramTokens(text).join(" ")
```

查询：

```text
把 query 用同一函数分词，逐个加引号，用 OR 连接：
"九寨" OR "包车" OR "沟包"
```

**建库和查询必须用同一套 bigram 实现**，否则 token 对不上。

---

## 4. 向量：Qwen 1024

```text
model: qwen3-embedding-8b
dim:   1024
endpoint: https://opencode.ai/inference/go/openai/v1/embeddings
```

约定：

- L2 归一化；
- float32 little-endian BLOB；
- 存 `norm`（归一化前模长）；
- 查询时对 query 做同样归一化；
- 相似度用 cosine；
- 维度必须完全匹配，不能混 1024/512。

当前 2,823 条向量：

```text
qwen3-embedding-8b @1024  $0.0052
```

---

## 5. 检索流程

```text
query
  ├─ bigramTokens(query)
  │    → D1 FTS5 top-50
  ├─ Qwen embedding(query)
  │    → Vectorize top-50
  ├─ RRF 融合（k=60）
  ├─ 取 top k_send
  ├─ 回 D1 取原文 + 元数据
  └─ 可选 JEV rerank
```

### 5.1 RRF

RRF 是一个函数，不是服务：

```text
score(uid) = Σ 1 / (60 + rank_i(uid))
```

TypeScript：

```ts
function rrf(lists: string[][], k = 60): [string, number][] {
  const score = new Map<string, number>();
  for (const list of lists) {
    list.forEach((uid, i) => {
      score.set(uid, (score.get(uid) ?? 0) + 1 / (k + i + 1));
    });
  }
  return [...score.entries()].sort((a, b) => b[1] - a[1]);
}
```

不要用 BM25/余弦分数直接相加。

### 5.2 回表

```sql
SELECT passage_uid, video_id, url, start, end, text,
       section_title, video_title, collection, published_at
FROM passages
WHERE passage_uid IN (?, ?, ...);
```

不要召回阶段 JOIN；融合后一次 `IN`。

### 5.3 D1 查询

```sql
SELECT passage_uid, bm25(passages_fts_bigram) AS score
FROM passages_fts_bigram
WHERE passages_fts_bigram MATCH ?
ORDER BY score
LIMIT 50;
```

注意：

- BM25 越小越好；
- 用户输入必须转成 token 并加引号；
- FTS5 默认 AND，建议显式 OR；
- D1 不支持自定义 tokenizer，必须预分词。

### 5.4 图片证据（media）

视频截图和文章图片单独存 `media`，不和 passage 混在一起：

```text
media_id = BILI:{bvid}:shot:{t}
           BILI:article:{cv_id}:img:001

source_type = video_shot / article_image
caption     = 视觉模型生成的旅行规划描述
value       = 0–3
```

表：

```sql
media(media_id, source_type, source_id, section_uid, t, url,
      image_url, local_path, caption, value, confidence,
      model, prompt_version, image_sha256, created_at)

media_fts_bigram(media_id, caption)
media_embeddings(media_id, model, dim, vector, norm)
```

查询：

```sql
SELECT m.media_id, m.caption, m.value, m.url, m.local_path,
       bm25(media_fts_bigram) AS score
FROM media_fts_bigram f
JOIN media m ON m.media_id = f.media_id
WHERE media_fts_bigram MATCH ?
  AND m.value >= 2
ORDER BY score
LIMIT 10;
```

建议：

- 文本和图片分开召回，agent 按需合并；
- 图片默认只要 `value >= 2`；
- `local_path` 是本地缓存路径，可能不在 Git；`image_url` 是原图地址，发布以它为准；
- 文章图片也要跑同一套 bigram + Qwen 1024。

当前已导入：

```text
media        896（742 视频截图 + 154 文章图片）
media_embeddings qwen3-embedding-8b@1024  896
```

---

## 6. JEV（可选）

JEV 是 pointwise 判别模型，不是生成模型。

```http
POST https://opencode.ai/inference/go/systemone/v1/systemone
Authorization: Bearer $OPENCODE_GO_API_KEY
Content-Type: application/json
```

```json
{
  "model": "jev-1.14",
  "state": "用户问题：...\n候选段落：...",
  "questions": {
    "relevance": {
      "type": "score",
      "instructions": "这段内容能在多大程度上回答用户的旅行规划问题？",
      "criteria": ["无关", "沾边", "有用", "直接回答"]
    }
  }
}
```

返回：

```json
{
  "answers": {
    "relevance": {
      "type": "score",
      "score": 2.94,
      "confidence": 0.95,
      "probabilities": {"0": 0, "1": 0.01, "2": 0.03, "3": 0.96}
    }
  }
}
```

使用建议：

```text
只在 k_retrieve > k_send 时启用
压缩比 >= 1.5–2×
只重排 top-10（延迟/成本）
```

成本参考：

```text
20 候选/query ≈ $0.00057
Go 额度覆盖时实际 $0
```

地区限制：

- 当前地区不开 VPN 会返回 `403 RegionError`；
- 生产必须部署在支持地区，或走 sidecar/proxy。

不要把多条候选塞进一个 state 用多个 question 打分；实测会退化成整体相关性。

---

## 7. 导出发布包

```bash
uv run python tools/export_bundle.py \
  --db knowledge/knowledge.db \
  --out export/knowledge-20261126 \
  --model qwen3-embedding-8b --dim 1024
```

产物：

```text
export/knowledge-20261126/
  manifest.json
  passages.jsonl.gz     # 原文 + 元数据 + bigram_tokens
  vectors.npz           # ids + float32 matrix + model/dim
  media.jsonl.gz        # 视频截图/文章图片描述 + bigram_tokens
  media_vectors.npz     # media ids + float32 matrix
```

`manifest.json` 包含：

```text
model / dim / count
by_source_type
media.count / media.by_source_type
created_at
vector dtype / normalized
每个文件的 sha256
```

导入 media：

```bash
uv run python tools/import_media.py --embed
```

- 视频截图从 `subtitles/**/snap/shots.jsonl` 读取；
- 文章图片从 `articles/**/article_images.jsonl` 读取；
- 写 `media`、`media_fts_bigram`、`media_embeddings`。

### 7.1 为什么不用 SQL 导出向量

- 1024 维 × 2,823 条 ≈ 290 万浮点数；
- SQL 文本膨胀、难 diff、执行慢；
- 不同数据库 vector 语法不兼容；
- 只适合 schema 和小种子数据。

向量用 `.npz` / `.parquet` / `.jsonl.gz`，SQL 只放 schema。

### 7.2 上传

```text
R2 / S3 / GitHub Releases
```

Git 里只放：

```text
docs/knowledge-schema.sql
manifest.json（可选择，便于版本追踪）
loader/导入脚本
```

不要提交 `knowledge.db`、`export/`、`*.npz`。

---

## 8. 导入 D1 + Vectorize

### 8.1 D1

1. 用 `docs/knowledge-schema.sql` 建表；
2. 从 `passages.jsonl.gz` 分批插入 `passages`；
3. 用 `bigram_tokens` 写入 `passages_fts_bigram`；
4. `INSERT INTO passages_fts_bigram(passages_fts_bigram) VALUES('optimize')`；
5. 校验 `COUNT(*)` 和 manifest 的 count。

注意：

- D1 不支持导出含 FTS5 虚拟表的库；
- 备份要导出普通表，再 `rebuild` FTS5；
- D1 单库单线程、上限 10GB；
- 单条 SQL 最长 100KB，批量插入要分批。

### 8.2 Vectorize

1. 创建 index：dim=1024，metric=cosine；
2. 从 `vectors.npz` 读 `ids` 和 `matrix`；
3. 分批 `upsert`；
4. `id=passage_uid`；
5. metadata 只放过滤需要的字段：`video_id`、`section_uid`、`source_type`、`published_at`；
6. 等待最终一致性，校验 count。

Vectorize 不能 JOIN D1；RRF 和回表都在 Worker/应用层做。

---

## 9. 版本、更新、删除

```text
content_hash     原文哈希
model / dim      向量版本
published_at     内容发布时间
collected_at     入库时间
```

规则：

- 原文变 → `content_hash` 变 → 重建 FTS + 重嵌入；
- 只换模型/维度 → 新增一组 `(model, dim)`，不覆盖旧向量；
- 删除按 `video_id` / `passage_uid` 级联；
- 外部向量库删除需要保留 `passage_uid → vector_id` 映射；
- 增量更新时记录 tombstone，避免旧数据复活。

---

## 10. 质量与降级

`passages` 里保留：

```text
subtitle_source   official / ai-zh / ai-en / asr
degraded_json     ASR/OCR/纠错降级标记
published_at      时效
```

检索时建议：

- 对 `degraded` 段落降权；
- 价格/门票类结果必须带 `published_at`；
- 截图证据使用 `snap/shots.jsonl` 的 `vision.value >= 2`；
- 不要把 ASR 错字当成事实。

---

## 11. 这个仓库不做什么

- 不部署 Worker；
- 不创建 D1 / Vectorize；
- 不实现生产索引服务；
- 不管理线上密钥；
- 不提交数据库/向量包。

这些由外部项目负责。这个仓库只保证：

```text
schema 稳定
ID 稳定
bigram 算法可复现
Qwen 向量可导出
评估集可复现
```

---

## 12. 验收清单

```text
[ ] manifest count == passages count
[ ] vectors.npz ids 与 passages_uid 一一对应
[ ] 每条向量 dim=1024，已归一化
[ ] FTS5 bigram 行数 == passages 行数
[ ] 抽样 20 条 query，D1 + Vectorize + RRF 能返回正确段落
[ ] JEV 在部署地区可用
[ ] 删除/重建流程可执行
[ ] 数据库/向量包不在 Git 历史里
```
