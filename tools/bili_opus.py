#!/usr/bin/env python3
"""bili_opus.py — 抓取 B 站专栏文章，按“作者/文章”分目录保存为 Markdown。

数据源：
  https://space.bilibili.com/{mid}/upload/opus
  API: https://api.bilibili.com/x/space/article?mid=...&pn=...&ps=30
  HTML: https://www.bilibili.com/read/cv{id}  （会 301 到 /opus/{opus_id}）

产物：
  articles/<作者>/
    <id>_<安全标题>/
      article.md
      article.txt
      metadata.json
      image_urls.json

只抓“旅游线路 / 景点 / 攻略”类文章；产品预售/报名类默认排除。
图片默认不下载，只保留远程 URL。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"
NAV_API = "https://api.bilibili.com/x/web-interface/nav"
DYNAMIC_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
ARTICLE_API = "https://api.bilibili.com/x/space/article"
ARTICLE_VIEW = "https://api.bilibili.com/x/article/view?id={id}"
READ = "https://www.bilibili.com/read/cv{id}"
OPUS = "https://www.bilibili.com/opus/{id}"
COOKIE = Path.home() / ".cookies/bilibili.txt"

WBI_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
           33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
           26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
           20, 34, 44, 52]
_WBI: tuple[str, str] | None = None

TRAVEL_KW = (
    "旅游", "旅行", "攻略", "路书", "景区", "景点", "行程", "线路", "路线", "自驾",
    "去哪", "目的地", "门票", "住宿", "徒步", "环线", "玩法", "点评", "深度游",
    "景区点评", "推荐", "避坑", "季节", "秋景", "春", "夏", "冬", "五一", "国庆",
    "暑假", "寒假", "春节", "游轮", "5A", "国保", "古建", "石窟", "雪山", "草原",
)
EXCLUDE_KW = ("预售", "小合辑", "报名", "二维码", "公众号", "企业微信", "资质",
              "产品", "团型", "线路汇总", "线路小合辑")


def log(msg: str) -> None:
    print(msg, flush=True)


def wbi_keys() -> tuple[str, str]:
    global _WBI
    if _WBI:
        return _WBI
    raw = fetch(NAV_API, referer="https://www.bilibili.com/")
    d = json.loads(raw)
    w = (d.get("data") or {}).get("wbi_img") or {}
    img = (w.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub = (w.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not img or not sub:
        raise RuntimeError("拿不到 wbi keys")
    _WBI = (img, sub)
    return _WBI


def wbi_sign(params: dict) -> dict:
    img, sub = wbi_keys()
    mixin = "".join((img + sub)[i] for i in WBI_TAB)[:32]
    params = dict(params)
    params["wts"] = str(int(time.time()))
    q = urllib.parse.urlencode(sorted(params.items()))
    params["w_rid"] = hashlib.md5((q + mixin).encode()).hexdigest()
    return params


def fetch(url: str, referer: str = "") -> str:
    """用 curl 抓取：B 站对 urllib 的 TLS/头指纹比较敏感，curl 更稳。"""
    cmd = ["curl", "-sSL", "--max-time", "30", "-A", UA,
           "-w", "\n__HTTP__%{http_code}"]
    if COOKIE.exists():
        cmd += ["-b", str(COOKIE)]
    if referer:
        cmd += ["-H", f"Referer: {referer}"]
    cmd.append(url)
    last = ""
    for attempt in range(4):
        p = subprocess.run(cmd, capture_output=True)
        out = p.stdout.decode("utf-8", errors="replace")
        body, _, code = out.rpartition("\n__HTTP__")
        last = code.strip() or p.stderr.decode("utf-8", errors="replace")[:200]
        if p.returncode == 0 and code.strip() == "200" and body:
            return body
        if code.strip() in ("412", "429", "500", "502", "503", "509") and attempt < 3:
            wait = 10 * (attempt + 1)
            log(f"  ⚠ HTTP {code.strip()}，{wait}s 后重试（{attempt + 1}/4）")
            time.sleep(wait)
            continue
        raise RuntimeError(f"fetch 失败 {code.strip() or p.returncode}: {last}")
    raise RuntimeError(f"fetch 失败：{last}")


def safe_name(s: str, limit: int = 80) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s).strip(" ._")
    return s[:limit] or "untitled"


def fmt_ts(v) -> str:
    if v is None or v == "":
        return ""
    try:
        n = int(v)
        return datetime.fromtimestamp(n, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return str(v)


def list_articles_api(mid: int) -> list[dict]:
    """无需 WBI 的专栏列表，作为 catalog fallback。"""
    out = []
    for pn in range(1, 20):
        url = f"{ARTICLE_API}?mid={mid}&pn={pn}&ps=30&sort=publish_time"
        d = json.loads(fetch(url, referer=f"https://space.bilibili.com/{mid}/upload/opus"))
        if d.get("code") != 0:
            raise RuntimeError(f"article list code={d.get('code')}")
        arts = (d.get("data") or {}).get("articles") or []
        for a in arts:
            out.append({
                "id": str(a["id"]),
                "title": a.get("title", ""),
                "summary": a.get("summary", ""),
                "url": READ.format(id=a["id"]),
                "publish_time": a.get("publish_time"),
                "author": (a.get("author") or {}).get("name") or "",
                "type": "article",
            })
        log(f"  专栏 pn={pn}: {len(arts)} 条（累计 {len(out)}）")
        if len(arts) < 30:
            break
        time.sleep(3)
    return out


def list_opus(mid: int) -> list[dict]:
    """通过空间动态 feed 拿 opus 列表（WBI 签名）。"""
    out: list[dict] = []
    seen: set[str] = set()
    offset = ""
    for page in range(1, 30):
        params = wbi_sign({
            "host_mid": str(mid),
            "offset": offset,
            "timezone_offset": "-480",
            "platform": "web",
            "features": "itemOpusStyle",
        })
        url = DYNAMIC_API + "?" + urllib.parse.urlencode(params)
        raw = fetch(url, referer=f"https://space.bilibili.com/{mid}/upload/opus")
        d = json.loads(raw)
        if d.get("code") != 0:
            raise RuntimeError(f"dynamic code={d.get('code')} {d.get('message')}")
        data = d.get("data") or {}
        items = data.get("items") or []
        for it in items:
            mods = it.get("modules") or {}
            major = (mods.get("module_dynamic") or {}).get("major") or {}
            op = major.get("opus") or {}
            title = (op.get("title") or "").strip()
            if not title:
                continue
            jump = op.get("jump_url") or (it.get("basic") or {}).get("jump_url") or ""
            m = re.search(r"/opus/(\d+)", jump)
            if not m:
                continue
            oid = m.group(1)
            if oid in seen:
                continue
            seen.add(oid)
            author = mods.get("module_author") or {}
            summary = (op.get("summary") or {}).get("text") or ""
            out.append({
                "opus_id": oid,
                "title": title,
                "summary": summary,
                "url": OPUS.format(id=oid),
                "pub_time": author.get("pub_time") or "",
                "pub_ts": author.get("pub_ts") or "",
                "type": it.get("type"),
            })
        log(f"  动态 pn={page}: {len(items)} 条（累计 opus {len(out)}）")
        if not data.get("has_more"):
            break
        offset = data.get("offset") or ""
        if not offset:
            break
        time.sleep(3)
    return out


class ContentParser(HTMLParser):
    """把 opus-module-content 转成 Markdown。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.started = False
        self.buf: list[str] = []
        self.images: list[str] = []
        self.in_strong = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str]]) -> None:
        a = dict(attrs)
        if tag == "div" and not self.started:
            cls = a.get("class", "")
            if "opus-module-content" in cls:
                self.started = True
                self.depth = 1
            return
        if not self.started:
            return
        if tag == "div":
            self.depth += 1
        elif tag in ("h1", "h2", "h3", "h4"):
            self.buf.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "p":
            self.buf.append("\n\n")
        elif tag == "br":
            self.buf.append("\n")
        elif tag == "li":
            self.buf.append("\n- ")
        elif tag == "blockquote":
            self.buf.append("\n> ")
        elif tag in ("strong", "b"):
            self.in_strong += 1
            self.buf.append("**")
        elif tag == "img":
            src = a.get("data-src") or a.get("src") or ""
            if src.startswith("//"):
                src = "https:" + src
            if src and src not in self.images:
                self.images.append(src)
                self.buf.append(f"\n\n![]({src})\n\n")

    def handle_endtag(self, tag: str) -> None:
        if not self.started:
            return
        if tag == "div":
            self.depth -= 1
            if self.depth <= 0:
                self.started = False
        elif tag in ("h1", "h2", "h3", "h4", "p", "blockquote"):
            self.buf.append("\n\n")
        elif tag in ("strong", "b") and self.in_strong:
            self.in_strong -= 1
            self.buf.append("**")

    def handle_data(self, data: str) -> None:
        if not self.started:
            return
        t = data.replace("\xa0", " ")
        t = re.sub(r"[ \t\r\n]+", " ", t)
        if t.strip():
            self.buf.append(t)
        elif self.buf and not self.buf[-1].endswith("\n"):
            self.buf.append(" ")

    def markdown(self) -> str:
        s = "".join(self.buf)
        s = re.sub(r"\n{3,}", "\n\n", s)
        s = re.sub(r"[ \t]+\n", "\n", s)
        return s.strip()


