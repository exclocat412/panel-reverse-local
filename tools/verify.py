#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify.py — 本地化结果自检（可在 macOS/Linux 运行，不需要 root）"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIRROR = "http://127.0.0.1:18080"
ok = True


def check(name, cond, detail=""):
    global ok
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ((" — " + detail) if detail else ""))
    if not cond:
        ok = False


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


print("== 1. 外壳解密可复现 ==")
orig = os.path.join(REPO, "original", "install_panel.sh")
inner = os.path.join(REPO, "extracted", "install_panel.inner.sh")
check("original ELF sha256 与记录一致", sha256(orig) == "f4ecf4812a32b826e314647f30d4efe838aa040c76a7251eeaaa8b06e6f328f9", sha256(orig))
with tempfile.TemporaryDirectory() as td:
    tmp = os.path.join(td, "inner.sh")
    r = subprocess.run([sys.executable, os.path.join(REPO, "tools", "decrypt_loader.py"), orig, tmp],
                       capture_output=True, text=True)
    check("decrypt_loader.py 运行成功", r.returncode == 0, r.stderr.strip()[:120])
    check("解密输出与 extracted/install_panel.inner.sh 字节一致", sha256(tmp) == sha256(inner), sha256(tmp))
print("    inner sha256 =", sha256(inner))

print("== 2. 本地化安装脚本 ==")
patched = os.path.join(REPO, "patched", "install_panel.local.sh")
s = open(patched, encoding="utf-8").read()
check("bash -n 语法通过", subprocess.run(["bash", "-n", patched], capture_output=True).returncode == 0)
check("无 vip/yz/svip 厂商域名（正则行除外）",
      all(h not in re.sub(r"grep -rIlE.*|sed -i -E.*", "", s) for h in ("vip.btqyb.top", "yz.btqyb.top", "svip.btqyb.top")))
check("授权/卡密代码已全部删除", all(k not in s for k in ("卡密", "授权", "SetupCount", "Setup_Count", "Set_Ssl", "SSL_PL", "KMXX", "Check_Api")))
check("get_node_url 强制本地镜像", 'download_Url="${LOCAL_MIRROR}"' in s)
check("unzip 后有面板二次域名替换钩子", "把面板内的厂商域名全部指向本地镜像服务" in s)

print("== 3. 本地化面板包 ==")
pz = os.path.join(REPO, "mirror", "files", "install", "src", "panel6.zip")
with zipfile.ZipFile(pz) as z:
    check("zip 完整性", z.testzip() is None)
    bad = 0
    hit = 0
    for n in z.namelist():
        if n.endswith("/"):
            continue
        d = z.read(n)
        bad += d.count(b"svip.btqyb.top") + d.count(b"vip.btqyb.top") + d.count(b"yz.btqyb.top")
        hit += d.count(b"panel-local:18080")
    check("无厂商域名残留", bad == 0, "hits=%d" % bad)
    check("面板内已写入本地地址", hit >= 120, "panel-local:18080 hits=%d" % hit)
    off_re = re.compile(rb"https?://(?:[A-Za-z0-9-]+\.)*(?:bt\.cn|aapanel\.com|aapanel\.top)")
    off_hits = 0
    for n in z.namelist():
        if n.endswith("/"):
            continue
        _d = z.read(n).replace(b"https://www.bt.cn/bbs", b"")
        off_hits += len(off_re.findall(_d))
    check("面板内除帮助论坛 /bbs 外无官方 URL 残留", off_hits == 0, "hits=%d" % off_hits)
    task = z.read("panel/task.py")
    check("task.py 厂商自动更新已停用", b"vendor auto-update disabled" in task)
    pub = z.read("panel/install/public.sh")
    check("public.sh send_check 已停用", b"send_check(){ return 0; }" in pub)
    check("public.sh get_node_url 指向本地", b'NODE_URL="${LOCAL_MIRROR:-http://panel-local:18080}"' in pub)

print("== 3b. 安装辅助脚本（init/site_total） ==")
for rel in ("install/src/bt6.init", "install/src/bt7.init", "site_total/install.sh"):
    p = os.path.join(REPO, "mirror", "files", rel)
    t = open(p, encoding="utf-8", errors="ignore").read() if os.path.exists(p) else ""
    check(rel + " 无官方域名/SetupCount", ("bt.cn" not in t and "aapanel.com" not in t and "SetupCount" not in t), "")

