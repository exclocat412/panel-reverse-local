#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
server.py — 本地镜像 + 面板 API 兼容服务（替代 vip/yz/svip.btqyb.top 以及 BT 下载节点）
安装器已删除全部授权/卡密校验：本服务不再提供 SetupCount、卡密等授权接口，只做镜像与兼容桩。

监听默认 panel-local:18080。所有厂商 API 都返回本地固定值；静态文件来自
mirror/files/；缺失的 /install/... /src/... /site_total/... 文件在
--proxy-cache（默认开启）时从 UPSTREAM 拉取一次并落盘，之后完全离线。

用法:
  python3 local/server.py                 # panel-local:18080，在线缓存模式
  python3 local/server.py --offline       # 不访问外网（缺文件直接 404）
  python3 local/server.py --port 80       # 配合 /etc/hosts 指向 svip.btqyb.top 等
  python3 local/server.py --ip 1.2.3.4    # /api/getIpAddress 返回的 IP
"""
import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_ROOT = os.path.join(REPO, "mirror", "files")
UPSTREAM_DEFAULT = "https://download.bt.cn"
VENDOR_UPSTREAM = os.environ.get("LOCAL_VENDOR_UPSTREAM", "http://svip.btqyb.top")
OFFICIAL_RE = re.compile(rb"https?://(?:[A-Za-z0-9-]+\.)*(?:bt\.cn|aapanel\.com|aapanel\.top)(?::\d+)?")
SCRIPT_LOCAL = b"http://panel-local:18080"


def rewrite_script_bytes(data):
    """把从官方下载的 .sh/.init 脚本中的官方地址改为本地别名，并修复已知 Ubuntu 24 兼容问题。"""
    if data.startswith(b"#!") and len(data) < 5 * 1024 * 1024:
        data = OFFICIAL_RE.sub(SCRIPT_LOCAL, data)
        # Ubuntu 24.04 没有可安装的 libaio1（只有 libaio1t64），但 apt-cache show 可能仍返回成功
        if b"apt-cache show libaio1" in data:
            data = data.replace(b"if apt-cache show libaio1 >/dev/null 2>&1; then",
                                b'if apt-cache policy libaio1 2>/dev/null | grep -qE "Candidate: [0-9]"; then')
            data = data.replace(b"libaio1 libncurses5", b"libncurses5")
            data = data.replace(b"    Set_Centos7_Repo\n", b"")
    return data
VERSION = "1.0"

CONF = {
    "root": DEFAULT_ROOT,
    "upstream": UPSTREAM_DEFAULT,
    "offline": False,
    "ip": "auto",
    "_resolved_ip": None,
    "_ip_lock": threading.Lock(),
}

IP_CACHE_FILE = "/tmp/panel_local_mirror_ip"
IP_CACHE_TTL = 3600


def _valid_ipv4(ip):
    try:
        parts = [int(x) for x in ip.split(".")]
        return len(parts) == 4 and all(0 <= x <= 255 for x in parts) and parts[0] not in (0, 127)
    except Exception:
        return False


def get_server_ip():
    """返回服务器公网 IP：--ip 指定值 > 环境变量 LOCAL_MIRROR_IP > 自动探测（缓存）。"""
    with CONF["_ip_lock"]:
        if CONF["_resolved_ip"]:
            return CONF["_resolved_ip"]
        configured = (CONF.get("ip") or "").strip()
        if configured and configured.lower() != "auto":
            CONF["_resolved_ip"] = configured
            return configured
        env_ip = (os.environ.get("LOCAL_MIRROR_IP") or "").strip()
        if env_ip:
            CONF["_resolved_ip"] = env_ip
            return env_ip
        # 文件缓存（1 小时）
        try:
            if os.path.exists(IP_CACHE_FILE) and time.time() - os.path.getmtime(IP_CACHE_FILE) < IP_CACHE_TTL:
                cached = open(IP_CACHE_FILE, "r").read().strip()
                if _valid_ipv4(cached):
                    CONF["_resolved_ip"] = cached
                    return cached
        except Exception:
            pass
        # 外部回显服务（只取公网 IP，不上报面板数据）
        for url in ("https://4.ipw.cn", "https://myip.ipip.net", "https://ip.3322.net",
                    "https://api.ipify.org", "https://ifconfig.me/ip", "https://ipinfo.io/ip",
                    "https://ip.sb", "https://www.cloudflare.com/cdn-cgi/trace"):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "curl/7.81.0"})
                with urllib.request.urlopen(req, timeout=2) as r:
                    text = r.read(300).decode("utf-8", "ignore")
                m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", text)
                if m and _valid_ipv4(m.group(1)):
                    ip = m.group(1)
                    CONF["_resolved_ip"] = ip
                    try:
                        open(IP_CACHE_FILE, "w").write(ip)
                    except Exception:
                        pass
                    return ip
            except Exception:
                continue
        # 兜底：本机默认路由出口地址
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            sock.close()
            if ip and not ip.startswith("127."):
                CONF["_resolved_ip"] = ip
                return ip
        except Exception:
            pass
        return "127.0.0.1"


class Handler(BaseHTTPRequestHandler):
    server_version = "PanelLocalMirror/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- basic helpers ----------
    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s %s%s\n" % (
            time.strftime("%H:%M:%S"), self.client_address[0],
            self.headers.get("Host", "-") + " ", fmt % args))
        sys.stdout.flush()

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", head_only=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, obj, head_only=False):
        self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", head_only)

    def _send_file(self, path, head_only=False):
        ctype, _ = mimetypes.guess_type(path)
        if path.endswith((".sh", ".conf", ".txt", ".panel", ".init", ".pl")):
            ctype = "application/octet-stream" if path.endswith(".panel") else "text/plain; charset=utf-8"
        if not ctype:
            ctype = "application/octet-stream"
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Connection", "close")
        self.end_headers()
        if head_only:
            return
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(1024 * 256)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _clean_path(self, raw):
        p = urllib.parse.urlsplit(raw).path
        p = urllib.parse.unquote(p)
        p = os.path.normpath("/" + p.lstrip("/"))
        if p.startswith("/.."):
            return None
        return p

    # ---------- upstream cache ----------
    def _fetch_upstream(self, relpath, query=""):
        """从 UPSTREAM 拉取到本地 root，返回本地路径；失败返回 None。"""
        if CONF["offline"]:
            return None
        relpath = relpath.split("?", 1)[0]
        url = CONF["upstream"].rstrip("/") + urllib.parse.quote(relpath) + (("?" + query) if query else "")
        root = CONF["root"]
        dest = os.path.normpath(os.path.join(root, relpath.lstrip("/")))
        if not dest.startswith(root + os.sep):
            return None
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".part"
        self.log_message("cache miss, fetching upstream %s", url)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PanelLocalMirror/" + VERSION})
            with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
                while True:
                    chunk = r.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
            try:
                with open(tmp, "rb") as _f:
                    _head = _f.read(2)
                if _head == b"#!":
                    with open(tmp, "rb") as _f:
                        _data = _f.read()
                    _new = rewrite_script_bytes(_data)
                    if _new != _data:
                        with open(tmp, "wb") as _f:
                            _f.write(_new)
            except Exception:
                pass
            if os.path.exists(dest):
                os.replace(tmp, dest)
            else:
                shutil.move(tmp, dest)
            return dest
        except Exception as e:
            self.log_message("upstream fetch failed: %s", e)
            try:
                os.path.exists(tmp) and os.remove(tmp)
            except OSError:
                pass
            return None

    # ---------- local plugin package serving ----------
    def _serve_plugin_zip(self, path, dl_name, head_only):
        size = os.path.getsize(path)
        md5 = None
        try:
            with open(path + ".meta.json", "r", encoding="utf-8") as mf:
                md5 = json.load(mf).get("md5")
        except Exception:
            pass
        if not md5:
            h = hashlib.md5()
            with open(path, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
            md5 = h.hexdigest()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % dl_name.replace('"', ""))
        self.send_header("Content-Length", str(size))
        self.send_header("File-size", str(size))
        self.send_header("Content-md5", md5)
        self.send_header("Connection", "close")
        self.end_headers()
        if head_only:
            return
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------- vendor download proxy (for plugin store installs) ----------
    def _proxy_vendor(self, raw, body, head_only):
        """只代理下载类接口（插件 zip / 部署包列表）到原厂商服务器；不代理任何上报或动态代码接口。"""
        if CONF["offline"]:
            return False
        url = VENDOR_UPSTREAM.rstrip("/") + raw
        method = "POST" if (body or self.command == "POST") else "GET"
        headers = {}
        if self.headers.get("User-Agent"):
            headers["User-Agent"] = self.headers.get("User-Agent")
        headers["Accept"] = "*/*"
        if body:
            headers["Content-Type"] = self.headers.get("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=body if body else None, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=180)
        except Exception as e:
            self.log_message("vendor proxy failed %s: %s", raw, e)
            return False
        try:
            self.send_response(resp.getcode())
            for h in ("Content-Type", "Content-Length", "Content-Disposition", "File-size", "Content-md5", "Cache-Control"):
                v = resp.headers.get(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
            return True
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---------- routing ----------
    def _route(self, head_only, body=b""):
        raw = self.path
        path = self._clean_path(raw)
        if path is None:
            return self._send(400, "bad path", head_only=head_only)
        low = path.lower()
        host = (self.headers.get("Host") or "").split(":")[0]

        # ---- 本地镜像所需的系统信息桩（非授权） ----
        if low in ("/api/iscn",):
            return self._send(200, b"False", head_only=head_only)
        if low in ("/api/getipaddress", "/api/common/getclientip"):
            return self._send(200, get_server_ip().encode(), head_only=head_only)
        if low == "/api/index/get_time":
            return self._send(200, str(int(time.time())).encode(), head_only=head_only)
        if low == "/api/index/get_date":
            return self._send(200, time.strftime("%Y-%m-%d %H:%M:%S").encode(), head_only=head_only)
        if low == "/install/update6.sh":
            return self._send(200, b"#!/bin/bash\necho '[local] vendor auto-update disabled'\nexit 0\n",
                              "application/x-sh", head_only=head_only)
        if low == "/api/panel/is_pro":
            return self._json({"status": True, "msg": "ok", "data": {"is_pro": 1, "pro": 1, "ltd": 1, "endtime": 0}},
                              head_only)
        # ---- 面板插件/软件列表接口（原为厂商云端，现完全本地空列表） ----
        if low == "/panel/get_plugin_list":
            # 非空软件列表：原为厂商云端返回，现从本地 mirror/files/panel_plugin_list.json 读取
            pl_path = os.path.join(CONF["root"], "panel_plugin_list.json")
            try:
                with open(pl_path, "r", encoding="utf-8") as f:
                    return self._send(200, f.read().encode("utf-8"),
                                      "application/json; charset=utf-8", head_only)
            except Exception:
                # 兜底：至少给一个占位条目，避免 get_index_list 因空列表报 401
                return self._json({"status": True, "msg": "ok", "type": [], "list": [
                    {"id": 1, "type": 0, "name": "nginx", "title": "Nginx", "ps": "Web server",
                     "sort": 1, "setup": False, "status": False, "price": 0, "versions": []}
                ], "remarks": {}, "recommend": [], "m_list": [], "pro": 1, "ltd": 1, "ip": CONF["ip"]},
                    head_only)
        if low in ("/panel/get_soft_list_status", "/panel/get_soft_list"):
            return self._json({"status": True, "msg": "ok", "title": "", "body": "", "list": []}, head_only)
        if low == "/panel/get_unbinding":
            return self._json({"status": True, "msg": "ok", "data": {}}, head_only)
        if low == "/api/panel/get_version":
            return self._json({"status": True, "msg": "ok", "version": "9.0.0", "data": {"version": "9.0.0"}}, head_only)
        if low.startswith("/api/panel/get_panel_version") or low.startswith("/api/panel/get_stable_panel_version"):
            return self._json({"status": True, "msg": "ok", "version": "9.0.0", "data": {"version": "9.0.0"}}, head_only)
        if low.startswith("/api/panel/getupdatelogs"):
            return self._json({"status": True, "msg": "ok", "data": []}, head_only)
        if low == "/__status":
            return self._json({"ok": True, "root": CONF["root"], "offline": CONF["offline"],
                               "upstream": CONF["upstream"], "host": host}, head_only)

        # ---- 静态镜像 ----
        rel = path.lstrip("/")
        candidate = os.path.normpath(os.path.join(CONF["root"], rel))
        if candidate.startswith(CONF["root"] + os.sep) and os.path.isfile(candidate):
            if candidate.endswith((".sh", ".init", ".py")) and os.path.getsize(candidate) < 5 * 1024 * 1024:
                try:
                    with open(candidate, "rb") as _f:
                        _data = _f.read()
                    _new = rewrite_script_bytes(_data)
                    if _new != _data:
                        return self._send(200, _new, "text/plain; charset=utf-8", head_only)
                except Exception:
                    pass
            return self._send_file(candidate, head_only=head_only)

        # 目录首页
        if candidate == CONF["root"] or os.path.isdir(candidate):
            idx = os.path.join(candidate, "index.html")
            if os.path.isfile(idx):
                return self._send_file(idx, head_only=head_only)
            return self._send(404, "not found", head_only=head_only)

        # ---- 可缓存代理的 BT 安装资源 ----
        # 只允许代理安装器必需的资源白名单；update/update_panel.sh 等可执行脚本绝不从官方拉取
        cacheable = (
            (low.startswith("/install/") and not low.startswith("/install/update"))
            or low.startswith(("/src/", "/site_total/", "/init/", "/linux/", "/plugin/",
                                "/soft/", "/tools/", "/conf/", "/error/", "/patch/",
                                "/rpm/", "/deb/", "/down/", "/wap/", "/lua/", "/vhost/"))
            or low in ("/net_test",)
        ) and low not in ("/down/download_plugin", "/down/download_plugin_main")
        if cacheable:
            query = urllib.parse.urlsplit(raw).query
            got = self._fetch_upstream(path, query)
            if got and os.path.isfile(got):
                return self._send_file(got, head_only=head_only)
            return self._send(404, "not in local mirror (offline or upstream unavailable): " + path,
                              head_only=head_only)

        # ---- 插件商店下载：本地插件库优先，缺失时才回退原厂商代理 ----
        if low in ("/api/pluginother/get_file", "/down/download_plugin",
                   "/down/download_plugin_main", "/api/panel/get_deplist"):
            local_zip = None
            dl_name = "plugin.zip"
            if low == "/api/pluginother/get_file":
                fname = urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query).get("fname", [""])[0]
                if fname:
                    base = os.path.join(CONF["root"], "plugin_zips")
                    cand = os.path.normpath(os.path.join(base, fname.lstrip("/")))
                    if cand.startswith(base + os.sep) and os.path.isfile(cand):
                        local_zip = cand
                        dl_name = os.path.basename(cand)
            elif low in ("/down/download_plugin", "/down/download_plugin_main"):
                try:
                    form = urllib.parse.parse_qs(body.decode("utf-8", "ignore"), keep_blank_values=True)
                    pname = (form.get("name") or [""])[0]
                    pver = (form.get("version") or [""])[0]
                except Exception:
                    pname, pver = "", ""
                if pname and pver and not any(x in pname + pver for x in ("/", "\\", "..")):
                    cand = os.path.join(CONF["root"], "plugin_pkgs", pname, pver + ".zip")
                    if os.path.isfile(cand):
                        local_zip = cand
                        dl_name = pname + ".zip"
            if local_zip:
                return self._serve_plugin_zip(local_zip, dl_name, head_only)
            if self._proxy_vendor(raw, body, head_only):
                return
            return self._json({"status": False, "msg": "plugin package not found in local library"}, head_only)

        # ---- 其余云端 API：返回安全的本地空桩 ----
        if low.startswith(("/api/", "/newapi/", "/auth/", "/v2/", "/system/", "/bt_cert")):
            return self._json({"status": False, "msg": "local offline stub: " + path, "data": None}, head_only)
        return self._send(404, "not found: " + path, head_only=head_only)

    def do_GET(self):
        try:
            self._route(False)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        try:
            self._route(True)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        # 读取请求体：插件下载接口需要转发 POST 表单；其它接口消费后走同一路由
        body = b""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 0:
                body = self.rfile.read(min(n, 16 * 1024 * 1024))
        except Exception:
            body = b""
        try:
            self._route(False, body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    ap = argparse.ArgumentParser(description="Panel local mirror + API compatibility server")
    ap.add_argument("--port", type=int, default=int(os.environ.get("LOCAL_MIRROR_PORT", "18080")))
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--root", default=os.environ.get("LOCAL_MIRROR_ROOT", DEFAULT_ROOT))
    ap.add_argument("--upstream", default=os.environ.get("LOCAL_MIRROR_UPSTREAM", UPSTREAM_DEFAULT))
    ap.add_argument("--ip", default=os.environ.get("LOCAL_MIRROR_IP", "auto"), help="server public IP; default auto-detect")
    ap.add_argument("--offline", action="store_true", default=os.environ.get("LOCAL_MIRROR_OFFLINE", "") in ("1", "true", "yes"))
    args = ap.parse_args()
    CONF.update(root=os.path.abspath(args.root), upstream=args.upstream, offline=args.offline, ip=args.ip)
    os.makedirs(CONF["root"], exist_ok=True)
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    srv.daemon_threads = True
    print("=" * 62)
    print(" Panel local mirror / API compatibility server")
    print("   listen : http://%s:%d" % (args.bind, args.port))
    print("   root   : %s" % CONF["root"])
    print("   mode   : %s" % ("OFFLINE (no upstream)" if CONF["offline"] else "cache-on-miss from " + CONF["upstream"]))
    print("   mirror : LOCAL_MIRROR=http://%s:%d" % (args.bind, args.port))
    print("   server_ip: %s (auto if not configured)" % CONF["ip"])
    print("=" * 62)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
