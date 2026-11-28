#!/usr/bin/env python3
"""import_media.py — 把视频截图描述和文章图片描述导入知识库。

数据源：
  subtitles/**/snap/shots.jsonl   (vision 字段)
  articles/**/article_images.jsonl

表：
  media / media_fts_bigram / media_embeddings
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402

DEFAULT_DB = "knowledge/knowledge.db"
DEFAULT_MODEL = "qwen3-embedding-8b"
DEFAULT_DIM = 1024


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS media (
      media_id TEXT PRIMARY KEY,
      source_type TEXT NOT NULL,
      source_id TEXT,
      section_uid TEXT,
      t REAL,
      url TEXT,
      image_url TEXT,
      local_path TEXT,
      caption TEXT,
      value INTEGER,
      confidence REAL,
      model TEXT,
      prompt_version TEXT,
      image_sha256 TEXT,
      created_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_media_source ON media(source_type, source_id);
    CREATE VIRTUAL TABLE IF NOT EXISTS media_fts_bigram USING fts5(
      media_id UNINDEXED,
      caption,
      tokenize='unicode61'
    );
    CREATE TABLE IF NOT EXISTS media_embeddings (
      media_id TEXT NOT NULL,
      model TEXT NOT NULL,
      dim INTEGER NOT NULL,
      vector BLOB NOT NULL,
      norm REAL NOT NULL,
      created_at TEXT NOT NULL,
      PRIMARY KEY (media_id, model, dim)
    );
    CREATE INDEX IF NOT EXISTS idx_media_embeddings_model ON media_embeddings(model, dim);
    """)
    con.commit()


def upsert(con: sqlite3.Connection, rec: dict) -> None:
    con.execute(
        "INSERT INTO media(media_id,source_type,source_id,section_uid,t,url,image_url,local_path,"
        "caption,value,confidence,model,prompt_version,image_sha256,created_at) "
        "VALUES(:media_id,:source_type,:source_id,:section_uid,:t,:url,:image_url,:local_path,"
        ":caption,:value,:confidence,:model,:prompt_version,:image_sha256,:created_at) "
        "ON CONFLICT(media_id) DO UPDATE SET source_type=excluded.source_type,"
        "source_id=excluded.source_id,section_uid=excluded.section_uid,t=excluded.t,"
        "url=excluded.url,image_url=excluded.image_url,local_path=excluded.local_path,"
        "caption=excluded.caption,value=excluded.value,confidence=excluded.confidence,"
        "model=excluded.model,prompt_version=excluded.prompt_version,"
        "image_sha256=excluded.image_sha256,created_at=excluded.created_at",
        rec)
    rowid = con.execute("SELECT rowid FROM media WHERE media_id=?", (rec["media_id"],)).fetchone()[0]
    con.execute("DELETE FROM media_fts_bigram WHERE media_id=?", (rec["media_id"],))
    con.execute("INSERT INTO media_fts_bigram(rowid,media_id,caption) VALUES(?,?,?)",
                (rowid, rec["media_id"], " ".join(kb.bigram_tokens(rec["caption"] or ""))))


def video_shots(repo: Path) -> list[dict]:
    out = []
    for jp in repo.glob("subtitles/**/snap/shots.jsonl"):
        vdir = jp.parent.parent
        mp = vdir / "metadata.json"
        if not mp.exists():
            continue
        meta = json.loads(mp.read_text(encoding="utf-8"))
        bvid = meta.get("bvid") or meta.get("video_id", "").replace("BILI:", "")
        if not bvid:
            continue
        for line in jp.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            v = r.get("vision") or {}
            if not v.get("description"):
                continue
            t = float(r.get("t") or 0)
            f = vdir / "snap" / r.get("file", "")
            out.append({
                "media_id": f"BILI:{bvid}:shot:{int(t)}",
                "source_type": "video_shot",
                "source_id": f"BILI:{bvid}",
                "section_uid": None,
                "t": t,
                "url": r.get("url") or f"https://www.bilibili.com/video/{bvid}?t={int(t)}",
                "image_url": "",
                "local_path": str(f.resolve().relative_to(repo)) if f.exists() else "",
                "caption": v["description"],
                "value": int(v.get("value") or 0),
                "confidence": float(v.get("confidence") or 0),
                "model": v.get("model", ""),
                "prompt_version": v.get("prompt_version", ""),
                "image_sha256": v.get("image_sha256", ""),
                "created_at": v.get("created_at") or now(),
            })
    return out


def article_images(repo: Path) -> list[dict]:
    out = []
    for jp in repo.glob("articles/**/article_images.jsonl"):
        for line in jp.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if not r.get("description"):
                continue
            out.append({
                "media_id": r["media_id"],
                "source_type": "article_image",
                "source_id": r.get("source_id", ""),
                "section_uid": None,
                "t": None,
                "url": r.get("url", ""),
                "image_url": r.get("image_url", ""),
                "local_path": r.get("local_path", ""),
                "caption": r["description"],
                "value": int(r.get("value") or 0),
                "confidence": float(r.get("confidence") or 0),
                "model": r.get("model", ""),
                "prompt_version": r.get("prompt_version", ""),
                "image_sha256": r.get("image_sha256", ""),
                "created_at": r.get("created_at") or now(),
            })
    return out


def embed_media(con: sqlite3.Connection, endpoint: str, key: str,
                model: str, dim: int, batch: int) -> tuple[int, float]:
    rows = con.execute(
        "SELECT m.media_id,m.caption FROM media m "
        "LEFT JOIN media_embeddings e ON e.media_id=m.media_id AND e.model=? AND e.dim=? "
        "WHERE e.media_id IS NULL AND m.caption IS NOT NULL ORDER BY m.media_id",
        (model, dim)).fetchall()
    if not rows:
        return 0, 0.0
    total = 0
    cost = 0.0
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        texts = [r[1][:2000] for r in part]
        vecs, usage = kb.call_embeddings(endpoint, key, model, dim, texts)
        cost += float(usage.get("cost") or 0)
        for (mid, _), vec in zip(part, vecs):
            arr = np.asarray(vec, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            con.execute("INSERT OR REPLACE INTO media_embeddings(media_id,model,dim,vector,norm,created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (mid, model, dim, sqlite3.Binary(arr.tobytes()), norm, now()))
        total += len(part)
        con.commit()
        print(f"  media embed {total}/{len(rows)} ${cost:.4f}", flush=True)
    return total, cost


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--dim", type=int, default=DEFAULT_DIM)
    ap.add_argument("--embed", action="store_true")
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--sleep", type=float, default=1.0)
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    db = Path(args.db).resolve()
    con = kb.connect(db)
    ensure_schema(con)
    shots = video_shots(repo)
    arts = article_images(repo)
    print(f"video shots {len(shots)} / article images {len(arts)}")
    for r in shots + arts:
        upsert(con, r)
    con.execute("INSERT INTO media_fts_bigram(media_fts_bigram) VALUES('optimize')")
    con.commit()
    print("media", con.execute("SELECT COUNT(*) FROM media").fetchone()[0],
          "fts", con.execute("SELECT COUNT(*) FROM media_fts_bigram").fetchone()[0])
    if args.embed:
        key = kb.read_key(kb.DEFAULT_KEY_ENV)
        if not key:
            print(f"✗ 没有 {kb.DEFAULT_KEY_ENV}")
            return 2
        n, cost = embed_media(con, kb.DEFAULT_EMBED_ENDPOINT, key, args.model, args.dim, args.batch)
        print(f"media embeddings {n} / ${cost:.4f}")
        time.sleep(args.sleep)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
