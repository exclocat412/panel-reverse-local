#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patch_public.py — 本地化安装器里的 public.sh（节点探测 / 篡改上报钩子）"""
import re
import sys

LOCAL = "http://panel-local:18080"


def main():
    src, dst = sys.argv[1], sys.argv[2]
    s = open(src, encoding="utf-8").read()
    # get_node_url 直接返回本地镜像
    assert "get_node_url(){" in s
    s = s.replace("get_node_url(){", 'get_node_url(){\n\tNODE_URL="${LOCAL_MIRROR:-%s}"\n\treturn 0' % LOCAL, 1)
    # 停用篡改自检->上报->exit
    s, n = re.subn(r"send_check\(\)\{.*?\n\}", "send_check(){ return 0; }  # local patch: disabled", s, flags=re.S)
    # 厂商域名本地化
    for h in ("svip.btqyb.top", "vip.btqyb.top", "yz.btqyb.top"):
        s = s.replace("http://" + h, LOCAL).replace("https://" + h, LOCAL)
    open(dst, "w", encoding="utf-8").write(s)
    print("patched public.sh ->", dst, "send_check_patched=", n)


if __name__ == "__main__":
    main()
