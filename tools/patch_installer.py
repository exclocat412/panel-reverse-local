#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
patch_installer.py — 把解密得到的内层安装脚本改造成无授权、本地化版本

改动点（授权相关代码全部删除）：
  1. 删除顶部卡密横幅，定义 LOCAL_MIRROR / SET_SSL=true / Btapi_Url 本地镜像
  2. 删除顶部 SetupCount 存活校验（原样删除，不留本地校验）
  3. 删除整个 Set_Ssl() 函数（卡密 read + yz.btqyb.top 校验）及 Install_Main 中的调用
  4. 删除 --ssl-disable 参数分支与 Setup_Count 上报函数及调用
  5. get_node_url(): 强制返回本地镜像
  6. 所有 bt.cn / btqyb.top 的下载与 API 地址改为 ${LOCAL_MIRROR}
  7. unzip panel.zip 后，对面板源码再做一次厂商域名替换（双保险）
用法: python3 tools/patch_installer.py extracted/install_panel.inner.sh patched/install_panel.local.sh
"""
import os
import re
import sys

LOCAL_MIRROR_DEFAULT = "http://panel-local:18080"


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "extracted/install_panel.inner.sh"
    dst = sys.argv[2] if len(sys.argv) > 2 else "patched/install_panel.local.sh"
    s = open(src, encoding="utf-8").read().replace("\r\n", "\n").replace("\x00", "")

    # 1) 顶部横幅 → 本地配置（SSL 保持开启：SET_SSL=true）
    start = s.index('echo -e "\\033[31m注意：脚本需要卡密才可以使用')
    end = s.index("sleep 5s\n", start) + len("sleep 5s\n")
    banner = (
        "# ==================== 本地化补丁 ====================\n"
        f'LOCAL_MIRROR="${{LOCAL_MIRROR:-{LOCAL_MIRROR_DEFAULT}}}"\n'
        'Btapi_Url="${LOCAL_MIRROR}"\n'
        "SET_SSL=true\n"
        "# ====================================================\n"
    )
    s = s[:start] + banner + s[end:]

    # 2) 删除 Btapi_Url 赋值 + SetupCount 存活校验（整块删除）
    old = (
        "Btapi_Url=\"${LOCAL_MIRROR}\"\n"
        "Check_Api=$(curl -Ss --connect-timeout 5 -m 2 $Btapi_Url/api/SetupCount)\n"
        "if [ \"$Check_Api\" != 'ok' ];then\n"
        "\tRed_Error \"此宝塔无法连接服务器，因此安装过程已中止！\";\n"
        "fi\n"
    )
    s = s.replace(old, "", 1)
    # 兼容尚未改写的原始块
    if "Check_Api=" in s:
        pat = re.compile(r"Btapi_Url='http://vip\.btqyb\.top'\nCheck_Api=.*?\nfi\n", re.S)
        s, n = pat.subn("", s, count=1)
        assert n == 1, "SetupCount gate not deleted"
    assert "Check_Api" not in s and "api/SetupCount" not in s

    # 3) 删除整个 Set_Ssl() 函数（授权/卡密）
    pat = re.compile(r"Set_Ssl\(\) \{.*?\n\}\n(?=Add_lib_Install\(\)\{)", re.S)
    s, n = pat.subn("", s, count=1)
    assert n == 1, "Set_Ssl function not deleted"
    assert "\tSet_Ssl\n" in s
    s = s.replace("\tSet_Ssl\n", "", 1)

    # 4) 删除 --ssl-disable 参数分支 + Setup_Count 上报函数/调用
    old_cli = "\t\t--ssl-disable)\n\t\t\tSSL_PL=\"disable\"\n\t\t\t;;\n"
    assert old_cli in s, "ssl-disable branch not found"
    s = s.replace(old_cli, "", 1)
    pat = re.compile(r"Setup_Count\(\)\{.*?\n\}\n(?=Install_Main\(\)\{)", re.S)
    s, n = pat.subn("", s, count=1)
    assert n == 1, "Setup_Count function not deleted"
    old_call = "\tSetup_Count ${IDC_CODE}\n"
    assert old_call in s
    s = s.replace(old_call, "\techo /www > /var/bt_setupPath.conf\n", 1)
    # 4b) 安装末尾：把本地服务探测到的公网 IP 写入 iplist.txt / userInfo.json（修复头部显示 127.0.0.1）
    old_tail = "\tGet_Ip_Address\n\techo /www > /var/bt_setupPath.conf\n\tAdd_lib_Install\n"
    hook_ip = (
        "\t# 本地化：把本地服务探测到的服务器公网 IP 写入面板头部显示\n"
        "\tif [ -n \"${ipv4_address}\" ]; then\n"
        "\t\techo \"${ipv4_address}\" > ${setup_path}/server/panel/data/iplist.txt\n"
        "\t\tif [ -f ${setup_path}/server/panel/data/userInfo.json ]; then\n"
        "\t\t\tsed -i -E \"s#\\\"address\\\": *\\\"[^\\\"]*\\\"#\\\"address\\\":\\\"${ipv4_address}\\\"#\" ${setup_path}/server/panel/data/userInfo.json 2>/dev/null || true\n"
        "\t\tfi\n"
        "\tfi\n"
    )
    assert old_tail in s, "Install_Main tail anchor not found"
    s = s.replace(old_tail, "\tGet_Ip_Address\n" + hook_ip + "\techo /www > /var/bt_setupPath.conf\n\tAdd_lib_Install\n", 1)

    # 5) get_node_url：保留安装 wget/curl 的依赖步骤，随后强制返回本地镜像
    old = '\n\n\tif [ -f "/www/node.pl" ];then'
    new = '\n\n\tif [ -n "${LOCAL_MIRROR}" ]; then\n\t\tdownload_Url="${LOCAL_MIRROR}"\n\t\treturn\n\tfi\n\n\tif [ -f "/www/node.pl" ];then'
    assert old in s, "get_node_url anchor not found"
    s = s.replace(old, new, 1)

    # 6) 全局 URL 替换（顺序：长串优先，最后是裸主机名）
    url_map = [
        ("https://api.bt.cn/api/isCN", "${LOCAL_MIRROR}/api/isCN"),
        ("http://vip.btqyb.top/api/isCN", "${LOCAL_MIRROR}/api/isCN"),
        ("https://www.bt.cn/api/index/get_time", "${LOCAL_MIRROR}/api/index/get_time"),
        ("https://www.bt.cn/Api/getIpAddress", "${LOCAL_MIRROR}/Api/getIpAddress"),
        ("https://api.bt.cn/Api/getIpAddress", "${LOCAL_MIRROR}/api/getIpAddress"),
        ("https://www.aapanel.com/api/common/getClientIP", "${LOCAL_MIRROR}/api/getIpAddress"),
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

    # 7) unzip panel6.zip 之后，对面板源码再次本地化（兼容未预处理的 zip）
    unzip_line = "\tunzip -o panel.zip -d ${setup_path}/server/ > /dev/null\n"
    assert unzip_line in s, "unzip line not found"
    hook = (
        unzip_line
        + "\t# >>> 本地化：把面板内的厂商域名全部指向本地镜像服务 <<<\n"
        + "\tif [ -d \"${setup_path}/server/panel\" ] && [ -n \"${LOCAL_MIRROR}\" ]; then\n"
        + "\t\tgrep -rIlE 'svip\\.btqyb\\.top|vip\\.btqyb\\.top|yz\\.btqyb\\.top|127\\.0\\.0\\.1:18080|panel-local:18080' \"${setup_path}/server/panel\" 2>/dev/null | while IFS= read -r f; do\n"
        + "\t\t\tsed -i -E \"s#https?://(svip|vip|yz)\\.btqyb\\.top#${LOCAL_MIRROR}#g; s#http://(127\\.0\\.0\\.1|panel-local):18080#${LOCAL_MIRROR}#g\" \"$f\" 2>/dev/null || true\n"
        + "\t\tdone\n"
        + "\tfi\n"
    )
    s = s.replace(unzip_line, hook, 1)

    # 7b) 不在终端暴露本地下载节点地址
    s = s.replace('echo "Download node: $download_Url";\n', '')
    s = s.replace('echo "Download node: $download_Url"\n', '')

    # 8) 结尾提示语：全部删掉（用户要求不显示）
    for _line in (
        'echo -e "\\033[31m企业版安装完毕，欢迎使用！ \\033[0m"',
        'echo -e "\\033[33m如有问题请与客服联系\\033[0m"',
        'echo -e "\\033[31m脚本绝不存在木马以及后门 \\033[0m"',
        'echo -e "\\033[33m卡密已作废，如需再次使用请重新购买\\033[0m"',
        'echo -e "\\033[31m官网:https://www.btqyb.top/ \\033[0m"',
        'echo -e "\\033[31m官网:${LOCAL_MIRROR}/ \\033[0m"',
    ):
        s = s.replace(_line, "")
    s = re.sub(r'(?:[ \t]*\n|[ \t]*echo -e " "[ \t]*\n)+\Z', '\n', s)


    # 8b) 静默 wget 的进度/URL 输出（这些下载都走本地镜像，不需要刷屏）
    s = re.sub(r'(?m)^(\s*)wget ', r'\1wget -q ', s)

    # 8c) 自包含：即使不走 bootstrap 也确保 panel-local 解析到本机
    _root_check = 'if [ $(whoami) != "root" ];then\n\techo "请使用root权限执行宝塔安装命令！"\n\texit 1;\nfi\n'
    if _root_check in s and "[[:space:]]panel-local" not in s:
        _alias = '\n# 本地镜像别名（/etc/hosts）\ngrep -qE \'[[:space:]]panel-local([[:space:]]|$)\' /etc/hosts 2>/dev/null || echo \'127.0.0.1 panel-local\' >> /etc/hosts 2>/dev/null || true\n'
        s = s.replace(_root_check, _root_check + _alias, 1)

    # 9) 残留检查：授权相关一律不得存在
    for kw in ("卡密", "授权", "SetupCount", "Setup_Count", "Set_Ssl", "SSL_PL", "KMXX"):
        assert kw not in s, "residual auth keyword: " + kw
    for h in ("vip.btqyb.top", "yz.btqyb.top", "svip.btqyb.top"):
        assert h not in s, "residual vendor domain: " + h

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
