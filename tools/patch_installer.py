#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
patch_installer.py — 把解密得到的内层安装脚本改造成本地化版本

改动点：
  1. 删除卡密提示，定义 LOCAL_MIRROR（默认 http://127.0.0.1:18080）
  2. 顶部 SetupCount 存活校验改为访问本地镜像
  3. Set_Ssl(): 彻底移除 read 卡密 + yz.btqyb.top 远程校验，直接 SET_SSL=true
  4. get_node_url(): 强制返回本地镜像，不再探测 bt.cn 节点
  5. 所有 bt.cn / btqyb.top 的下载与 API 地址改为 ${LOCAL_MIRROR}
  6. unzip panel.zip 后，对面板源码再做一次厂商域名替换（双保险）
用法: python3 tools/patch_installer.py extracted/install_panel.inner.sh patched/install_panel.local.sh
"""
import re
import sys

LOCAL_MIRROR_DEFAULT = "http://127.0.0.1:18080"


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "extracted/install_panel.inner.sh"
    dst = sys.argv[2] if len(sys.argv) > 2 else "patched/install_panel.local.sh"
    s = open(src, encoding="utf-8").read()
    s = s.replace("\r\n", "\n")

    # 1) 顶部横幅
    start = s.index('echo -e "\\033[31m注意：脚本需要卡密才可以使用')
    end = s.index("sleep 5s\n", start) + len("sleep 5s\n")
    banner = (
        "# ==================== 本地化补丁 ====================\n"
        f'LOCAL_MIRROR="${{LOCAL_MIRROR:-{LOCAL_MIRROR_DEFAULT}}}"\n'
        'echo -e "\\033[32m[本地模式] 卡密校验已移除，安装源: ${LOCAL_MIRROR}\\033[0m"\n'
        "# ====================================================\n"
    )
    s = s[:start] + banner + s[end:]

    # 2) Btapi_Url + 存活校验
    old = (
        "Btapi_Url='http://vip.btqyb.top'\n"
        "Check_Api=$(curl -Ss --connect-timeout 5 -m 2 $Btapi_Url/api/SetupCount)\n"
        "if [ \"$Check_Api\" != 'ok' ];then\n"
        "\tRed_Error \"此宝塔无法连接服务器，因此安装过程已中止！\";\n"
        "fi\n"
    )
    new = (
        'Btapi_Url="${LOCAL_MIRROR}"\n'
        'Check_Api=$(curl -Ss --connect-timeout 5 -m 3 "$Btapi_Url/api/SetupCount" 2>/dev/null)\n'
        "if [ \"$Check_Api\" != 'ok' ];then\n"
        '\techo "无法连接本地镜像/授权服务: $Btapi_Url（请先启动 local/server.py）" >&2\n'
        "\texit 1\n"
        "fi\n"
    )
    assert old in s, "Btapi_Url block not found"
    s = s.replace(old, new, 1)

    # 3) Set_Ssl 整个函数替换
    pat = re.compile(r"Set_Ssl\(\) \{.*?\n\}\n(?=Add_lib_Install\(\))", re.S)
    repl = (
        "Set_Ssl() {\n"
        "    # 本地化：不再询问卡密，也不再请求厂商的卡密验证接口\n"
        '    echo "本地授权模式：已跳过卡密校验。"\n'
        "    SET_SSL=true\n"
        "}\n"
    )
    s, n = pat.subn(repl, s, count=1)
    assert n == 1, "Set_Ssl not replaced"

    # 4) get_node_url：保留安装 wget/curl 的依赖步骤，随后强制返回本地镜像
    old = '\n\n\tif [ -f "/www/node.pl" ];then'
    new = '\n\n\tif [ -n "${LOCAL_MIRROR}" ]; then\n\t\tdownload_Url="${LOCAL_MIRROR}"\n\t\techo "Download node: ${download_Url} (local mirror)"\n\t\techo \'---------------------------------------------\'\n\t\treturn\n\tfi\n\n\tif [ -f "/www/node.pl" ];then'
    assert old in s, "get_node_url anchor not found"
    s = s.replace(old, new, 1)

    # 5) 全局 URL 替换（顺序：长串优先，最后是裸主机名）
    url_map = [
        ("https://api.bt.cn/api/isCN", "${LOCAL_MIRROR}/api/isCN"),
        ("http://vip.btqyb.top/api/isCN", "${LOCAL_MIRROR}/api/isCN"),
        ("https://www.bt.cn/api/index/get_time", "${LOCAL_MIRROR}/api/index/get_time"),
        ("https://www.bt.cn/Api/getIpAddress", "${LOCAL_MIRROR}/Api/getIpAddress"),
        ("https://api.bt.cn/Api/getIpAddress", "${LOCAL_MIRROR}/api/getIpAddress"),
        ("https://www.aapanel.com/api/common/getClientIP", "${LOCAL_MIRROR}/api/getIpAddress"),
        ("https://www.bt.cn/Api/SetupCount", "${LOCAL_MIRROR}/Api/SetupCount"),
        ("http://download.bt.cn", "${LOCAL_MIRROR}"),
        ("https://download.bt.cn", "${LOCAL_MIRROR}"),
        ("https://dg2.bt.cn", "${LOCAL_MIRROR}"),
        ("https://ctcc1-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://cmcc1-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://ctcc2-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://hk1-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://na1-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://jp1-node.bt.cn", "${LOCAL_MIRROR}"),
        ("https://cf1-node.aapanel.com", "${LOCAL_MIRROR}"),
        ("http://115.231.130.125:5880", "${LOCAL_MIRROR}"),
        ("http://vip.btqyb.top", "${LOCAL_MIRROR}"),
        ("https://vip.btqyb.top", "${LOCAL_MIRROR}"),
        ("http://yz.btqyb.top", "${LOCAL_MIRROR}"),
        ("https://yz.btqyb.top", "${LOCAL_MIRROR}"),
        ("https://www.btqyb.top/", "${LOCAL_MIRROR}/"),
        ("http://www.btqyb.top/", "${LOCAL_MIRROR}/"),
    ]
    counts = {}
    for a, b in url_map:
        counts[a] = s.count(a)
        s = s.replace(a, b)

    # 6) unzip panel6.zip 之后，对面板源码再次本地化（兼容未预处理的 zip）
    unzip_line = "\tunzip -o panel.zip -d ${setup_path}/server/ > /dev/null\n"
    assert unzip_line in s, "unzip line not found"
    hook = (
        unzip_line
        + "\t# >>> 本地化：把面板内的厂商域名全部指向本地授权/镜像服务 <<<\n"
        + "\tif [ -d \"${setup_path}/server/panel\" ] && [ -n \"${LOCAL_MIRROR}\" ]; then\n"
        + "\t\tgrep -rIlE 'svip\\.btqyb\\.top|vip\\.btqyb\\.top|yz\\.btqyb\\.top|127\\.0\\.0\\.1:18080' \"${setup_path}/server/panel\" 2>/dev/null | while IFS= read -r f; do\n"
        + "\t\t\tsed -i -E \"s#https?://(svip|vip|yz)\\.btqyb\\.top#${LOCAL_MIRROR}#g; s#http://127\\.0\\.0\\.1:18080#${LOCAL_MIRROR}#g\" \"$f\" 2>/dev/null || true\n"
        + "\t\tdone\n"
        + "\tfi\n"
    )
    s = s.replace(unzip_line, hook, 1)

    # 7) 结尾对厂商的提示语
    s = s.replace('echo -e "\\033[33m卡密已作废，如需再次使用请重新购买\\033[0m"', 'echo -e "\\033[32m[本地模式] 安装完成，未使用任何远程卡密\\033[0m"')
    s = s.replace('echo -e "\\033[31m企业版安装完毕，欢迎使用！ \\033[0m"', 'echo -e "\\033[31m本地化版安装完毕，欢迎使用！ \\033[0m"')
    s = s.replace('echo -e "\\033[31m脚本绝不存在木马以及后门 \\033[0m"', 'echo -e "\\033[31m请自行审计来源脚本，本补丁仅移除卡密与远程地址 \\033[0m"')
    s = s.replace('echo -e "\\033[33m如有问题请与客服联系\\033[0m"', 'echo -e "\\033[33m本地化版本，无厂商客服支持\\033[0m"')

    # 8) 残留检查
    for h in ("vip.btqyb.top", "yz.btqyb.top", "svip.btqyb.top"):
        assert h not in s, "residual vendor domain: " + h

    import os
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        f.write(s)
    os.chmod(dst, 0o755)
    print("patched ->", dst, "(%d bytes)" % len(s.encode()))
    print("URL replacements:")
    for k, v in counts.items():
        if v:
            print("  %-55s x%d" % (k, v))


if __name__ == "__main__":
    main()
