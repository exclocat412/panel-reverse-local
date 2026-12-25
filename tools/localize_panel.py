#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
localize_panel.py — 把面板包 panel6.zip 内的厂商 + 官方云端依赖全部本地化

做的事：
  1. 遍历 zip 内每个文件，把 svip/vip/yz.btqyb.top、所有 *.bt.cn / *.aapanel.com
     的 http(s) 地址替换为本地服务地址 (默认 http://panel-local:18080，需 /etc/hosts 指向本机)，裸厂商主机名也替换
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

LOCAL_DEFAULT = "http://panel-local:18080"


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
    # 官方 bt.cn / aapanel.com 的全部 http(s) 地址 -> 本地（含 www/api/download/节点/上报域名）
    official_re = re.compile(rb"https?://(?:[A-Za-z0-9-]+\.)*(?:bt\.cn|aapanel\.com|aapanel\.top)(?::\d+)?")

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
            if item.filename == "panel/mod/project/node/nodeMod.py":
                _a = b'            if node["app_key"] == "local" and node["api_key"] == "local":\n                node["address"] = public.getPanelAddr()\n'
                _b = _a + b'                if not node.get("server_ip") or node.get("server_ip") in ("127.0.0.1", "localhost"):\n                    node["server_ip"] = public.GetLocalIp()\n'
                if _a in data:
                    data = data.replace(_a, _b, 1); n += 1
                _c = b'            i["is_local"] = (i["app_key"] == "local" and i["api_key"] == "local")\n'
                _d = _c + b'            if i["is_local"] and (not i.get("server_ip") or i.get("server_ip") in ("127.0.0.1", "localhost")):\n                i["server_ip"] = public.GetLocalIp()\n'
                if _c in data:
                    data = data.replace(_c, _d, 1); n += 1
            if item.filename == "panel/mod/project/node/dbutil/node_db.py":
                if b'"server_ip": "127.0.0.1",' in data:
                    data = data.replace(b'"server_ip": "127.0.0.1",', b'"server_ip": public.GetLocalIp(),', 1); n += 1
            if item.filename == "panel/class/config.py":
                # 隐藏首页顶部/弹层里的专业版、到期时间、续费/升级提示
                _cfg = data
                _cfg = _cfg.replace(b'# "homeHeaderPay": False,', b'"homeHeaderPay": True,')
                _cfg = _cfg.replace(b'# "homeAuth": False,', b'"homeAuth": True,')
                _cfg = _cfg.replace(b'# "tab": False,', b'"tab": True,')
                _cfg = _cfg.replace(b'"homeHeaderTooltip": True,', b'"homeHeaderTooltip": True,')
                _cfg = _cfg.replace(b'"homeOverview": True,', b'"homeOverview": True,')
                _cfg = _cfg.replace(b'"homeSoft": True,', b'"homeSoft": True,')
                if _cfg != data:
                    data = _cfg; n += 1
            if item.filename == "panel/BTPanel/static/js/layout.js":
                _o = b'class:_([`flex leading-normal truncate font-600 w-[15rem] pl-[.8rem]`,v(a)>=11?`text-small`:`text-base`])'
                _n = b'class:_([`flex leading-normal truncate font-600 w-[15rem] pl-[.8rem] text-base`])'
                if _o in data:
                    data = data.replace(_o, _n, 1); n += 1
            if item.filename == "panel/BTPanel/static/js/layout-legacy.js":
                _o = b'class:b(["flex leading-normal truncate font-600 w-[15rem] pl-[.8rem]",w(s)>=11?"text-small":"text-base"])'
                _n = b'class:b(["flex leading-normal truncate font-600 w-[15rem] pl-[.8rem] text-base"])'
                if _o in data:
                    data = data.replace(_o, _n, 1); n += 1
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
            # 3) 官方 bt.cn / aapanel.com 全部指向本地
            data, k = official_re.subn(local_b, data)
            n += k
            # 3a) 帮助/论坛链接保持宝塔官方地址（不显示本地镜像地址）
            if b"http://panel-local:18080/bbs" in data:
                data = data.replace(b"http://panel-local:18080/bbs", b"https://www.bt.cn/bbs")
            # 3b) 官方节点列表/节点 IP 全部改本地，避免节点探测 ping/请求到宝塔节点
            if item.filename in ("panel/data/node.json", "panel/config/node.json"):
                data = re.sub(rb'"address":\s*"[^"]*"', b'"address": "panel-local"', data)
                data = re.sub(rb'"port":\s*"[^"]*"', b'"port": "18080"', data)
            if item.filename == "panel/config/api_node.json":
                data = re.sub(rb'"node_ip"\s*:\s*"[^"]*"', b'"node_ip":""', data)
            # 3c) 命令行/脚本里的裸官方主机 ping 改为本地别名
            if b"ping6 -c 2 -W 2 download.bt.cn" in data:
                data = data.replace(b"ping6 -c 2 -W 2 download.bt.cn", b"ping6 -c 2 -W 2 panel-local")
            if b"ping www.bt.cn -c 100" in data:
                data = data.replace(b"ping www.bt.cn -c 100", b"ping panel-local -c 4")
            # 3b) public.py 里用裸主机名动态拼 URL 的入口也强制指向本地
            if item.filename == "panel/class/public.py":
                anchor = b"def read_node_host():\n    default_map = {"
                if anchor in data:
                    locmap = (b'def read_node_host():\n'
                              b'    return {"api-node": {"url": "' + host_b + b'", "name": "local"}, '
                              b'"www-node": {"url": "' + host_b + b'", "name": "local"}, '
                              b'"down-node": {"url": "' + host_b + b'", "name": "local"}}\n'
                              b'    default_map = {')
                    data = data.replace(anchor, locmap, 1)
                    data = data.replace(b'return "https://" + node_host_map', b'return "http://" + node_host_map')
                    data = data.replace(b'return "https://{}".format(down_url)', b'return "http://{}".format(down_url)')
                    n += 1
                # CheckMyCnf 嵌入式节点探测脚本中的官方节点 IP/主机名也指向本地
                for a, b in ((b"CN='dg2.bt.cn'", b"CN='127.0.0.1'"), (b"HK='download.bt.cn'", b"HK='127.0.0.1'"),
                             (b"HK2='103.224.251.67'", b"HK2='127.0.0.1'"), (b"US='128.1.164.196'", b"US='127.0.0.1'")):
                    if a in data:
                        data = data.replace(a, b); n += 1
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
