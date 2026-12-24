#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patch_assets.py — 把镜像里的 bt6.init/bt7.init/site_total 安装脚本中的官方域名改为本地
（bt7.init 会安装到 /etc/init.d/bt 与 /www/server/panel/init.sh，原版含延时 SetupCount 上报）"""
import os, re, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(REPO, "mirror", "files")
LOCAL = os.environ.get("LOCAL_MIRROR", "http://panel-local:18080")
pat = re.compile(r"https?://(?:[A-Za-z0-9-]+\.)*(?:bt\.cn|aapanel\.com|aapanel\.top)(?::\d+)?")
for rel in ("install/src/bt6.init", "install/src/bt7.init", "site_total/install.sh"):
    p = os.path.join(ROOT, rel)
    if not os.path.exists(p):
        print("skip (missing):", rel); continue
    s = open(p, "r", encoding="utf-8", errors="ignore").read()
    n = len(pat.findall(s))
    s = pat.sub(LOCAL, s)
    s = s.replace("http://127.0.0.1:18080", LOCAL)
    # 彻底去掉 SetupCount 上报调用（原为 at now + 5 minutes 延时 curl）
    lines = []
    removed = 0
    for l in s.split("\n"):
        if "SetupCount" in l and ("curl" in l or "echo" in l):
            lines.append("                : # local patch: official delayed report removed")
            removed += 1
        else:
            lines.append(l)
    s = "\n".join(lines)
    open(p, "w", encoding="utf-8").write(s)
    print(f"{rel}: official_urls_replaced={n} setupcount_lines_removed={removed}")
