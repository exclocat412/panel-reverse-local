# panel-reverse — 宝塔安装器（kx.btqyb.top）破解 + 全本地化套件

> 原始样本：`curl -sSO http://kx.btqyb.top/install/install_panel.sh` 得到的其实是一个 83KB 的 ELF 加密外壳；解密后是 1733 行的「企业版宝塔」重打包安装脚本。本套件已把全部授权校验（卡密、SetupCount、Set_Ssl、Setup_Count）**整段删除**，并把厂商云端 + 官方 bt.cn/aapanel.com 上报接口全部改为本地；完整逆向细节见 [REPORT.md](REPORT.md)，后门/官方上报审计见 [AUDIT.md](AUDIT.md)。

## 一键安装（和原命令同款，root 下执行）

```bash
if [ -f /usr/bin/curl ];then curl -sSO https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/install_panel.sh;else wget -O install_panel.sh https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/install_panel.sh;fi;chmod +x install_panel.sh && ./install_panel.sh
```

引导脚本会自动下载 release 套件 `panel-local-kit.tar.gz` 到 `/opt/panel-local`，启动本地镜像服务 `panel-local:18080`，再执行无授权版安装器。可自定义：`PANEL_KIT_DIR=/opt/panel-local LOCAL_MIRROR_PORT=18080 ./install_panel.sh -y`。

## 一分钟使用（目标 Linux，root）

```bash
# 0) 将整个 panel-reverse 目录拷到目标机，例如 /opt/panel-local
cd /opt/panel-local
# 1) 启动本地镜像服务（默认 panel-local:18080；只想用已有本地文件可加 --offline）
python3 local/server.py --port 18080 --root mirror/files &
# 2) 跑本地化安装器（脚本内已无任何授权/卡密校验代码）
LOCAL_MIRROR=http://panel-local:18080 bash patched/install_panel.local.sh -y
# 或一键：sudo bash run_install.sh -y
```

预取过的目标系统：**Ubuntu 22.04 x86_64**（`mirror/files/install/pyenv/pyenv-ubuntu22-x64.tar.gz`）。
其它系统先执行 `python3 tools/prefetch.py --os ubuntu24|debian12|el7|el8|el9|...`；不预取时 server 默认在线缓存：首次请求缺失的 `/install/...`、`/src/...` 资源时自动从 `download.bt.cn` 拉取并落盘，之后可 `--offline` 运行。

## 本地服务做了什么

`local/server.py`（纯标准库，Python 3）监听 `panel-local:18080`，只做镜像与兼容桩（**不含任何授权/卡密接口**）：

- 健康检查：`/__status` → `{"ok": true, ...}`（引导脚本用它判断服务是否就绪）
- 安装器所需信息桩：`/api/isCN`→`False`、`/api/index/get_time`、`/api/getIpAddress` 等
- 面板兼容桩：`/api/panel/is_pro`、`/api/panel/get_version` 等
- 静态镜像：`mirror/files/`（public.sh、panel6.zip、pip_select.sh、bt6/bt7.init、softListtls、pyenv、site_total、Python 源码…）
- 缺失 BT 资源：默认从 `https://download.bt.cn` 拉一次并缓存（`--offline` 关闭）
- 其它 `svip.btqyb.top` 的 `/api/* /newapi/* /Auth/* /v2/* /system/*` 返回 `{"status": false, "msg": "local offline stub"}`，不访问外网

## 关键文件

| 路径 | 说明 |
|---|---|
| `original/install_panel.sh` | 原始 ELF 样本（未修改） |
| `extracted/install_panel.inner.sh` | 解密出的原始 1733 行脚本 |
| `patched/install_panel.local.sh` | 无授权（已删除全部卡密/SetupCount/Set_Ssl/Setup_Count 代码）+ 全地址本地化后的安装器 |
| `mirror/files/install/src/panel6.zip` | 本地化面板包：svip/vip/yz 全替换，task.py 自动更新与 public.sh send_check 已停用 |
| `mirror/files/install/public.sh` | 本地化后的 public.sh（节点探测→本地，send_check 停用） |
| `local/server.py` | 本地镜像 + API 兼容桩 + 缓存代理（无授权接口） |
| `tools/*.py` | 解密/打补丁/本地化/预取/自检，全部可复现 |

