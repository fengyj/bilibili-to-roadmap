#!/usr/bin/env python3
"""kb_index.py — 把 derived/segments 建成可查询的知识库。

子命令：
  build   建立 SQLite 表 + 两套 FTS5 索引（jieba / char-bigram）
  embed   调用 OpenCode embeddings 写向量（qwen 1024/512、gemini 1024）
  search  FTS / 向量 / 混合检索，返回带时间码的 JSON
  stats   查看表与向量覆盖

默认产物：knowledge/knowledge.db（最终索引，不是 derived 中间层）

用法：
  uv run python tools/kb_index.py build --force
  uv run python tools/kb_index.py embed --force
  uv run python tools/kb_index.py search --mode fts_jieba --query "九寨沟 包车"
  uv run python tools/kb_index.py search --mode vector --model qwen3-embedding-8b --dim 1024 --query "带老人去累不累"
  uv run python tools/kb_index.py search --mode hybrid --model qwen3-embedding-8b --dim 1024 --query "春节 避寒"

分析器：
  - fts_jieba：jieba.cut_for_search + 标题/热词自定义词典
  - fts_bigram：CJK 单字 + 双字，英文/数字整词（不依赖词典）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

DEFAULT_DERIVED = "derived/segments"
DEFAULT_SUBTITLES = "subtitles"
DEFAULT_DB = "knowledge/knowledge.db"
DEFAULT_EMBED_ENDPOINT = "https://opencode.ai/inference/go/openai/v1/embeddings"
DEFAULT_KEY_ENV = "OPENCODE_GO_API_KEY"
DEFAULT_SPECS = [
    ("qwen3-embedding-8b", 1024),
    ("qwen3-embedding-8b", 512),
    ("gemini-embedding-2", 1024),
]
# 本地模型用 local: 前缀，例如：
#   local:Qwen/Qwen3-Embedding-0.6B:1024
# 需要 `uv run --with sentence-transformers ...` 或安装 sentence-transformers。
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
ASCII = re.compile(r"[A-Za-z0-9]+")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Log:
    def __init__(self) -> None:
        self.fh = None
        self.path: Path | None = None

    def attach(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = path.open("a", encoding="utf-8")

    def __call__(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        if self.fh:
            self.fh.write(line + "\n")
            self.fh.flush()


log = Log()


def read_key(name: str) -> str:
    key = os.environ.get(name, "")
    if key:
        return key
    for p in (Path.home() / ".hermes/.env", Path.home() / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def parse_upload_date(s: str | None) -> str | None:
    if not s:
        return None
    s = str(s)
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def norm_chars(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def jieba_tokens(text: str) -> list[str]:
    import jieba
    return [w.strip() for w in jieba.cut_for_search(text) if w.strip()]


_JIEBA_DICTS_LOADED: set[str] = set()


def load_jieba_terms(con: sqlite3.Connection) -> None:
    """查询端加载与建库端相同的自定义词，避免地名 token 边界不一致。"""
    import jieba
    path = con.execute("PRAGMA database_list").fetchone()[2]
    if path in _JIEBA_DICTS_LOADED:
        return
    try:
        terms = [r[0] for r in con.execute("SELECT term FROM jieba_terms")]
    except sqlite3.OperationalError:
        terms = []
    for w in terms:
        jieba.add_word(w)
    _JIEBA_DICTS_LOADED.add(path)


def bigram_tokens(text: str) -> list[str]:
    out: list[str] = []
    for part in re.findall(r"[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+", text):
        if part.isascii():
            out.append(part.lower())
            continue
        chars = list(part)
        out.extend(chars)  # 单字，保证 1 字查询可命中
        out.extend(chars[i] + chars[i + 1] for i in range(len(chars) - 1))
    return out


def fts_quote(tokens: list[str], op: str = "or") -> str:
    q = [f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens if t]
    return f" {op.upper()} ".join(q)


def fts_query_tokens(text: str, mode: str) -> str:
    if mode == "fts_jieba":
        return fts_quote(jieba_tokens(text), "or")
    if mode == "fts_bigram":
        return fts_quote(bigram_tokens(text), "or")
    return text.replace('"', '""')


def build_custom_dict(segments: list[dict], metadata: dict[str, dict]) -> set[str]:
    words: set[str] = set()
    for d in segments:
        bvid = d.get("bvid") or ""
        m = metadata.get(bvid) or {}
        for w in (m.get("hotwords") or []):
            w = str(w).strip()
            if 2 <= len(w) <= 20:
                words.add(w)
        for w in (d.get("title") or "", m.get("collection") or "", m.get("uploader") or ""):
            for x in re.split(r"[、，,\s/|·—\-]+", w or ""):
                x = x.strip()
                if 2 <= len(x) <= 20:
                    words.add(x)
        for s in d.get("sections") or []:
            for x in re.split(r"[、，,\s/|·—\-:：()（）【】]+", s.get("title") or ""):
                x = x.strip()
                if 2 <= len(x) <= 20:
                    words.add(x)
    return words


SCHEMA = """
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
  video_id TEXT NOT NULL,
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