def opus_paragraphs_to_html(paragraphs: list[dict]) -> str:
    """把 opus.content.paragraphs 转成 HTML，保留标题、正文和图片。"""
    out = []
    for p in paragraphs:
        pt = p.get("para_type")
        if pt == 2:
            for pic in (p.get("pic") or {}).get("pics") or []:
                url = pic.get("url") or ""
                if url:
                    out.append(f'<img src="{html.escape(url)}">')
                comment = (pic.get("comment") or "").strip()
                if comment:
                    out.append(f"<p>{html.escape(comment)}</p>")
            continue
        nodes = (p.get("text") or {}).get("nodes") or []
        text = "".join(((n.get("word") or {}).get("words") or "") for n in nodes).strip()
        if not text:
            continue
        tag = "h2" if pt == 9 else "p"
        out.append(f"<{tag}>{html.escape(text)}</{tag}>")
    return "".join(out)


def fetch_article_json(meta: dict, mid: int) -> dict:
    """article/view JSON，带 -509/-352 限流重试；非 0 直接抛错，避免把风控当成空正文。"""
    url = ARTICLE_VIEW.format(id=meta["id"])
    ref = f"https://space.bilibili.com/{mid}/upload/opus"
    for attempt in range(4):
        d = json.loads(fetch(url, referer=ref))
        code = d.get("code")
        if code == 0:
            return d
        if code in (-509, -352, -412) and attempt < 3:
            wait = 20 * (attempt + 1)
            log(f"    ⚠ article/view code={code}，{wait}s 后重试（{attempt + 1}/4）")
            time.sleep(wait)
            continue
        raise RuntimeError(f"article/view code={code} {d.get('message') or ''}".strip())
    raise RuntimeError("article/view 重试耗尽")


