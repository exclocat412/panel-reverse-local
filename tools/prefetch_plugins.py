#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prefetch_plugins.py — 把插件商店所有可下载的插件包预取到本地（完全离线插件库）

数据源: mirror/files/panel_plugin_list.json (365 个插件)
上游  : http://svip.btqyb.top （可用 LOCAL_VENDOR_UPSTREAM 覆盖）

两类插件包:
  1) versions[].download 非空：GET /api/Pluginother/get_file?fname=<download>
     保存到 mirror/files/plugin_zips/<download>
  2) 非软件(type!=5) 且没有 download 字段：面板走 POST /down/download_plugin，
     实际版本号为 "<m_version>.<version>"（与前端 min_version 拼接规则一致）
     保存到 mirror/files/plugin_pkgs/<name>/<version>.zip + .meta.json

这些大文件默认不进 git（见 .gitignore），但会打进 release 的 panel-local-kit.tar.gz，
所以全新安装后插件商店完全不依赖厂商/官方下载即可离线安装。
"""
import concurrent.futures
import hashlib
import json
import os
import sys
import threading
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(REPO, "mirror", "files")
VENDOR = os.environ.get("LOCAL_VENDOR_UPSTREAM", "http://svip.btqyb.top").rstrip("/")
LIST_FILE = os.path.join(ROOT, "panel_plugin_list.json")
ZIP_DIR = os.path.join(ROOT, "plugin_zips")
PKG_DIR = os.path.join(ROOT, "plugin_pkgs")
UA = {"User-Agent": "Mozilla/5.0 panel-local-prefetch"}


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(url, data=None, headers=None, timeout=180):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    return urllib.request.urlopen(req, timeout=timeout)


def save_stream(resp, dest, expected_md5=None):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    h = hashlib.md5()
    total = 0
    with resp, open(tmp, "wb") as f:
        while True:
            b = resp.read(1024 * 256)
            if not b:
                break
            f.write(b)
            h.update(b)
            total += len(b)
    if expected_md5 and h.hexdigest().lower() != expected_md5.lower():
        os.remove(tmp)
        raise RuntimeError("md5 mismatch want=%s got=%s" % (expected_md5, h.hexdigest()))
    os.replace(tmp, dest)
    return total, h.hexdigest()


def safe_join(base, rel):
    rel = rel.lstrip("/")
    p = os.path.normpath(os.path.join(base, rel))
    if not p.startswith(base + os.sep):
        raise ValueError("unsafe path: " + rel)
    return p


def prefetch_zip(item):
    name, title, dl, md5, size = item
    dest = safe_join(ZIP_DIR, dl)
    if os.path.isfile(dest) and os.path.getsize(dest) == size and (not md5 or md5_file(dest) == md5):
        return "skip", name, size
    url = VENDOR + "/api/Pluginother/get_file?fname=" + urllib.parse.quote(dl, safe="/")
    last = None
    for _ in range(2):
        try:
            with fetch(url, timeout=20) as r:
                total, got = save_stream(r, dest, expected_md5=md5 or None)
            return "ok", name, total
        except Exception as e:
            last = e
    return "fail", name, "%s: %s" % (dl, last)


def prefetch_pkg(item):
    name, title, ver, typ = item
    dest = safe_join(PKG_DIR, os.path.join(name, ver + ".zip"))
    meta_path = dest + ".meta.json"
    if os.path.isfile(dest) and os.path.isfile(meta_path):
        try:
            meta = json.load(open(meta_path))
            if os.path.getsize(dest) == meta.get("size") and md5_file(dest) == meta.get("md5"):
                return "skip", name, ver
        except Exception:
            pass
    body = urllib.parse.urlencode({
        "uid": "1", "username": "Administrator", "serverid": "",
        "name": name, "version": ver, "os": "Linux",
    }).encode()
    last = None
    for _ in range(2):
        try:
            with fetch(VENDOR + "/down/download_plugin", data=body,
                       headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=20) as r:
                ctype = (r.headers.get("Content-Type") or "")
                fsize = r.headers.get("File-size")
                cmd5 = r.headers.get("Content-md5")
                if r.status != 200 or ("zip" not in ctype and "octet-stream" not in ctype and not fsize):
                    txt = r.read(300).decode("utf-8", "ignore")
                    return "fail", name, "%s: vendor returned %s %s" % (ver, r.status, txt[:120])
                total, got = save_stream(r, dest, expected_md5=cmd5 or None)
            json.dump({"name": name, "version": ver, "size": total, "md5": got},
                      open(meta_path, "w"), ensure_ascii=False)
            return "ok", name, ver
        except Exception as e:
            last = e
    return "fail", name, "%s: %s" % (ver, last)


def main():
    d = json.load(open(LIST_FILE, encoding="utf-8"))
    zips, pkgs = [], []
    for x in d["list"]:
        name, title, typ = x.get("name", ""), x.get("title", ""), x.get("type")
        for v in x.get("versions", []):
            if v.get("download"):
                zips.append((name, title, v["download"], v.get("md5"), int(v.get("size") or 0)))
            elif typ != 5:
                ver = "%s.%s" % (v.get("m_version", ""), v.get("version", ""))
                pkgs.append((name, title, ver, typ))
    print("to prefetch: zips=%d packages=%d" % (len(zips), len(pkgs)))
    os.makedirs(ZIP_DIR, exist_ok=True)
    os.makedirs(PKG_DIR, exist_ok=True)
    lock = threading.Lock()
    stats = {"ok": 0, "skip": 0, "fail": 0, "bytes": 0}
    fails = []

    def record(res, extra=""):
        status, name, info = res
        with lock:
            stats[status] += 1
            if status == "ok":
                stats["bytes"] += info if isinstance(info, int) else 0
            if status == "fail":
                fails.append((name, info))
                print("  [FAIL]", name, info)
            elif status == "ok":
                print("  [ OK ]", name, info if isinstance(info, str) else "")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for r in ex.map(prefetch_zip, zips):
            record(r)
        for r in ex.map(prefetch_pkg, pkgs):
            record(r)
    print("done: ok=%d skip=%d fail=%d downloaded=%.1f MB" % (
        stats["ok"], stats["skip"], stats["fail"], stats["bytes"] / 1048576.0))
    if fails:
        print("failed items:", fails[:20])
    return 0 if stats["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