CREATE TABLE passages (
  id INTEGER PRIMARY KEY,
  passage_uid TEXT UNIQUE NOT NULL,
  video_id TEXT NOT NULL,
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
  source_id TEXT,
  content_hash TEXT
);
CREATE INDEX idx_passages_video ON passages(video_id);
CREATE INDEX idx_passages_section ON passages(section_uid);
CREATE INDEX idx_passages_collection ON passages(collection);

CREATE VIRTUAL TABLE passages_fts_jieba USING fts5(
  passage_uid UNINDEXED,
  tokens,
  tokenize='unicode61'
);
CREATE VIRTUAL TABLE passages_fts_bigram USING fts5(
  passage_uid UNINDEXED,
  tokens,
  tokenize='unicode61'
);

-- 建库时用的 jieba 自定义词；查询时必须加载同一份，保证 token 边界一致
CREATE TABLE jieba_terms (
  term TEXT PRIMARY KEY
);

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
"""


def connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA foreign_keys=ON")
    return con


def load_metadata(subtitles: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in subtitles.rglob("metadata.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("bvid"):
                out[str(d["bvid"])] = d
        except Exception:
            pass
    return out


def cmd_build(args) -> int:
    derived = Path(args.derived).resolve()
    subtitles = Path(args.subtitles).resolve()
    db = Path(args.db).resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists() and not args.force:
        log(f"✗ {db} 已存在；重建请加 --force")
        return 2
    if db.exists():
        db.unlink()
    metadata = load_metadata(subtitles)
    seg_files = sorted(derived.rglob("segments.json"))
    if args.limit:
        seg_files = seg_files[:args.limit]
    segments: list[dict] = []
    for p in seg_files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("video_id") and d.get("sections"):
                segments.append(d)
        except Exception as e:
            log(f"  ✗ 跳过 {p}: {e}")
    log(f"读取 {len(segments)} 条视频 / {len(metadata)} 条 metadata")

    import jieba
    words = build_custom_dict(segments, metadata)
    for w in sorted(words):
        jieba.add_word(w)
    log(f"jieba 自定义词典 {len(words)} 个词")

    con = connect(db)
    con.executescript(SCHEMA)
    if words:
        con.executemany("INSERT OR IGNORE INTO jieba_terms(term) VALUES(?)",
                        [(w,) for w in sorted(words)])
    ns = nv = nsec = npass = 0
    for d in segments:
        bvid = d.get("bvid") or ""
        vid = d.get("video_id") or f"BILI:{bvid}"
        m = metadata.get(bvid) or {}
        title = d.get("title") or m.get("title") or vid
        up = d.get("uploader") or m.get("uploader") or ""
        coll = d.get("collection") or m.get("collection")
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else ""
        published = parse_upload_date(m.get("upload_date"))
        fetched = m.get("fetched_at")
        collected = fetched or d.get("segmented_at")
        derived_at = d.get("segmented_at")
        content_hash = hashlib.sha256(
            "".join(p.get("raw_text", "") for s in d.get("sections", []) for p in s.get("passages", [])).encode()
        ).hexdigest()
        src = d.get("source") or {}
        con.execute(
            "INSERT OR REPLACE INTO sources(source_id,source_type,source_uri,title,publisher,"
            "published_at,fetched_at,collected_at,content_hash,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (vid, "video", url, title, up, published, fetched, collected, content_hash,
             json.dumps({"subtitle_source": src.get("subtitle_source"),
                         "hardsub": src.get("hardsub"), "degraded": src.get("degraded") or []},
                        ensure_ascii=False)),
        )
        con.execute(
            "INSERT OR REPLACE INTO videos(video_id,bvid,source_id,title,uploader,collection,url,"
            "duration_s,published_at,fetched_at,collected_at,derived_at,subtitle_source,"
            "hardsub_verdict,degraded_json,summary,section_count,passage_count,quality_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (vid, bvid, vid, title, up, coll, url, d.get("duration_s"), published, fetched,
             collected, derived_at, src.get("subtitle_source"), src.get("hardsub"),
             json.dumps(src.get("degraded") or [], ensure_ascii=False), None,
             len(d.get("sections") or []),
             sum(len(s.get("passages") or []) for s in d.get("sections") or []),
             json.dumps({"warnings": d.get("warnings") or []}, ensure_ascii=False)),
        )
        nv += 1
        for s in d.get("sections") or []:
            sid = s.get("section_id") or ""
            suid = f"{vid}:{sid}"
            con.execute(
                "INSERT OR REPLACE INTO sections(section_uid,video_id,section_id,title,summary,"
                "start_line,end_line,start,end,raw_text,chars) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (suid, vid, sid, s.get("title"), s.get("summary"),
                 s.get("start_line"), s.get("end_line"), s.get("start"), s.get("end"),
                 s.get("raw_text"), s.get("chars")),
            )
            nsec += 1
            for p in s.get("passages") or []:
                puid = f"{vid}:{p.get('passage_id')}"
                text = p.get("clean_text") or p.get("text") or ""
                raw = p.get("raw_text") or text
                con.execute(
                    "INSERT OR REPLACE INTO passages(passage_uid,video_id,bvid,section_uid,"
                    "section_id,passage_id,start_line,end_line,start,end,url,text,raw_text,"
                    "section_title,section_summary,video_title,uploader,collection,chars,"
                    "text_match,warnings_json,published_at,fetched_at,collected_at,derived_at,"
                    "source_id,content_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (puid, vid, bvid, suid, sid, p.get("passage_id"), p.get("start_line"),
                     p.get("end_line"), p.get("start"), p.get("end"), p.get("url"), text, raw,
                     s.get("title"), s.get("summary"), title, up, coll, len(text),
                     p.get("text_match"), json.dumps(p.get("warnings") or [], ensure_ascii=False),
                     published, fetched, collected, derived_at, vid, content_hash),
                )
                npass += 1
                # FTS 行：rowid 与 passages.id 对齐
                rowid = con.execute("SELECT id FROM passages WHERE passage_uid=?", (puid,)).fetchone()[0]
                con.execute("INSERT INTO passages_fts_jieba(rowid,passage_uid,tokens) VALUES(?,?,?)",
                            (rowid, puid, " ".join(jieba_tokens(text))))
                con.execute("INSERT INTO passages_fts_bigram(rowid,passage_uid,tokens) VALUES(?,?,?)",
                            (rowid, puid, " ".join(bigram_tokens(text))))
    con.commit()
    con.execute("INSERT INTO passages_fts_jieba(passages_fts_jieba) VALUES('optimize')")
    con.execute("INSERT INTO passages_fts_bigram(passages_fts_bigram) VALUES('optimize')")
    con.commit()
    log(f"完成：sources {nv} / sections {nsec} / passages {npass} → {db}")
    con.close()
    return 0


_LOCAL_MODELS: dict[str, object] = {}


def call_local_embeddings(model_name: str, texts: list[str], dim: int,
                          batch_size: int = 16) -> tuple[np.ndarray, dict]:
    try:
        from sentence_transformers import SentenceTransformer
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("本地 embedding 需要 sentence-transformers："
                           "uv run --with sentence-transformers ...") from e
    key = f"{model_name}@{dim}"
    model = _LOCAL_MODELS.get(key)
    if model is None:
        log(f"  加载本地模型 {model_name}（首次会下载）...")
        import torch
        model = SentenceTransformer(model_name, device="cpu",
                                    model_kwargs={"dtype": torch.float32})
        _LOCAL_MODELS[key] = model
    vecs = model.encode(texts, batch_size=batch_size, normalize_embeddings=True,
                        show_progress_bar=False, convert_to_numpy=True)
    vecs = np.asarray(vecs, dtype=np.float32)
    if vecs.shape[1] > dim:
        vecs = vecs[:, :dim]
        vecs /= (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)
    return vecs, {"prompt_tokens": 0, "total_tokens": 0, "cost": 0.0}


def call_embeddings(endpoint: str, key: str, model: str, dim: int,
                    texts: list[str]) -> tuple[np.ndarray, dict]:
    body = {"model": model, "input": texts, "dimensions": dim}
    last = None
    for attempt in range(6):
        req = urllib.request.Request(
            endpoint, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                     "User-Agent": UA, "x-opencode-session": str(uuid.uuid4())},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                d = json.loads(r.read())
            vecs = np.asarray([x["embedding"] for x in d["data"]], dtype=np.float32)
            return vecs, d.get("usage") or {}
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 529) or attempt == 5:
                raise
            wait = min(90, 5 * (2 ** attempt))
            log(f"  ⚠ embeddings HTTP {e.code}，{wait}s 后重试（{attempt + 1}/5）")
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 5:
                raise
            wait = min(30, 3 * (2 ** attempt))
            log(f"  ⚠ embeddings {type(e).__name__}，{wait}s 后重试（{attempt + 1}/5）")
            time.sleep(wait)
    raise RuntimeError(f"embeddings 失败：{last}")


def parse_specs(s: str | None) -> list[tuple[str, int]]:
    if not s:
        return list(DEFAULT_SPECS)
    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        model, dim = part.rsplit(":", 1)
        out.append((model, int(dim)))
    return out


def cmd_embed(args) -> int:
    db = Path(args.db).resolve()
    if not db.exists():
        log(f"✗ {db} 不存在，先 build")
        return 2
    specs = parse_specs(args.specs)
    need_api = any(not m.startswith("local:") for m, _ in specs)
    key = read_key(args.key_env) if need_api else ""
    if need_api and not key:
        log(f"✗ 没有 {args.key_env}（本地模型用 local: 前缀，不需要 key）")
        return 2
    con = connect(db)
    rows = con.execute("SELECT passage_uid, text FROM passages ORDER BY id").fetchall()
    log(f"待向量化 passage：{len(rows)}；模型：{specs}")
    for model, dim in specs:
        run_id = uuid.uuid4().hex
        started = now()
        con.execute("INSERT INTO embedding_runs(run_id,model,dim,passages,prompt_tokens,cost,"
                    "started_at,status) VALUES(?,?,?,?,?,?,?,?)",
                    (run_id, model, dim, len(rows), 0, 0.0, started, "running"))
        con.commit()
        if args.force:
            con.execute("DELETE FROM embeddings WHERE model=? AND dim=?", (model, dim))
        existing = {r[0] for r in con.execute(
            "SELECT passage_uid FROM embeddings WHERE model=? AND dim=?", (model, dim))}
        todo = [r for r in rows if r[0] not in existing]
        have = len(rows) - len(todo)
        if not todo:
            log(f"  {model}@{dim} 已完成 {have}/{len(rows)}，跳过")
            con.execute("UPDATE embedding_runs SET status='complete',finished_at=? WHERE run_id=?",
                        (now(), run_id))
            con.commit()
            continue
        done = have
        tokens = 0
        cost = 0.0
        t0 = time.time()
        for i in range(0, len(todo), args.batch):
            batch = todo[i:i + args.batch]
            ids = [x[0] for x in batch]
            texts = [x[1] for x in batch]
            if model.startswith("local:"):
                vecs, usage = call_local_embeddings(model[6:], texts, dim, args.batch)
            else:
                vecs, usage = call_embeddings(args.endpoint, key, model, dim, texts)
            for puid, vec in zip(ids, vecs):
                arr = np.asarray(vec, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                con.execute("INSERT OR REPLACE INTO embeddings(passage_uid,model,dim,vector,norm,created_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (puid, model, dim, sqlite3.Binary(arr.tobytes()), norm, now()))
            tokens += int(usage.get("prompt_tokens") or 0)
            cost += float(usage.get("cost") or (usage.get("opencode") or {}).get("list_cost") or 0)
            done += len(batch)
            con.commit()
            log(f"  {model}@{dim}: {done}/{len(rows)}  tokens={tokens}  ${cost:.4f}")
            time.sleep(args.sleep)
        con.execute("UPDATE embedding_runs SET passages=?,prompt_tokens=?,cost=?,finished_at=?,status='complete' "
                    "WHERE run_id=?", (done, tokens, cost, now(), run_id))
        con.commit()
        log(f"  ✓ {model}@{dim} {done} 条 / {tokens} tokens / ${cost:.4f} / {time.time()-t0:.0f}s")
    con.close()
    return 0


def search_media_vector(con: sqlite3.Connection, endpoint: str, key: str, model: str,
                        dim: int, query: str, k: int, min_value: int = 0) -> list[tuple[str, float]]:
    sql = ("SELECT e.media_id,e.vector,e.norm FROM media_embeddings e "
           "JOIN media m ON m.media_id=e.media_id WHERE e.model=? AND e.dim=?")
    params: list = [model, dim]
    if min_value > 0:
        sql += " AND m.value >= ?"
        params.append(min_value)
    rows = con.execute(sql, params).fetchall()
    if not rows:
        return []
    mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    norms = np.asarray([r[2] for r in rows], dtype=np.float32)
    q = embed_query(endpoint, key, model, dim, query)
    qn = float(np.linalg.norm(q)) or 1.0
    scores = (mat @ q) / (norms * qn + 1e-9)
    idx = np.argsort(-scores)[:k]
    return [(rows[int(i)][0], float(scores[int(i)])) for i in idx]


def search_fts(con: sqlite3.Connection, mode: str, query: str, k: int,
               collection: str | None = None) -> list[tuple[str, float]]:
    table = {"fts_jieba": "passages_fts_jieba",
             "fts_bigram": "passages_fts_bigram"}[mode]
    q = fts_query_tokens(query, mode)
    if not q:
        return []
    # 默认只查索引，不 join 原文表；collection 是本地便利过滤，生产应把
    # collection 作为索引 metadata，而不是在召回阶段回表。
    if collection:
        sql = (f"SELECT f.passage_uid, bm25({table}) AS score FROM {table} f "
               "JOIN passages p ON p.passage_uid=f.passage_uid "
               f"WHERE {table} MATCH ? AND p.collection = ?")
        params: list = [q, collection]
    else:
        sql = (f"SELECT passage_uid, bm25({table}) AS score FROM {table} "
               f"WHERE {table} MATCH ?")
        params = [q]
    sql += f" ORDER BY score LIMIT {int(k)}"
    try:
        return [(r[0], float(r[1])) for r in con.execute(sql, params)]
    except sqlite3.OperationalError as e:
        log(f"  fts error: {e}")
        return []


def embed_query(endpoint: str, key: str, model: str, dim: int, query: str) -> np.ndarray:
    if model.startswith("local:"):
        name = model[6:]
        # Qwen3-Embedding 官方建议：query 加 instruction，document 不加
        if "qwen" in name.lower():
            query = "Instruct: 给定中文旅游问题，检索能回答该问题的段落\nQuery: " + query
        vecs, _ = call_local_embeddings(name, [query], dim, 1)
    else:
        vecs, _ = call_embeddings(endpoint, key, model, dim, [query])
    return vecs[0]


def search_vector(con: sqlite3.Connection, endpoint: str, key: str, model: str,
                  dim: int, query: str, k: int,
                  collection: str | None = None) -> list[tuple[str, float]]:
    # 默认只读向量表；collection 过滤是本地便利，生产用 Vectorize metadata filter。
    if collection:
        sql = ("SELECT e.passage_uid, e.vector, e.norm FROM embeddings e "
               "JOIN passages p ON p.passage_uid=e.passage_uid "
               "WHERE e.model=? AND e.dim=? AND p.collection=? ORDER BY e.passage_uid")
        params: tuple = (model, dim, collection)
    else:
        sql = ("SELECT passage_uid, vector, norm FROM embeddings "
               "WHERE model=? AND dim=? ORDER BY passage_uid")
        params = (model, dim)
    rows = con.execute(sql, params).fetchall()
    if not rows:
        return []
    mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    norms = np.asarray([r[2] for r in rows], dtype=np.float32)
    q = embed_query(endpoint, key, model, dim, query)
    qn = float(np.linalg.norm(q)) or 1.0
    scores = (mat @ q) / (norms * qn + 1e-9)
    idx = np.argsort(-scores)[:k]
    return [(rows[int(i)][0], float(scores[int(i)])) for i in idx]


def cmd_search(args) -> int:
    db = Path(args.db).resolve()
    con = connect(db)
    if args.mode.startswith("fts_"):
        if args.mode == "fts_jieba":
            load_jieba_terms(con)
        res = search_fts(con, args.mode, args.query, args.k, args.collection)
    elif args.mode == "media":
        q = fts_query_tokens(args.query, "fts_bigram")
        if not q:
            con.close()
            return 0
        sql = ("SELECT m.media_id,m.source_type,m.source_id,m.t,m.url,m.image_url,m.local_path,"
               "m.caption,m.value,m.confidence,bm25(media_fts_bigram) AS score "
               "FROM media_fts_bigram f JOIN media m ON m.media_id=f.media_id "
               "WHERE media_fts_bigram MATCH ?")
        params: list = [q]
        if args.min_value > 0:
            sql += " AND m.value >= ?"
            params.append(args.min_value)
        sql += f" ORDER BY score LIMIT {int(args.k)}"
        rows = con.execute(sql, params).fetchall()
        for r in rows:
            print(json.dumps({
                "media_id": r[0], "source_type": r[1], "source_id": r[2],
                "t": r[3], "url": r[4], "image_url": r[5], "local_path": r[6],
                "caption": r[7], "value": r[8], "confidence": r[9],
                "score": round(float(r[10]), 5), "mode": "media",
            }, ensure_ascii=False))
        con.close()
        return 0
    elif args.mode == "media_vector":
        need_api = not args.model.startswith("local:")
        key = read_key(args.key_env) if need_api else ""
        if need_api and not key:
            log(f"✗ 没有 {args.key_env}")
            return 2
        res = search_media_vector(con, args.endpoint, key, args.model, args.dim,
                                  args.query, args.k, args.min_value)
        if res:
            uids = [u for u, _ in res]
            marks = ",".join("?" * len(uids))
            rows = con.execute(
                "SELECT media_id,source_type,source_id,t,url,image_url,local_path,caption,value,confidence "
                f"FROM media WHERE media_id IN ({marks})", uids).fetchall()
            by = {r[0]: r for r in rows}
            for mid, score in res:
                r = by.get(mid)
                if not r:
                    continue
                print(json.dumps({
                    "media_id": r[0], "source_type": r[1], "source_id": r[2],
                    "t": r[3], "url": r[4], "image_url": r[5], "local_path": r[6],
                    "caption": r[7], "value": r[8], "confidence": r[9],
                    "score": round(score, 5), "mode": "media_vector",
                }, ensure_ascii=False))
        con.close()
        return 0
    elif args.mode == "vector":
        need_api = not args.model.startswith("local:")
        key = read_key(args.key_env) if need_api else ""
        if need_api and not key:
            log(f"✗ 没有 {args.key_env}")
            return 2
        res = search_vector(con, args.endpoint, key, args.model, args.dim,
                            args.query, args.k, args.collection)
    elif args.mode in ("hybrid", "hybrid_jieba"):
        need_api = not args.model.startswith("local:")
        key = read_key(args.key_env) if need_api else ""
        if need_api and not key:
            log(f"✗ 没有 {args.key_env}")
            return 2
        fts_mode = "fts_jieba" if args.mode == "hybrid_jieba" else "fts_bigram"
        if fts_mode == "fts_jieba":
            load_jieba_terms(con)
        a = search_fts(con, fts_mode, args.query, max(50, args.k * 5), args.collection)
        b = search_vector(con, args.endpoint, key, args.model, args.dim,
                          args.query, max(50, args.k * 5), args.collection)
        rr: dict[str, float] = {}
        for rank, (uid, _) in enumerate(a, 1):
            rr[uid] = rr.get(uid, 0.0) + 1.0 / (60 + rank)
        for rank, (uid, _) in enumerate(b, 1):
            rr[uid] = rr.get(uid, 0.0) + 1.0 / (60 + rank)
        res = sorted(rr.items(), key=lambda x: -x[1])[:args.k]
    else:
        log("未知 mode")
        return 2
    # 召回阶段只拿 id + score；融合后再一次性回表取原文与元数据。
    by_uid: dict[str, tuple] = {}
    if res:
        uids = [u for u, _ in res]
        marks = ",".join("?" * len(uids))
        rows = con.execute(
            "SELECT passage_uid,video_id,url,start,end,text,section_title,video_title,collection "
            f"FROM passages WHERE passage_uid IN ({marks})", uids).fetchall()
        by_uid = {r[0]: r for r in rows}
    for uid, score in res:
        row = by_uid.get(uid)
        if not row:
            continue
        print(json.dumps({
            "passage_uid": uid, "video_id": row[1], "url": row[2],
            "start": row[3], "end": row[4], "score": round(score, 5),
            "text": row[5] if args.full else row[5][:300], "section_title": row[6],
            "video_title": row[7], "collection": row[8], "mode": args.mode,
        }, ensure_ascii=False))
    con.close()
    return 0


def cmd_stats(args) -> int:
    con = connect(Path(args.db).resolve())
    for t in ("sources", "videos", "sections", "passages", "articles"):
        try:
            n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"{t}: {n}")
        except sqlite3.OperationalError:
            pass
    for model, dim, n in con.execute(
            "SELECT model,dim,COUNT(*) FROM embeddings GROUP BY model,dim ORDER BY model,dim"):
        print(f"embedding {model}@{dim}: {n}")
    try:
        print("media:", con.execute("SELECT COUNT(*) FROM media").fetchone()[0])
        for model, dim, n in con.execute(
                "SELECT model,dim,COUNT(*) FROM media_embeddings GROUP BY model,dim ORDER BY model,dim"):
            print(f"media_embedding {model}@{dim}: {n}")
    except sqlite3.OperationalError:
        pass
    con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="知识库全文/向量索引")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--derived", default=DEFAULT_DERIVED)
    b.add_argument("--subtitles", default=DEFAULT_SUBTITLES)
    b.add_argument("--db", default=DEFAULT_DB)
    b.add_argument("--limit", type=int, default=0)
    b.add_argument("--force", action="store_true")
    b.set_defaults(func=cmd_build)

    e = sub.add_parser("embed")
    e.add_argument("--db", default=DEFAULT_DB)
    e.add_argument("--endpoint", default=DEFAULT_EMBED_ENDPOINT)
    e.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    e.add_argument("--specs", default=None,
                   help="逗号分隔 model:dim；默认 qwen1024,qwen512,gemini1024")
    e.add_argument("--batch", type=int, default=32)
    e.add_argument("--sleep", type=float, default=0.5)
    e.add_argument("--force", action="store_true")
    e.set_defaults(func=cmd_embed)

    s = sub.add_parser("search")
    s.add_argument("--db", default=DEFAULT_DB)
    s.add_argument("--mode", required=True,
                   choices=["fts_jieba", "fts_bigram", "vector", "hybrid", "hybrid_jieba",
                            "media", "media_vector"])
    s.add_argument("--query", required=True)
    s.add_argument("--k", type=int, default=10)
    s.add_argument("--min-value", type=int, default=0, help="media 模式：只返回 value>=N")
    s.add_argument("--full", action="store_true", help="返回完整 passage 文本（默认截断 300 字）")
    s.add_argument("--collection", default=None)
    s.add_argument("--model", default="qwen3-embedding-8b")
    s.add_argument("--dim", type=int, default=1024)
    s.add_argument("--endpoint", default=DEFAULT_EMBED_ENDPOINT)
    s.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    s.set_defaults(func=cmd_search)

    st = sub.add_parser("stats")
    st.add_argument("--db", default=DEFAULT_DB)
    st.set_defaults(func=cmd_stats)

    args = ap.parse_args()
    log_dir = Path("logs") / ("embed" if args.cmd == "embed" else "index")
    log.attach(log_dir / f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