def fetch_article_page(meta: dict, mid: int) -> str:
    """read/cv 页面里的 __INITIAL_STATE__.detail.modules[CONTENT] 兜底（API -509 时用）。"""
    h = fetch(READ.format(id=meta["id"]),
              referer=f"https://space.bilibili.com/{mid}/upload/opus")
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\});\s*\(function", h, re.S)
    if not m:
        return ""
    try:
        st = json.loads(m.group(1))
    except Exception:  # noqa: BLE001
        return ""
    for mo in ((st.get("detail") or {}).get("modules") or []):
        if mo.get("module_type") != "MODULE_TYPE_CONTENT":
            continue
        paras = ((mo.get("module_content") or {}).get("paragraphs") or [])
        if paras:
            return ('<div class="opus-module-content">' +
                    opus_paragraphs_to_html(paras) + "</div>")
    return ""


def fetch_article_html(meta: dict, mid: int) -> str:
    """优先 opus 页面；否则试 article/view JSON；API 限流时退到 read/cv 页面。"""
    if meta.get("opus_id"):
        return fetch(meta["url"], referer=f"https://space.bilibili.com/{mid}/upload/opus")
    try:
        d = fetch_article_json(meta, mid)
        data = d.get("data") or {}
        opus = data.get("opus") or {}
        paras = (opus.get("content") or {}).get("paragraphs") or []
        if paras:
            oid = opus.get("opus_id")
            if oid:
                meta["opus_id"] = str(oid)
                meta["url"] = OPUS.format(id=oid)
            return ('<div class="opus-module-content">' +
                    opus_paragraphs_to_html(paras) + "</div>")
        if data.get("content"):
            text = str(data["content"])
            body = "".join(f"<p>{html.escape(x)}</p>" for x in text.splitlines() if x.strip())
            return '<div class="opus-module-content">' + body + "</div>"
        raise RuntimeError("article/view 返回空正文")
    except Exception as e:  # noqa: BLE001
        log(f"    ⚠ article/view 失败：{type(e).__name__}: {e}；改读 read 页")
        page = fetch_article_page(meta, mid)
        if page:
            return page
        raise


def parse_article(raw: str, meta: dict) -> tuple[str, str, list[str], dict]:
    title_m = re.search(r'class="opus-module-title__text"[^>]*>(.*?)</span>', raw, re.S)
    title = html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else meta.get("title", "")
    author_m = re.search(r'class="opus-module-author__name"[^>]*>(.*?)</div>', raw, re.S)
    author = (html.unescape(re.sub(r"<[^>]+>", "", author_m.group(1))).strip()
              if author_m else (meta.get("author") or ""))
    pub_m = re.search(r'"pub_time":"([^"]+)"', raw)
    pub_time = pub_m.group(1) if pub_m else fmt_ts(meta.get("publish_time"))
    p = ContentParser()
    p.feed(raw)
    md = p.markdown()
    body = f"# {title}\n\n> 作者：{author}  \n> 发布：{pub_time}  \n> 原文：{meta['url']}\n\n{md}\n"
    txt = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", body)
    txt = re.sub(r"[#>*`]+", "", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return body, txt, p.images, {"title": title, "author": author, "pub_time": pub_time}


MAX_AGE_YEARS = 3.0


def within_years(ts, years: float) -> bool:
    """发布时间是否在最近 years 年内（years=0 不限；时间缺失按保留处理）。"""
    if not years or not ts:
        return True
    try:
        t = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except Exception:
        return True
    return (datetime.now(timezone.utc) - t).days <= years * 365.25


def is_travel(meta: dict) -> bool:
    title = meta.get("title") or ""
    text = title + " " + (meta.get("summary") or "")
    if any(k in title for k in EXCLUDE_KW):
        return False
    return any(k in text for k in TRAVEL_KW)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mid", type=int, default=570095551)
    ap.add_argument("--out", default="articles")
    ap.add_argument("--sleep", type=float, default=15.0, help="每篇之间等待秒数（B 站 article/view 容易 -509，不要太小）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--all", action="store_true", help="不过滤旅游关键词")
    ap.add_argument("--catalog-only", action="store_true", help="只抓列表/catalog，不抓正文")
    ap.add_argument("--force", action="store_true", help="已存在的文章也重新抓取")
    ap.add_argument("--max-age-years", type=float, default=MAX_AGE_YEARS,
                    help="只导入最近 N 年发布的文章（默认 3；0=不限）")
    ap.add_argument("--uploader", default="", help="输出目录名（默认用文章作者名）")
    args = ap.parse_args()

    log(f"列表 mid={args.mid}")
    # 专栏文章用 article list API 最完整（25 条）；opus 动态接口只覆盖最近一部分。
    arts = list_articles_api(args.mid)
    log(f"共 {len(arts)} 条")
    author = next((a.get("author") for a in arts if a.get("author")), "") or str(args.mid)
    uploader = args.uploader or author
    selected, too_old = [], 0
    for a in arts:
        meta = {
            "id": str(a.get("id") or a.get("opus_id")),
            "opus_id": a.get("opus_id"),
            "title": a.get("title", ""),
            "summary": a.get("summary", ""),
            "url": a.get("url") or READ.format(id=a.get("id")),
            "publish_time": a.get("pub_time") or a.get("publish_time"),
            "pub_ts": a.get("pub_ts"),
            "author": a.get("author") or author,
            "type": a.get("type"),
        }
        if not within_years(meta["publish_time"], args.max_age_years):
            too_old += 1
            continue
        if args.all or is_travel(meta):
            selected.append(meta)
    if args.max_age_years:
        log(f"时间过滤：近 {args.max_age_years:g} 年，跳过 {too_old} 篇")
    log(f"旅游相关 {len(selected)} 篇")
    if args.limit:
        selected = selected[:args.limit]

    root = Path(args.out) / safe_name(uploader)
    root.mkdir(parents=True, exist_ok=True)
    log(f"UP：{uploader} → {root}")

    (root / "_catalog.json").write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.catalog_only:
        log(f"catalog → {root/'_catalog.json'}")
        return 0

    for i, meta in enumerate(selected, 1):
        d = root / f"{meta['id']}_{safe_name(meta['title'])}"
        if not args.force and (d / "article.md").exists() and (d / "metadata.json").exists():
            log(f"  [{i}/{len(selected)}] 跳过 {meta['id']}")
            continue
        log(f"  [{i}/{len(selected)}] {meta['id']} {meta['title'][:40]}")
        try:
            raw = fetch_article_html(meta, args.mid)
        except Exception as e:  # noqa: BLE001
            log(f"    ✗ {type(e).__name__}: {e}")
            if "code=-509" in str(e):
                log("  ⛔ 触发 509 限流：停止本次抓取，稍后加大 --sleep 再跑")
                break
            continue
        body, txt, images, extra = parse_article(raw, meta)
        if len(txt) < 200:
            log(f"    ⚠ 正文过短（{len(txt)} 字），跳过")
            continue
        d.mkdir(parents=True, exist_ok=True)
        (d / "article.md").write_text(body, encoding="utf-8")
        (d / "article.txt").write_text(txt, encoding="utf-8")
        (d / "image_urls.json").write_text(json.dumps(images, ensure_ascii=False, indent=2), encoding="utf-8")
        out_meta = {
            **meta,
            **extra,
            "publish_time": fmt_ts(meta.get("publish_time")),
            "opus_url": meta["url"],
            "word_count": len(re.sub(r"\s", "", txt)),
            "image_count": len(images),
            "source": "bilibili_opus",
        }
        (d / "metadata.json").write_text(json.dumps(out_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"    ✓ {len(txt)} 字 / {len(images)} 图 → {d}")
        time.sleep(args.sleep)

    write_index(root, uploader, selected)
    log(f"索引 → {root/'_index.md'}")
    return 0


def write_index(root: Path, uploader: str, metas: list[dict]) -> Path:
    """写 _index.md；只列已经在磁盘上有 metadata.json 的文章。"""
    present = [m for m in metas
               if (root / f"{m['id']}_{safe_name(m['title'])}" / "metadata.json").exists()]
    lines = [f"# {uploader} · 旅游文章索引", "",
             f"共 {len(present)} 篇；每篇目录含 `article.md` / `article.txt` / `metadata.json` / `image_urls.json`。", "",
             "| # | 日期 | 标题 | 字数 | 图 | 目录 |", "|---|---|---|---:|---:|---|"]
    for i, meta in enumerate(present, 1):
        d = root / f"{meta['id']}_{safe_name(meta['title'])}"
        md_path = d / "metadata.json"
        wc = img = ""
        if md_path.exists():
            try:
                m = json.loads(md_path.read_text(encoding="utf-8"))
                wc = str(m.get("word_count", ""))
                img = str(m.get("image_count", ""))
            except Exception:
                pass
        link = f"[{meta['title'].replace('|', chr(92) + '|')}]({d.name}/article.md)"
        lines.append(f"| {i} | {fmt_ts(meta.get('publish_time'))} | {link} | {wc} | {img} | `{d.name}` |")
    (root / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root / "_index.md"


if __name__ == "__main__":
    raise SystemExit(main())