重新生成产物：

```bash
python3 tools/decrypt_loader.py original/install_panel.sh extracted/install_panel.inner.sh
python3 tools/patch_installer.py extracted/install_panel.inner.sh patched/install_panel.local.sh
python3 tools/localize_panel.py mirror/original/panel6.zip mirror/files/install/src/panel6.zip
python3 tools/patch_public.py mirror/original/public.sh mirror/files/install/public.sh
python3 tools/verify.py     # 全部 PASS
```

## 注意

- 系统包（apt/yum 仓库）与 PyPI 属于发行版/第三方源，本次没有镜像；完全断网前请预装依赖或自建本地包源。面板的插件市场、云证书、短信/微信等云端增值功能在本地只有空桩，核心面板管理功能不受影响。
- `svip.btqyb.top` 被替换为 `http://panel-local:18080`；若把 server 放在别的机器，请用 `LOCAL_MIRROR=http://<LAN_IP>:18080` 运行安装器（安装器会把面板内的 `panel-local:18080` 再替换一次），或用 `tools/localize_panel.py ... http://<LAN_IP>:18080` 重打包。
- 更多细节、覆盖范围与未覆盖项见 [REPORT.md](REPORT.md)。

## 常见问题：面板里提示 “软件列表获取失败(401)!”

原因：本地 `/panel/get_plugin_list` 最初返回空列表，面板首页 `get_index_list` 要求列表非空，否则报 401。
v1.4 已修复：本地 server 直接返回 `mirror/files/panel_plugin_list.json`（365 个软件条目，已做官方域名改写与账号字段清理）。

已经安装过的机器不用重装，热更新本地服务即可：

```bash
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
curl -fsSL -o /opt/panel-local/mirror/files/panel_plugin_list.json https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/mirror/files/panel_plugin_list.json
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
rm -f /www/server/panel/data/plugin_list.json /www/server/panel/data/plugin_bin.pl /www/server/panel/data/plugin_bin.json
/etc/init.d/bt restart
```

刷新面板页面即可。

## 常见问题：面板左上角显示 127.0.0.1 而不是服务器公网 IP

原因：本地 `/api/getIpAddress` 原先固定返回 127.0.0.1，安装器把 `data/iplist.txt` 和 `data/userInfo.json` 的 address 写成了 127.0.0.1。
v1.5 已修复：`local/server.py` 默认 auto 探测服务器公网 IP（`--ip`/`LOCAL_MIRROR_IP` 可覆盖），安装器末尾会把真实 IP 同步进 iplist.txt 与 userInfo.json。

已安装机器热更新：

```bash
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 2
IP=$(curl -fsS -m 10 http://panel-local:18080/api/getIpAddress)
echo "IP=$IP"
echo "$IP" > /www/server/panel/data/iplist.txt
[ -f /www/server/panel/data/userInfo.json ] && sed -i -E "s#\"address\": *\"[^\"]*\"#\"address\":\"$IP\"#" /www/server/panel/data/userInfo.json
/etc/init.d/bt restart
```

刷新面板即可。若自动探测到的不是你要显示的公网 IP，把 `IP=$(...)` 那行改成 `IP=你的公网IP`；或启动 server 时加 `--ip 你的公网IP`。


## 常见问题：登录面板后安装软件失败

原因：面板软件商店安装 Nginx/MySQL/PHP 等需要从本地服务拉取官方安装脚本（`/install/1/nginx.sh`、`/install/1/lib.sh` 等），安装插件需要代理原厂商的插件包下载接口（`/api/Pluginother/get_file`、`/down/download_plugin`）。v1.8 已补齐：

- `/install/*`（除 `update*`）：按需从 `download.bt.cn` 拉取并缓存到 `mirror/files/`（已预置 nginx/lib/jdk/redis 等脚本）
- `/api/Pluginother/get_file`、`/down/download_plugin`、`/down/download_plugin_main`、`/api/panel/get_deplist`：流式代理到 `svip.btqyb.top`（数据下载，不上报）
- `update6.sh`/`update_panel.sh`/`install/update/*` 仍保持 no-op/404，不会从官方拉更新脚本

已安装机器热更新（无需重装）：

```bash
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 1
```

