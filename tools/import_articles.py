#!/usr/bin/env python3
"""import_articles.py — 把 articles/ 下的 Markdown 文章导入知识库。

- 不重建现有索引
- 文章 ID: BILI:article:{cv_id}
- section/passage 命名与视频一致
- 只写 text + bigram FTS；向量由 kb_index.py embed 增量补
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_md(s: str) -> str:
    s = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"^[>#\-\*\s]+", "", s, flags=re.M)
    s = re.sub(r"[*_`]+", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def safe_int(v) -> int | None:
    try:
        return int(v)
    except Exception:
        return None


def split_sections(md: str) -> list[dict]:
    lines = md.splitlines()
    sections = []
    title = ""
    buf = []
    cur = "正文"
    for line in lines:
        if line.startswith("# ") and not title:
            title = clean_md(line)
            continue
        if line.startswith("## "):
            if buf and "".join(buf).strip():
                sections.append({"title": cur, "body": "\n".join(buf)})
            cur = clean_md(line[3:])
            buf = []
            continue
        if line.startswith("> 作者：") or line.startswith("> 发布：") or line.startswith("> 原文："):
            continue
        buf.append(line)
    if buf and "".join(buf).strip():
        sections.append({"title": cur, "body": "\n".join(buf)})
    return [s for s in sections if len(clean_md(s["body"])) >= 80]


def chunk_text(text: str, min_chars: int = 200, max_chars: int = 500) -> list[str]:
    text = clean_md(text)
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    out = []
    buf = ""
    for p in paras:
        if len(p) > max_chars:
            if buf:
                out.append(buf)
                buf = ""
            # 按句号切大段
            parts = re.split(r"(?<=[。！？!?])", p)
            tmp = ""
            for part in parts:
                if len(tmp) + len(part) > max_chars and len(tmp) >= min_chars:
                    out.append(tmp.strip())
                    tmp = ""
                tmp += part
            if tmp.strip():
                out.append(tmp.strip())
            continue
        if len(buf) + len(p) + 1 > max_chars and len(buf) >= min_chars:
            out.append(buf.strip())
            buf = p
        else:
            buf = (buf + "\n" + p).strip() if buf else p
    if buf.strip():
        out.append(buf.strip())
    # 过短的合并到前一段
    merged = []
    for p in out:
        if merged and len(p) < min_chars and len(merged[-1]) + len(p) <= max_chars + 100:
            merged[-1] = merged[-1] + "\n" + p
        else:
            merged.append(p)
    return merged


def ensure_schema(con: sqlite3.Connection) -> None:
    for table in ("sections", "passages"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if "source_type" not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN source_type TEXT NOT NULL DEFAULT 'video'")
        if "source_id" not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN source_id TEXT")
    con.execute("""
      CREATE TABLE IF NOT EXISTS articles (
        article_id TEXT PRIMARY KEY,
        opus_id TEXT,
        title TEXT,
        author TEXT,
        url TEXT,
        summary TEXT,
        published_at TEXT,
        collected_at TEXT,
        content_hash TEXT,
        extra_json TEXT
      )
    """)
    con.execute("UPDATE sections SET source_id=video_id WHERE source_id IS NULL")
    con.execute("UPDATE passages SET source_id=video_id WHERE source_id IS NULL")
    con.commit()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=kb.DEFAULT_DB)
    ap.add_argument("--articles", default="articles/开元心旅行")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    db = Path(args.db).resolve()
    root = Path(args.articles).resolve()
    if not db.exists() or not root.exists():
        print(f"✗ 缺少 {db} 或 {root}")
        return 2
    con = kb.connect(db)
    ensure_schema(con)
    meta_files = sorted(root.glob("*/metadata.json"))
    n_art = n_sec = n_pass = 0
    for mp in meta_files:
        m = json.loads(mp.read_text(encoding="utf-8"))
        aid = f"BILI:article:{m['id']}"
        d = mp.parent
        md_path = d / "article.md"
        if not md_path.exists():
            continue
        if not args.force and con.execute(
                "SELECT 1 FROM articles WHERE article_id=?", (aid,)).fetchone():
            print("跳过", aid, m.get("title", "")[:40])
            continue
        md = md_path.read_text(encoding="utf-8")
        title = m.get("title") or md.splitlines()[0].lstrip("# ").strip()
        author = m.get("author") or "开元心旅行"
        url = m.get("url") or m.get("opus_url") or ""
        published = m.get("publish_time") or m.get("pub_time") or ""
        collected = now()
        content_hash = hashlib.sha256(md.encode()).hexdigest()
        # 清理旧文章
        old = [r[0] for r in con.execute(
            "SELECT passage_uid FROM passages WHERE source_id=? AND source_type='article'", (aid,))]
        if old:
            marks = ",".join("?" * len(old))
            con.execute(f"DELETE FROM passages_fts_bigram WHERE passage_uid IN ({marks})", old)
            con.execute(f"DELETE FROM embeddings WHERE passage_uid IN ({marks})", old)
            con.execute("DELETE FROM passages WHERE source_id=? AND source_type='article'", (aid,))
            con.execute("DELETE FROM sections WHERE source_id=? AND source_type='article'", (aid,))
        con.execute("INSERT OR REPLACE INTO sources(source_id,source_type,source_uri,title,publisher,"
                    "published_at,fetched_at,collected_at,content_hash,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (aid, "article", url, title, author, published, collected, collected, content_hash,
                     json.dumps({"cv_id": m.get("id"), "source": "bilibili_article"}, ensure_ascii=False)))
        con.execute("INSERT OR REPLACE INTO articles(article_id,opus_id,title,author,url,summary,"
                    "published_at,collected_at,content_hash,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (aid, m.get("opus_id"), title, author, url, m.get("summary"), published,
                     collected, content_hash, json.dumps({"cv_id": m.get("id")}, ensure_ascii=False)))
        secs = split_sections(md)
        if not secs:
            secs = [{"title": "正文", "body": clean_md(md)}]
        for si, sec in enumerate(secs, 1):
            sid = f"s{si:03d}"
            suid = f"{aid}:{sid}"
            body = clean_md(sec["body"])
            con.execute("INSERT OR REPLACE INTO sections(section_uid,video_id,section_id,title,summary,"
                        "start_line,end_line,start,end,raw_text,chars,source_type,source_id) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (suid, aid, sid, sec["title"], body[:120] + ("…" if len(body) > 120 else ""),
                         None, None, None, None, body, len(body), "article", aid))
            n_sec += 1
            for pi, text in enumerate(chunk_text(sec["body"]), 1):
                pid = f"{sid}-p{pi:03d}"
                puid = f"{aid}:{pid}"
                con.execute("INSERT OR REPLACE INTO passages(passage_uid,video_id,bvid,section_uid,"
                            "section_id,passage_id,start_line,end_line,start,end,url,text,raw_text,"
                            "section_title,section_summary,video_title,uploader,collection,chars,"
                            "text_match,warnings_json,published_at,fetched_at,collected_at,derived_at,"
                            "source_id,content_hash,source_type) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (puid, aid, None, suid, sid, pid, None, None, None, None, url, text, text,
                             sec["title"], body[:120], title, author, "专栏文章", len(text), 1.0, "[]",
                             published, collected, collected, collected, aid, content_hash, "article"))
                rowid = con.execute("SELECT id FROM passages WHERE passage_uid=?", (puid,)).fetchone()[0]
                con.execute("INSERT INTO passages_fts_bigram(rowid,passage_uid,tokens) VALUES(?,?,?)",
                            (rowid, puid, " ".join(kb.bigram_tokens(text))))
                n_pass += 1
        n_art += 1
        con.commit()
        print(f"✓ {aid} {title[:40]} → {len(secs)} section / {sum(len(chunk_text(s['body'])) for s in secs)} pass")
    con.execute("INSERT INTO passages_fts_bigram(passages_fts_bigram) VALUES('optimize')")
    con.commit()
    con.close()
    print(f"完成：文章 {n_art} / section {n_sec} / passage {n_pass}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
