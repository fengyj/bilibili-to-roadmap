#!/usr/bin/env python3
"""pack_bundle.py — 把 export/ 打成 tar.gz（用 ids.json + matrix.npy，不用 npz）。

产物：
  export/knowledge-bundle-YYYYMMDD.tar.gz
  export/vectors.tar.gz
  export/media_vectors.tar.gz

包内结构：
  knowledge-bundle/
    manifest.json
    passages.jsonl.gz
    media.jsonl.gz
    vectors/ids.json
    vectors/matrix.npy
    media_vectors/ids.json
    media_vectors/matrix.npy
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def extract_npz(src: Path, dst: Path, label: str) -> None:
    d = np.load(src, allow_pickle=False)
    ids = [str(x) for x in d["ids"]]
    matrix = np.asarray(d["matrix"], dtype=np.float32)
    model = str(d["model"].item()) if hasattr(d["model"], "item") else str(d["model"])
    dim = int(d["dim"].item()) if hasattr(d["dim"], "item") else int(d["dim"])
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "ids.json").write_text(json.dumps({
        "label": label, "model": model, "dim": dim, "count": len(ids), "ids": ids,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    np.save(dst / "matrix.npy", matrix)
    (dst / "README.txt").write_text(
        f"{label}\n"
        f"model: {model}\ndim: {dim}\ncount: {len(ids)}\n\n"
        "读取：\n"
        "  ids = json.load(open('ids.json'))['ids']\n"
        "  matrix = numpy.load('matrix.npy')  # float32, shape [count, dim], L2-normalized\n",
        encoding="utf-8")


def make_tar(out: Path, root: Path, arcroot: str) -> None:
    with tarfile.open(out, "w:gz") as tf:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                tf.add(p, arcname=str(Path(arcroot) / p.relative_to(root)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", default="export")
    ap.add_argument("--name", default="")
    args = ap.parse_args()
    export = Path(args.export).resolve()
    if not export.exists():
        print(f"✗ {export} 不存在")
        return 2
    date = datetime.now().strftime("%Y%m%d")
    name = args.name or f"knowledge-bundle-{date}"

    with tempfile.TemporaryDirectory(prefix="pack-", dir="/tmp/opencode") as tmp:
        root = Path(tmp) / "knowledge-bundle"
        root.mkdir()
        shutil.copy2(export / "manifest.json", root / "manifest.json")
        for f in ("passages.jsonl.gz", "media.jsonl.gz"):
            if (export / f).exists():
                shutil.copy2(export / f, root / f)
        vec = root / "vectors"
        mvec = root / "media_vectors"
        extract_npz(export / "vectors.npz", vec, "passages")
        if (export / "media_vectors.npz").exists():
            extract_npz(export / "media_vectors.npz", mvec, "media")
        (root / "README.txt").write_text(
            "知识库发布包\n\n"
            "manifest.json          版本/模型/维度/计数/sha256\n"
            "passages.jsonl.gz      段落原文 + 元数据 + bigram_tokens\n"
            "media.jsonl.gz         图片描述 + bigram_tokens\n"
            "vectors/ids.json       passage_uid 列表\n"
            "vectors/matrix.npy     float32 [N, 1024]，L2 归一化\n"
            "media_vectors/ids.json media_id 列表\n"
            "media_vectors/matrix.npy\n",
            encoding="utf-8")
        bundle = export / f"{name}.tar.gz"
        make_tar(bundle, root, "knowledge-bundle")

    # 单独的向量 tarball，方便只取向量
    with tempfile.TemporaryDirectory(prefix="vec-", dir="/tmp/opencode") as tmp:
        root = Path(tmp) / "vectors"
        extract_npz(export / "vectors.npz", root, "passages")
        make_tar(export / "vectors.tar.gz", root, "vectors")
    if (export / "media_vectors.npz").exists():
        with tempfile.TemporaryDirectory(prefix="mvec-", dir="/tmp/opencode") as tmp:
            root = Path(tmp) / "media_vectors"
            extract_npz(export / "media_vectors.npz", root, "media")
            make_tar(export / "media_vectors.tar.gz", root, "media_vectors")

    for p in (bundle, export / "vectors.tar.gz", export / "media_vectors.tar.gz"):
        if p.exists():
            print(f"{p.name}\t{p.stat().st_size/1024/1024:.1f} MB\tsha256={sha256(p)[:16]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