并建议注册 systemd 服务（否则服务器重启后本地服务不在，软件商店/安装都会失败）：

```bash
cat >/etc/systemd/system/panel-local-mirror.service <<'EOF'
[Unit]
Description=Panel local mirror API
After=network.target
[Service]
ExecStart=/usr/bin/python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files
Restart=always
RestartSec=2
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable --now panel-local-mirror.service
```

然后刷新面板重试安装即可。

## 常见问题：日志/面板里出现很多 127.0.0.1:18080

v2.0 起本地服务地址统一改用主机别名 `panel-local:18080`（引导脚本自动写入 `/etc/hosts`：`127.0.0.1 panel-local`，服务仍只监听本机），安装器、面板源码、插件列表、init 脚本里都不再出现 `127.0.0.1:18080`。

已安装机器迁移（root）：

```bash
grep -qE '[[:space:]]panel-local([[:space:]]|$)' /etc/hosts || echo '127.0.0.1 panel-local' >> /etc/hosts
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
grep -rIl '127\.0\.0\.1:18080' /opt/panel-local /www/server/panel 2>/dev/null | while IFS= read -r f; do
  sed -i 's#127\.0\.0\.1:18080#panel-local:18080#g' "$f"
done
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 1
/etc/init.d/bt restart
```

说明：`panel-local` 只是 `127.0.0.1` 的别名，避免界面和日志里出现回环 IP；本机服务仍只监听回环，不对外暴露。

## 常见问题：左上角服务器 IP 字体偏小

官方前端在 IP 长度 ≥ 11 时会套 `text-small`（12px），所以 `198.84.102.68` 这类长 IP 字号比 `127.0.0.1` 小。v2.1 已改为固定 `text-base`（14px，与截图一致）。

已安装机器热更新（无需重装）：

```bash
sed -i 's/v(a)>=11?`text-small`:`text-base`/text-base/g' /www/server/panel/BTPanel/static/js/layout.js
sed -i 's/w(s)>=11?"text-small":"text-base"/"text-base"/g' /www/server/panel/BTPanel/static/js/layout-legacy.js
```

然后浏览器 Ctrl+F5 强制刷新（清掉旧 JS 缓存）。

## 常见问题：MySQL 5.7 2 秒失败 / Nginx 安装 10 多分钟后失败

- MySQL 5.7 快速失败通常是 `mysql.sh` 的内存门槛：编译安装要求至少 **1560MB 空闲内存**，不足会直接 `exit 1`。日志可在 `/tmp/panelShell.pl` 确认；临时跳过校验 `touch /www/server/panel/install/i_mysql.pl`（内存不足时编译仍可能失败，建议加 swap 或换 MariaDB/升级配置）。
- Nginx 1.28 长时间后失败通常是系统太旧：当前官方 `nginx.sh` 只对 Debian 10/11/12/13、Ubuntu 18+、CentOS 7+ 等提供极速安装包，Debian 9 会回退到源码编译并失败。**建议使用 Debian 12 或 Ubuntu 22.04/24.04 全新安装**。
- v2.2 补齐了 `lib.sh`/`nginx.sh`/`mysql.sh` 用到的 `/soft/`、`/tools/`、`/conf/`、`/error/`、`/patch/`、`/rpm/`、`/deb/` 等下载前缀代理，并把下载到的安装脚本里的官方 URL 改写成 `panel-local:18080`。

## 常见问题：Ubuntu 24 安装 MySQL 5.7 报 libaio1 / Set_Centos7_Repo / openssl111 404

v2.3 已修复：本地代理由下载官方 mysql.sh 时自动把 `apt-cache show libaio1` 判断改为 `apt-cache policy ... Candidate`（Ubuntu 24 只有 libaio1t64），并去掉上游脚本误调用的 `Set_Centos7_Repo`；v2.2 起 `/deb/`、`/soft/` 等下载前缀已可正常代理。
已安装机器只需更新 `/opt/panel-local/local/server.py` 并重启本地服务，然后重试安装。

## 常见问题：首页顶部显示“专业版 2026-xx-xx 续费”

