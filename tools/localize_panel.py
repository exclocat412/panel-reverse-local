#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
localize_panel.py — 把厂商面板包 panel6.zip 内的云端依赖本地化

做的事：
  1. 遍历 zip 内每个文件，把 svip/vip/yz.btqyb.top 替换为本地服务地址
     (默认 http://127.0.0.1:18080)，剩下的裸主机名也一并替换
  2. 停用 vendor 在 panel/task.py 的自动更新：
       os.system("curl -k http://svip.btqyb.top/install/update6.sh|bash &")
  3. 停用 panel/install/public.sh 里的 send_check()（篡改检测 -> 上报 notpro -> exit）
  4. 重新打包，保持 panel/ 顶层目录结构
用法: python3 tools/localize_panel.py mirror/original/panel6.zip mirror/files/install/src/panel6.zip
"""
import os
import re
import sys
import zipfile

LOCAL_DEFAULT = "http://127.0.0.1:18080"


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "mirror/original/panel6.zip"
    dst = sys.argv[2] if len(sys.argv) > 2 else "mirror/files/install/src/panel6.zip"
    local = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("LOCAL_MIRROR", LOCAL_DEFAULT)
    local_b = local.encode()
    host_b = local.replace("http://", "").replace("https://", "").encode()

    url_repls = []
    for scheme in (b"http://", b"https://"):
        for host in (b"svip.btqyb.top", b"vip.btqyb.top", b"yz.btqyb.top"):
            url_repls.append((scheme + host, local_b))
    # 裸主机名
    for host in (b"svip.btqyb.top", b"vip.btqyb.top", b"yz.btqyb.top"):
        url_repls.append((host, host_b))

    autoupd_old = b'os.system("curl -k http://svip.btqyb.top/install/update6.sh|bash &")'
    autoupd_new = b'pass  # local patch: vendor auto-update disabled'

    stats = {"files": 0, "changed": 0, "repls": 0}
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            orig = data
            n = 0
            # 1) 指定文件的安全改动
            if item.filename == "panel/task.py":
                if autoupd_old in data:
                    data = data.replace(autoupd_old, autoupd_new)
                    n += 1
            if item.filename == "panel/install/public.sh":
                new_data, k = re.subn(rb"send_check\(\)\{.*?\n\}", b"send_check(){ return 0; }  # local patch: disabled", data, flags=re.S)
                if k:
                    data = new_data
                    n += 1
                # 下载节点直接指向本地镜像，不再探测 bt.cn
                if b"get_node_url(){" in data:
                    data = data.replace(b"get_node_url(){", b'get_node_url(){\n\tNODE_URL="${LOCAL_MIRROR:-' + local_b + b'}"\n\treturn 0', 1)
                    n += 1
            # 2) 通用域名替换
            for a, b in url_repls:
                k = data.count(a)
                if k:
                    data = data.replace(a, b)
                    n += k
            stats["files"] += 1
            if data != orig:
                stats["changed"] += 1
                stats["repls"] += n
            zi = zipfile.ZipInfo(item.filename, date_time=item.date_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = item.external_attr
            zi.internal_attr = item.internal_attr
            zi.create_system = item.create_system
            zout.writestr(zi, data)
    print("localized panel ->", dst, "(%d bytes)" % os.path.getsize(dst))
    print("  files=%d changed=%d replacements=%d local=%s" % (stats["files"], stats["changed"], stats["repls"], local))


if __name__ == "__main__":
    main()
