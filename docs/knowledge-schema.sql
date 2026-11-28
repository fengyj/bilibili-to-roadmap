-- Production knowledge schema (bigram FTS + Qwen 1024 vectors)
-- Consumer project owns deployment/import; this file is the contract.
--
-- IDs:
--   video_id    = BILI:{bvid}
--   section_uid = video_id:s001
--   passage_uid = video_id:s001-p002

PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE sources (
  source_id TEXT PRIMARY KEY,
  source_type TEXT NOT NULL,
  source_uri TEXT,
  title TEXT,
  publisher TEXT,
  published_at TEXT,
  fetched_at TEXT,
  collected_at TEXT,
  content_hash TEXT,
  extra_json TEXT
);

CREATE TABLE videos (
  video_id TEXT PRIMARY KEY,
  bvid TEXT UNIQUE,
  source_id TEXT,
  title TEXT,
  uploader TEXT,
  collection TEXT,
  url TEXT,
  duration_s REAL,
  published_at TEXT,
  fetched_at TEXT,
  collected_at TEXT,
  derived_at TEXT,
  subtitle_source TEXT,
  hardsub_verdict TEXT,
  degraded_json TEXT,
  summary TEXT,
  section_count INTEGER,
  passage_count INTEGER,
  quality_json TEXT
);

CREATE TABLE sections (
  section_uid TEXT PRIMARY KEY,
  source_type TEXT NOT NULL DEFAULT 'video',  -- video / article
  source_id TEXT,                             -- video_id or article_id
  video_id TEXT,                              -- legacy alias; article 可为 NULL
  section_id TEXT NOT NULL,
  title TEXT,
  summary TEXT,
  start_line INTEGER,
  end_line INTEGER,
  start REAL,
  end REAL,
  raw_text TEXT,
  chars INTEGER
);

CREATE TABLE articles (
  article_id TEXT PRIMARY KEY,                -- BILI:opus:{opus_id}
  opus_id TEXT UNIQUE,
  title TEXT,
  author TEXT,
  url TEXT,
  summary TEXT,
  published_at TEXT,
  collected_at TEXT,
  content_hash TEXT,
  extra_json TEXT
);

CREATE TABLE passages (
  id INTEGER PRIMARY KEY,
  passage_uid TEXT UNIQUE NOT NULL,
  source_type TEXT NOT NULL DEFAULT 'video',  -- video / article
  source_id TEXT,                             -- video_id or article_id
  video_id TEXT,                              -- legacy alias; article 可为 NULL
  bvid TEXT,
  section_uid TEXT,
  section_id TEXT,
  passage_id TEXT,
  start_line INTEGER,
  end_line INTEGER,
  start REAL,
  end REAL,
  url TEXT,
  text TEXT,
  raw_text TEXT,
  section_title TEXT,
  section_summary TEXT,
  video_title TEXT,
  uploader TEXT,
  collection TEXT,
  chars INTEGER,
  text_match REAL,
  warnings_json TEXT,
  published_at TEXT,
  fetched_at TEXT,
  collected_at TEXT,
  derived_at TEXT,
  content_hash TEXT
);

CREATE INDEX idx_passages_video ON passages(video_id);
CREATE INDEX idx_passages_section ON passages(section_uid);
CREATE INDEX idx_passages_source ON passages(source_type, source_id);
CREATE INDEX idx_passages_collection ON passages(collection);

-- 预分词后的 bigram token 串；查询端必须用同一算法生成 token。
CREATE VIRTUAL TABLE passages_fts_bigram USING fts5(
  passage_uid UNINDEXED,
  tokens,
  tokenize='unicode61'
);

-- float32 little-endian，L2 归一化；norm 是原始模长。
CREATE TABLE embeddings (
  passage_uid TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vector BLOB NOT NULL,
  norm REAL NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (passage_uid, model, dim)
);
CREATE INDEX idx_embeddings_model ON embeddings(model, dim);

CREATE TABLE embedding_runs (
  run_id TEXT PRIMARY KEY,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  passages INTEGER,
  prompt_tokens INTEGER,
  cost REAL,
  started_at TEXT,
  finished_at TEXT,
  status TEXT,
  error TEXT
);

-- 图片证据：视频截图 + 文章图片
CREATE TABLE media (
  media_id TEXT PRIMARY KEY,        -- BILI:{bvid}:shot:{t} / BILI:article:{cv}:img:001
  source_type TEXT NOT NULL,        -- video_shot / article_image
  source_id TEXT,                   -- video_id / article_id
  section_uid TEXT,
  t REAL,
  url TEXT,
  image_url TEXT,
  local_path TEXT,
  caption TEXT,
  value INTEGER,                    -- 0–3
  confidence REAL,
  model TEXT,
  prompt_version TEXT,
  image_sha256 TEXT,
  created_at TEXT
);
CREATE INDEX idx_media_source ON media(source_type, source_id);

CREATE VIRTUAL TABLE media_fts_bigram USING fts5(
  media_id UNINDEXED,
  caption,
  tokenize='unicode61'
);

CREATE TABLE media_embeddings (
  media_id TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vector BLOB NOT NULL,
  norm REAL NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (media_id, model, dim)
);
CREATE INDEX idx_media_embeddings_model ON media_embeddings(model, dim);