print("== 3c. 离线插件库 ==")
zdir = os.path.join(REPO, "mirror", "files", "plugin_zips")
pdir = os.path.join(REPO, "mirror", "files", "plugin_pkgs")
zcount = sum(len(fs) for _, _, fs in os.walk(zdir)) if os.path.isdir(zdir) else 0
pcount = sum(1 for _, _, fs in os.walk(pdir) for f in fs if f.endswith(".zip")) if os.path.isdir(pdir) else 0
check("插件 zip 已预取 (>=70，官方仅提供 74 个)", zcount >= 70, "zips=%d" % zcount)
check("插件包已预取 (>=470)", pcount >= 470, "pkgs=%d" % pcount)

print("== 3d. 运行时零厂商回退 ==")
_srv = open(os.path.join(REPO, "local", "server.py"), encoding="utf-8").read()
check("server.py 无 svip/vendor fallback 代码", ("svip.btqyb.top" not in _srv and "VENDOR_UPSTREAM" not in _srv and "_proxy_vendor" not in _srv))

print("== 4. 本地服务在线检查（可选） ==")
def http(path):
    try:
        with urllib.request.urlopen(MIRROR + path, timeout=3) as r:
            return r.read()
    except Exception as e:
        return None

if http("/api/SetupCount") is None:
    print("  [SKIP] 本地 server 未运行，跳过在线检查")
else:
    check("/__status 健康检查", b'"ok": true' in (http("/__status") or b""))
    check("/api/SetupCount 授权接口已删除", http("/api/SetupCount") != b"ok")
    check("/user/sqyz.php 卡密接口已删除", http("/user/sqyz.php?sqkm=local-test") is None)
    check("/api/isCN == False", http("/api/isCN") == b"False")
    check("/install/public.sh 可取", (http("/install/public.sh") or b"").startswith(b"#!/bin/bash"))
    check("/install/src/panel6.zip 可取", (http("/install/src/panel6.zip") or b"").startswith(b"PK"))
    check("/install/update6.sh 为 no-op", b"auto-update disabled" in (http("/install/update6.sh") or b""))
    import json as _json
    try:
        _pl = _json.loads(http("/panel/get_plugin_list") or b"{}")
        _n = len(_pl.get("list") or [])
    except Exception:
        _n = 0
    check("/panel/get_plugin_list 返回非空本地软件列表", _n >= 300, "entries=%d" % _n)
    check("/panel/get_soft_list_status 返回 status true", b'"status": true' in (http("/panel/get_soft_list_status") or b""))
    check("/install/update_panel.sh 不代理官方", http("/install/update_panel.sh") is None)
    check("/install/1/nginx.sh 软件安装脚本可取", (http("/install/1/nginx.sh") or b"").startswith(b"#!/bin/bash"))
    # 本地插件库：POST /down/download_plugin 不再走外网，直接返回 zip + File-size + Content-md5
    try:
        _body = b"uid=1&username=Administrator&serverid=&name=btwaf&version=9.9.0&os=Linux"
        _req = urllib.request.Request(MIRROR + "/down/download_plugin", data=_body,
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(_req, timeout=30) as _r:
            _hdr = _r.headers
            _zipok = _r.read(4) == b"PK\x03\x04"
            _fs = int(_hdr.get("File-size") or 0)
            _md5 = _hdr.get("Content-md5") or ""
        check("本地 /down/download_plugin 返回 btwaf 插件 zip", _zipok and _fs > 1000000 and len(_md5) == 32,
              "size=%d md5=%s" % (_fs, _md5))
    except Exception as _e:
        check("本地 /down/download_plugin 返回 btwaf 插件 zip", False, str(_e)[:100])
    try:
        _mb = b"uid=1&username=Administrator&serverid=&name=no_such_plugin_xyz&version=0.0&os=Linux"
        _mr = urllib.request.Request(MIRROR + "/down/download_plugin", data=_mb,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(_mr, timeout=10) as _r:
            _mj = _json.loads(_r.read() or b"{}")
        check("本地库缺失时不回退厂商（返回本地 JSON 错误）", _mj.get("status") is False and "local library" in (_mj.get("msg") or ""), str(_mj)[:100])
    except Exception as _e:
        check("本地库缺失时不回退厂商（返回本地 JSON 错误）", False, str(_e)[:100])
    # GET /api/Pluginother/get_file 本地 zip
    _zf = None
    for _root, _, _fs in os.walk(zdir):
        for _f in _fs:
            if _f.endswith(".zip"):
                _zf = os.path.relpath(os.path.join(_root, _f), zdir).replace(os.sep, "/")
                break
        if _zf:
            break
    if _zf:
        _data = http("/api/Pluginother/get_file?fname=" + urllib.parse.quote(_zf))
        check("本地 /api/Pluginother/get_file 返回插件 zip", bool(_data) and _data[:4] == b"PK\x03\x04", _zf)
    else:
        check("本地 /api/Pluginother/get_file 返回插件 zip", False, "no local zip")

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
sys.exit(0 if ok else 1)
