#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prefetch.py — 预下载指定目标系统的 pyenv 运行环境到本地镜像（可选步骤）

安装器在全新系统上会下载 $download_Url/install/pyenv/pyenv-${os_type}${os_version}-x64.tar.gz。
本地 server.py 默认会在首次请求时自动从 download.bt.cn 拉取并缓存；如果你想在
完全断网前把某个目标系统的运行环境先备好，运行:

    python3 tools/prefetch.py --os ubuntu22
    python3 tools/prefetch.py --os all

说明: 系统包 (apt/yum) 与 pip 源属于发行版/第三方仓库，不在厂商控制面内；
      断网安装前请确保目标机已装好 install_panel.local.sh 列出的依赖包，
      或自行把 /etc/apt/sources.list、/etc/yum.repos.d 指向本地仓库。
"""
import argparse
import os
import shutil
import sys
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(REPO, "mirror", "files")
UPSTREAM = "https://download.bt.cn"
TARGETS = ["ubuntu20", "ubuntu22", "ubuntu24", "debian10", "debian11", "debian12",
           "debian13", "el7", "el8", "el9", "opencloudos9", "alinux4"]
EXTRA = [
    "install/pip_select.sh",
    "install/src/bt6.init", "install/src/bt7.init",
    "install/conf/softListtls10.conf",
    "install/pyenv/activate.panel", "install/pyenv/pip-3.7.16.txt",
    "install/pyenv/pip-packs.txt", "install/pyenv/pip.txt",
    "site_total/install.sh", "site_total/x86-64.zip", "site_total/arm64.zip",
    "src/Python-3.7.16.tar.xz", "net_test",
]


def fetch(rel, required_len=0):
    dest = os.path.join(ROOT, rel)
    if os.path.isfile(dest) and os.path.getsize(dest) >= required_len and os.path.getsize(dest) > 0:
        print("  [skip] %s (%d bytes)" % (rel, os.path.getsize(dest)))
        return True
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    url = UPSTREAM + "/" + rel
    print("  [get ] %s" % url)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "panel-local-prefetch/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            total = 0
            while True:
                b = r.read(1024 * 512)
                if not b:
                    break
                f.write(b)
                total += len(b)
        if required_len and os.path.getsize(tmp) < required_len:
            os.remove(tmp)
            print("  [fail] too small (%d < %d)" % (os.path.getsize(tmp) if os.path.exists(tmp) else 0, required_len))
            return False
        shutil.move(tmp, dest)
        print("  [ ok ] %s (%d bytes)" % (rel, os.path.getsize(dest)))
        return True
    except Exception as e:
        print("  [fail] %s: %s" % (rel, e))
        try:
            os.path.exists(tmp) and os.remove(tmp)
        except OSError:
            pass
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--os", default="", help="one of: " + ", ".join(TARGETS) + ", or all")
    args = ap.parse_args()
    ok = True
    for rel in EXTRA:
        ok = fetch(rel) and ok
    targets = TARGETS if args.os == "all" else ([x.strip() for x in args.os.split(",") if x.strip()])
    for t in targets:
        if t not in TARGETS:
            print("unknown target:", t); sys.exit(2)
        rel = "install/pyenv/pyenv-%s-x64.tar.gz" % t
        ok = fetch(rel, required_len=703460) and ok
    print("done, ok=%s" % ok)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
