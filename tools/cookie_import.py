#!/usr/bin/env python3
"""cookie_import.py — 把浏览器导出的 cookie 转成 yt-dlp 能吃的 Netscape 文件。

为什么需要它：手工拼 Netscape 格式最容易错（字段顺序、制表符、过期时间、HttpOnly 前缀），
而且导出的 JSON 里 `expirationDate` 是浮点秒、`session` 可能是布尔值。

支持两种输入：
1) Cookie-Editor / EditThisCookie 的 JSON 导出（数组，元素含 name/value/domain/expirationDate）
2) 浏览器里复制的 `Cookie:` 请求头字符串（`SESSDATA=xxx; bili_jct=yyy; …`）

用法：
    python3 tools/cookie_import.py --json ~/Downloads/cookies.json
    python3 tools/cookie_import.py --header "SESSDATA=xxx; bili_jct=yyy; DedeUserID=123; buvid3=zzz"

默认写到 ~/.cookies/bilibili.txt（权限 600），写完可用：
    python3 tools/bili_subs.py --check-cookie
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_OUT = Path(os.path.expanduser("~/.cookies/bilibili.txt"))
# 关键字段：缺了 B 站容易判未登录 / 无法做 csrf
WANT = ["SESSDATA", "bili_jct", "DedeUserID", "buvid3", "b_nut", "sid", "DedeUserID__ckMd5"]


def from_json(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):  # 有些扩展导出 {"cookies": [...]}
        data = data.get("cookies") or []
    out = []
    for c in data:
        name = c.get("name")
        val = c.get("value")
        if not name or val is None:
            continue
        exp = c.get("expirationDate") or c.get("expires") or 0
        try:
            exp = int(float(exp))
        except Exception:
            exp = 0
        out.append({"name": name, "value": str(val),
                    "domain": c.get("domain") or ".bilibili.com",
                    "path": c.get("path") or "/",
                    "secure": bool(c.get("secure", True)),
                    "http_only": bool(c.get("httpOnly", name == "SESSDATA")),
                    "expiry": exp})
    return out


def from_header(s: str) -> list[dict]:
    s = re.sub(r"^\s*Cookie:\s*", "", s.strip(), flags=re.I)
    out = []
    for part in s.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        out.append({"name": k, "value": v, "domain": ".bilibili.com", "path": "/",
                    "secure": True, "http_only": k == "SESSDATA", "expiry": 0})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--json", help="Cookie-Editor 导出的 JSON 文件")
    g.add_argument("--header", help="浏览器里复制的 Cookie: 请求头字符串（务必用双引号包住）")
    g.add_argument("--header-file", help="从文本文件读 Cookie 串")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--expiry-days", type=int, default=180,
                    help="输入里没有过期时间时按多少天后设（默认 180）")
    ap.add_argument("--force", action="store_true", help="字段不全也照写（不推荐）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.json:
        cookies = from_json(Path(os.path.expanduser(a.json)))
    elif a.header_file:
        cookies = from_header(Path(os.path.expanduser(a.header_file)).read_text(encoding="utf-8"))
    else:
        cookies = from_header(a.header)
    if not cookies:
        print("[cookie] 没解析到任何 cookie", file=sys.stderr)
        return 1

    default_exp = int(time.time()) + a.expiry_days * 86400
    lines = ["# Netscape HTTP Cookie File", "# 由 tools/cookie_import.py 生成"]
    seen = set()
    for c in cookies:
        if c["name"] in seen:  # 同名只留第一条（多域重复会打架）
            continue
        seen.add(c["name"])
        domain = c["domain"] or ".bilibili.com"
        prefix = "#HttpOnly_" if c["http_only"] else ""
        lines.append("\t".join([
            prefix + domain,
            "TRUE" if domain.startswith(".") else "FALSE",
            c["path"] or "/",
            "TRUE" if c["secure"] else "FALSE",
            str(c["expiry"] or default_exp),
            c["name"],
            c["value"],
        ]))
    text = "\n".join(lines) + "\n"

    got = {c["name"] for c in cookies}
    miss = [n for n in ("SESSDATA", "bili_jct", "DedeUserID") if n not in got]
    print(f"[cookie] 解析到 {len(got)} 个字段：{', '.join(sorted(got))}")
    if miss:
        print(f"[cookie] ⚠ 缺 {', '.join(miss)} —— B 站可能判未登录，建议重新导出全部 cookie")

    if a.dry_run:
        print("[cookie] dry-run，未写文件；预览前 4 行：")
        print("\n".join(lines[:4]))
        return 0 if "SESSDATA" in got else 2

    # 防呆：字段不全时不要覆盖真实 cookie 文件（多半是 shell 把 ';' 当命令分隔符切碎了参数）
    out = Path(os.path.expanduser(a.out))
    if len(got) < 2 and not a.force:
        print("[cookie] ✗ 只解析到 1 个字段，拒绝覆盖 cookie 文件。\n"
              "         最常见原因：命令里没加引号，shell 把 `;` 后面的字段当成新命令了。\n"
              "         正确写法：--header \"SESSDATA=…; bili_jct=…\"（整条用双引号包住）\n"
              "         或用 --header-file 文件 / --json 导出文件。加 --force 可强制写入。",
              file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.replace(out.with_suffix(out.suffix + ".bak"))
    out.write_text(text, encoding="utf-8")
    os.chmod(out, 0o600)
    print(f"[cookie] 已写入 {out}（权限 600，旧文件备份为 .bak）")
    print("[cookie] 下一步：python3 tools/bili_subs.py --check-cookie")
    return 0 if "SESSDATA" in got else 2


if __name__ == "__main__":
    raise SystemExit(main())