这是 `homeHeaderPay` / `homeHeaderTooltip` 授权状态挂件。v2.4 已把面板 `class/config.py` 的 `ad_hide_config` 默认值改为隐藏：`homeHeaderPay=True`、`homeAuth=True`、`tab=True`、`homeHeaderTooltip=True`。

已安装机器热更新：

```bash
sed -i 's/# "homeHeaderPay": False,/ "homeHeaderPay": True,/; s/# "homeAuth": False,/ "homeAuth": True,/; s/# "tab": False,/ "tab": True,/' /www/server/panel/class/config.py
python3 - <<'PY'
import json,os
p='/www/server/panel/data/ad_hide_config.json'
d=json.load(open(p)) if os.path.exists(p) else {}
d.update({"homeHeaderPay":True,"homeHeaderTooltip":True,"homeOverview":True,"homeSoft":True,"homeAuth":True,"tab":True})
json.dump(d,open(p,'w'))
PY
/etc/init.d/bt restart
```

浏览器 Ctrl+F5 强刷即可。

## 常见问题：节点选择显示“本机节点（127.0.0.1）”

官方 `node.sql` 把本机节点 server_ip 初始化成 127.0.0.1。v2.5 在 `nodeMod.py` 的 `get_node_list`/`get_all_node` 里对本地节点改用 `public.GetLocalIp()`（即 iplist.txt 里的公网 IP），并同步修改 `node_db.get_local_node` 兜底值。

已安装机器热更新：

```bash
python3 - <<'PY'
p='/www/server/panel/mod/project/node/nodeMod.py'
s=open(p,encoding='utf-8').read()
a='            if node["app_key"] == "local" and node["api_key"] == "local":\n                node["address"] = public.getPanelAddr()\n'
b=a+'                if not node.get("server_ip") or node.get("server_ip") in ("127.0.0.1", "localhost"):\n                    node["server_ip"] = public.GetLocalIp()\n'
if a in s and 'server_ip"] = public.GetLocalIp()' not in s: s=s.replace(a,b,1)
c='            i["is_local"] = (i["app_key"] == "local" and i["api_key"] == "local")\n'
d=c+'            if i["is_local"] and (not i.get("server_ip") or i.get("server_ip") in ("127.0.0.1", "localhost")):\n                i["server_ip"] = public.GetLocalIp()\n'
if c in s and 'i["server_ip"] = public.GetLocalIp()' not in s: s=s.replace(c,d,1)
open(p,'w',encoding='utf-8').write(s)
p='/www/server/panel/mod/project/node/dbutil/node_db.py'
s=open(p,encoding='utf-8').read().replace('"server_ip": "127.0.0.1",','"server_ip": public.GetLocalIp(),')
open(p,'w',encoding='utf-8').write(s)
PY
/etc/init.d/bt restart
```

`cat /www/server/panel/data/iplist.txt` 应为服务器公网 IP；若不对先修正该文件再重启。

## 常见问题：安装插件报 `not in local mirror ... /down/download_plugin`

v2.2 加入 `/down/` 下载前缀代理后，误把厂商插件下载接口 `/down/download_plugin`、`/down/download_plugin_main` 当成 download.bt.cn 静态资源代理；v2.6 已把这两个路径排除并优先走厂商下载代理。

同时去掉了错误页面模板 `panel_error.html` 里的“宝塔论坛地址”链接（之前被本地化成了 127.0.0.1/panel-local 地址）。

已安装机器热更新：

```bash
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 1
python3 - <<'PY'
import re
p='/www/server/panel/BTPanel/templates/default/panel_error.html'
s=open(p,encoding='utf-8').read()
s=re.sub(r'请截图此窗口到宝塔论坛发贴寻求帮助, 论坛地址：<a[^>]*>.*?</a>', '请点击“复制错误信息”保存日志。', s)
open(p,'w',encoding='utf-8').write(s)
PY
/etc/init.d/bt restart
```

## 常见问题：安装插件报 KeyError: 'content-md5'

`panelPlugin.__download_plugin` 会校验厂商插件下载响应头里的 `Content-md5`（以及 `File-size`）。v2.7 的 `_proxy_vendor` 已补上 `Content-md5` 转发。

同时把错误页/前端里的 `*/bbs` 链接恢复为宝塔官方地址 `https://www.bt.cn/bbs`（不再显示本地镜像地址）。

