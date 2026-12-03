#!/usr/bin/env python3
"""export_bundle.py — 导出可发布的知识包（给外部索引服务导入）。

产物（默认 export/）：
  manifest.json        版本、模型、维度、计数、sha256
  passages.jsonl.gz    原文 + 元数据 + bigram tokens
  vectors.npz          ids + float32 matrix + model/dim

不重新 embedding；只从 knowledge.db 读取已有向量。
不在 Git 里提交 export/（见 .gitignore）。

用法：
  uv run python tools/export_bundle.py
  uv run python tools/export_bundle.py --model qwen3-embedding-8b --dim 1024
  uv run python tools/export_bundle.py --out dist/knowledge-20261126
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_index as kb  # noqa: E402

DEFAULT_DB = "knowledge/knowledge.db"
DEFAULT_OUT = "export"
DEFAULT_MODEL = "qwen3-embedding-8b"
DEFAULT_DIM = 1024


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--dim", type=int, default=DEFAULT_DIM)
    ap.add_argument("--no-tokens", action="store_true", help="不导出 bigram tokens（消费端自己生成）")
    ap.add_argument("--min-media-value", type=int, default=2,
                    help="只导出 value ≥ N 的媒体（默认 2；0=全部）")
    args = ap.parse_args()

    db = Path(args.db).resolve()
    if not db.exists():
        print(f"✗ {db} 不存在")
        return 2
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    rows = con.execute(
        "SELECT p.passage_uid,p.video_id,p.section_uid,p.start,p.end,p.url,p.text,"
        "p.section_title,p.video_title,p.collection,p.published_at,p.collected_at,"
        "p.content_hash,p.source_type,p.source_id,e.vector,e.norm "
        "FROM passages p JOIN embeddings e ON e.passage_uid=p.passage_uid "
        "WHERE e.model=? AND e.dim=? ORDER BY p.id", (args.model, args.dim)).fetchall()
    if not rows:
        print(f"✗ 没有 {args.model}@{args.dim} 的向量")
        return 2

    ids: list[str] = []
    vecs: list[np.ndarray] = []
    passages_path = out / "passages.jsonl.gz"
    with gzip.open(passages_path, "wt", encoding="utf-8") as f:
        for r in rows:
            puid, vid, suid, start, end, url, text, stitle, vtitle, coll, pub, col, ch, stype, sid, blob, norm = r
            arr = np.frombuffer(blob, dtype=np.float32)
            if arr.size != args.dim:
                print(f"✗ {puid} 维度 {arr.size} != {args.dim}")
                return 2
            ids.append(puid)
            vecs.append(arr)
            rec = {
                "passage_uid": puid,
                "video_id": vid,
                "section_uid": suid,
                "start": start,
                "end": end,
                "url": url,
                "text": text,
                "section_title": stitle,
                "video_title": vtitle,
                "collection": coll,
                "published_at": pub,
                "collected_at": col,
                "content_hash": ch,
                "source_type": stype,
                "source_id": sid,
            }
            if not args.no_tokens:
                rec["bigram_tokens"] = " ".join(kb.bigram_tokens(text or ""))
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    matrix = np.vstack(vecs).astype(np.float32)
    vectors_path = out / "vectors.npz"
    np.savez_compressed(vectors_path, ids=np.array(ids), matrix=matrix,
                        model=np.array(args.model), dim=np.array(args.dim))

    media_ids: list[str] = []
    media_vecs: list[np.ndarray] = []
    media_path = out / "media.jsonl.gz"
    media_vectors_path = out / "media_vectors.npz"
    try:
        media_rows = con.execute(
            "SELECT m.media_id,m.source_type,m.source_id,m.section_uid,m.t,m.url,m.image_url,"
            "m.local_path,m.caption,m.value,m.confidence,m.model,m.prompt_version,"
            "m.image_sha256,m.created_at,e.vector,e.norm "
            "FROM media m JOIN media_embeddings e ON e.media_id=m.media_id "
            "WHERE e.model=? AND e.dim=? AND COALESCE(m.value,0)>=? ORDER BY m.media_id",
            (args.model, args.dim, args.min_media_value)).fetchall()
    except sqlite3.OperationalError:
        media_rows = []
    if media_rows:
        with gzip.open(media_path, "wt", encoding="utf-8") as f:
            for r in media_rows:
                mid, stype, sid, suid, t, url, image_url, local_path, caption, value, conf, mmodel, pv, sha, created, blob, norm = r
                arr = np.frombuffer(blob, dtype=np.float32)
                if arr.size != args.dim:
                    print(f"✗ {mid} 维度 {arr.size} != {args.dim}")
                    return 2
                media_ids.append(mid)
                media_vecs.append(arr)
                rec = {
                    "media_id": mid, "source_type": stype, "source_id": sid,
                    "section_uid": suid, "t": t, "url": url, "image_url": image_url,
                    "local_path": local_path, "caption": caption, "value": value,
                    "confidence": conf, "model": mmodel, "prompt_version": pv,
                    "image_sha256": sha, "created_at": created,
                }
                if not args.no_tokens:
                    rec["bigram_tokens"] = " ".join(kb.bigram_tokens(caption or ""))
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        media_matrix = np.vstack(media_vecs).astype(np.float32)
        np.savez_compressed(media_vectors_path, ids=np.array(media_ids), matrix=media_matrix,
                            model=np.array(args.model), dim=np.array(args.dim))

    manifest = {
        "version": 1,
        "created_at": now(),
        "source_db": str(db.relative_to(Path.cwd())) if db.is_relative_to(Path.cwd()) else str(db),
        "model": args.model,
        "dim": args.dim,
        "count": len(ids),
        "by_source_type": dict(con.execute("SELECT source_type,COUNT(*) FROM passages GROUP BY source_type")),
        "vector_dtype": "float32",
        "normalized": True,
        "bigram": {
            "algorithm": "CJK unigram + adjacent bigram; ASCII word lowercased",
            "tokens_included": not args.no_tokens,
        },
        "files": {
            "passages.jsonl.gz": {
                "size": passages_path.stat().st_size,
                "sha256": sha256_file(passages_path),
            },
            "vectors.npz": {
                "size": vectors_path.stat().st_size,
                "sha256": sha256_file(vectors_path),
            },
        },
    }
    if media_rows:
        media_counts: dict[str, int] = {}
        for r in media_rows:
            media_counts[r[1]] = media_counts.get(r[1], 0) + 1
        manifest["media"] = {
            "count": len(media_ids),
            "min_value": args.min_media_value,
            "by_source_type": media_counts,
            "files": {
                "media.jsonl.gz": {
                    "size": media_path.stat().st_size,
                    "sha256": sha256_file(media_path),
                },
                "media_vectors.npz": {
                    "size": media_vectors_path.stat().st_size,
                    "sha256": sha256_file(media_vectors_path),
                },
            },
        }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"导出 {len(ids)} 条 → {out}")
    print(f"  passages {passages_path.stat().st_size/1024/1024:.1f} MB")
    print(f"  vectors  {vectors_path.stat().st_size/1024/1024:.1f} MB")
    if media_rows:
        print(f"  media    {len(media_ids)} 条（value ≥ {args.min_media_value}）")
    print("  manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