已安装机器热更新：

```bash
curl -fsSL -o /opt/panel-local/local/server.py https://raw.githubusercontent.com/exclocat412/panel-reverse-local/main/local/server.py
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 1
grep -rIlE '(127\.0\.0\.1|panel-local):18080/bbs' /www/server/panel 2>/dev/null | while IFS= read -r f; do
  sed -i -E 's#https?://(127\.0\.0\.1|panel-local):18080/bbs#https://www.bt.cn/bbs#g' "$f"
done
/etc/init.d/bt restart
```

## 完全离线插件库（v2.8）

`tools/prefetch_plugins.py` 已把插件商店的包预取到本地（这些大文件不进 git，但已打进 release 的 `panel-local-kit.tar.gz`）：

- `mirror/files/plugin_zips/`：74 个带 `download` 字段的插件 zip（约 129MB；列表里另有 20 个上游本身返回“云端不存在该插件文件”，无法预取）
- `mirror/files/plugin_pkgs/<name>/<version>.zip`：254 个非软件类插件共 475 个版本（约 253MB，含 btwaf 9.9.0、8.9/8.8 等），每个包带 `.meta.json`（size/md5）
- `/down/download_plugin` 与 `/api/Pluginother/get_file` 现在**优先从本地插件库返回**（带 File-size / Content-md5 / Content-Disposition 头），只有本地缺失且不是 `--offline` 时才回退厂商 `svip.btqyb.top`
- 本地服务加 `--offline`（或环境变量 `LOCAL_MIRROR_OFFLINE=1`）后，插件下载完全不出网；缺失包返回 JSON 错误

已安装机器更新套件（不重装面板）：

```bash
cd /tmp
curl -fL -o panel-local-kit.tar.gz https://github.com/exclocat412/panel-reverse-local/releases/download/v2.8/panel-local-kit.tar.gz
mkdir -p /opt/panel-local
tar xzf panel-local-kit.tar.gz -C /opt/panel-local --strip-components=1
pkill -f '/opt/panel-local/local/server.py' 2>/dev/null
nohup python3 /opt/panel-local/local/server.py --port 18080 --root /opt/panel-local/mirror/files >/tmp/panel_local_mirror.log 2>&1 &
sleep 1
```

然后刷新面板重试安装插件即可。

## v2.9 修复的 bug

- bootstrap 之前只判断 `/opt/panel-local/local/server.py` 是否存在：已有旧套件时不会重新下载，导致新版本/插件库不生效。现改为比对 `$KIT_DIR/.kit-version` 与 `KIT_VERSION`，不一致就重新下载解压并重启旧 server。
- 更新套件时自动停掉旧的 `local/server.py`（systemd 活跃时 `systemctl restart panel-local-mirror`），避免继续跑旧代码。
- `patched/install_panel.local.sh` 顶部自行写入 `/etc/hosts` 的 `127.0.0.1 panel-local` 别名，即使不走 bootstrap 直接执行也能工作。
- 之前多次“改了 server.py 但面板仍报旧错误”，根因就是以上第一条。

## v3.0 官方通信复核

- 面板官方节点配置 `data/node.json`、`config/node.json`、`config/api_node.json` 全部本地化/清空官方 IP。
- 所有 `ping6 download.bt.cn`、`ping www.bt.cn` 已改为 `ping panel-local`。
- 面板内官方 URL 只剩 `https://www.bt.cn/bbs` 帮助链接；插件包本身仍可能请求官方 API（未改动，详见 AUDIT.md 2026-12-26 复核）。

## v3.1 运行时彻底移除厂商回退

- `local/server.py` 已删除 `VENDOR_UPSTREAM` 与 `_proxy_vendor`：插件下载接口 `/down/download_plugin`、`/down/download_plugin_main`、`/api/Pluginother/get_file`、`/api/panel/get_deplist` **只读本地插件库**，缺失时返回 `{"status":false,"msg":"plugin package not found in local library"}`，不会访问 `svip.btqyb.top`。
- `tools/prefetch_plugins.py` 仍保留厂商上游，仅在构建离线插件库时手动执行，运行时完全不用。
- `tools/verify.py` 新增检查：server.py 无厂商回退代码；缺失插件请求只返回本地 JSON 错误。
