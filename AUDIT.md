# 安全审计报告：后门排查 & 官方上报脱离（v1.2）

审计时间：2026-12-24
审计对象：`original/install_panel.sh`（ELF 外壳）、`extracted/install_panel.inner.sh`、厂商 `panel6.zip`、本地化后的 `mirror/files/install/src/panel6.zip`、镜像里的 `bt6.init`/`bt7.init`/`public.sh`/`site_total/install.sh`、本套件自己的 `local/server.py` 与安装脚本。

## 结论

1. **未发现独立的恶意后门**（webshell、隐藏管理员、SSH 公钥植入、凭据窃取、定时反弹 shell、混淆载荷等）证据。厂商包相对官方的改动主要符合“解密 + 去授权 + 把云端换到自己服务器”的破解版特征。
2. **但厂商版存在很高的供应链风险**：root 自动更新走厂商域名、插件列表走厂商域名、每 5 小时把 `uid/serverid/MAC` 发往厂商服务器、`public.sh` 有篡改自检回连。这些在 v1.1/v1.2 已改为本地或停用。
3. **v1.1 之前仍残留官方上报**（例如 `bt7.init` 用 `at now + 5 minutes` 延时上报 `www.bt.cn/Api/SetupCount`、`ipsModel` 把 IP 列表+uid/serverid 发 `www.bt.cn`、`w-check.bt.cn` 上传可疑文件等）。**v1.2 已全部改到本地并从面板包/初始化脚本中清除官方 URL**，自检显示官方 URL 残留为 0。
4. **厂商包基于较旧的官方构建（2026-11-09）**，而官方 `panel6.zip`（2026-12-23，同版本 13.2.0）包含更新后的安全修复。对比可见厂商包缺少官方在 `BTPanel/__init__.py` 中对文件分享下载的路径穿越修复等。**建议不要把此面板直接暴露公网，至少限制访问来源**。
5. 仍有非官方/非上报类外联：系统 apt/yum 源、PyPI/npm/镜像站、Let's Encrypt/DNS API（正常申请证书）、WordPress API、`ifconfig.me`、`scanner.baidu.com`、`download.veinmind.tech`、阿里云元数据 `100.100.100.200` 等；属系统/可选功能，详见 §3。要完全断网需另行处理。

## 1. 后门排查方法与结果

### 1.1 与官方最新包做二进制级 diff
- 官方包：`https://download.bt.cn/install/src/panel6.zip`，哈希 `b61921bc9ae4a3fe98d4f6f38b42f7667292fb71bc8827e6129a6486a0434ad5`，4680 个文件，时间 2026-12-23。
- 厂商包：4988 个文件（4637 非目录），时间 2026-11-09。
- 厂商新增 18 个、删除 19 个、修改 387 个（其中 277 个是 minified JS 的构建差异，identifier 重排，无新增域名/无 `document.cookie`/`localStorage`/`atob`/WebSocket 等增量；39 个 .py 是官方加密文件被厂商解密成明文）。

厂商新增文件：
- `panel/class/PluginLoader.py`：官方编译 `.so` 的纯 Python 替代，逻辑为加载本地插件、从 `svip.btqyb.top/panel/get_plugin_list` 拉列表、AES/base64 缓存插件列表。未见隐蔽执行。
- `panel/BTPanel/static/bt.js`：移除危险操作确认框/计算题（破解版常见），会降低误操作保护，但非后门。
- `panel/data/agent/skills/...`：面板自带 Agent 技能文档/脚本，属正常功能文件。

### 1.2 厂商改动分类（57 个明文的 py/sh 文件 diff）
- 官方 URL → `svip.btqyb.top`（授权/云端接口）。
- 授权绕过：`GetConfigValue('home')` 硬编码厂商、`is_bind()` 直接 `True`、`get_improvement()` 直接 `False`、插件 `endtime=now+10年`、去掉 `get_cloud_list_status/is_verify_unbinding/total_keyword` 部分调用、`PluginLoader` 明文插件列表、`acme_v2._verify=False` 等。
- 厂商主动停掉的官方上报：`userlogin.py` 删除登录异常上报 `api.bt.cn/bt_error`；`config.err_collection` 整段删除；`public.err_collect` 首行 `return`；`BTPanel/__init__` 删除请求异常上报；`task.py` 注释 `task_ssh_error_count/flush_docker_hub_repos/refresh_domain_cache`；`get_nps_new` 直接返回失败；`check_domain_cloud` 首行 `return` 等。
- 其它：PHP/MySQL 版本兼容补丁；`task.py:1902` 的 root 自动更新 URL 改为厂商；`public.sh` 增加 `send_check()` 回连厂商 `notpro`；`install_soft.sh` 把 `public.sh` 下载地址改为厂商。

### 1.3 危险模式扫描
- `eval/exec/compile`：`public.load_module()`（从 `home/api/panel/get_py_module` 拉代码后 exec）、插件导入等；`get_py_module` 现在指向本地 stub（返回 `status:false`，`load_module` 会安全返回 False）。这些是官方原有机制，不是厂商后门。
- `pickle.loads`：仅在 `cachelib` 会话/任务缓存，使用本地文件缓存，官方原有。
- `curl|bash`：`task.py:1902`、`upgrade_panel.py:582`、`jobs.py:1099`、`free_site_total`。v1.2 均已改为本地地址：`/install/update6.sh` 由本地 server 返回 no-op；`/install/update_panel.sh` 不在缓存白名单、返回 404；`free_site_total` 走本地镜像的 `site_total/install.sh`。
- 未发现硬编码可疑 C2 IP、外发邮箱、dmpe/反弹 shell、隐藏用户、写入 `/etc/shadow` 的异常逻辑；`authorized_keys` 写入是官方 SSH 终端公钥管理功能。

> 局限：面板有 4988 个文件/约 116MB Python+PHP 代码，本次做了静态 diff+关键词/危险模式扫描，**不是形式化证明**。建议运行在独立容器/低权限环境并限制出站。

## 2. 官方上报：v1.1 残留与 v1.2 处理

v1.1 只替换了 `svip/vip/yz.btqyb.top`，仍残留以下官方触点（审计发现）：

| 位置 | 行为 |
|---|---|
| `init/src/bt7.init:351`（会装到 `/etc/init.d/bt` 和 `/www/server/panel/init.sh`） | `at now + 5 minutes` 延时执行 `curl https://www.bt.cn/Api/SetupCount?type=Linux` |
| `bt6.init:143/389`、`bt7.init:152/424-436` | 调 `www.bt.cn/api.bt.cn/aapanel.com` 的 `getIpAddress` |
| `class/safeModel/ipsModel.py:80,139`、`freeipModel.py:59` | POST `www.bt.cn/api/panel/get_ip_info`、`/api/ip/info`，上报 IP 列表 + uid/serverid |
| `class/projectModel/safecloudModel.py:541`、`safe_detectModel.py:242` | 上传可疑文件到 `w-check.bt.cn/upload_web.php` / `check.php` |
| `webscanningModel.py:392`、`safecloudModel.py:390/2247`、`webshell_check.py:177` | 调 `www.bt.cn/checkWebShell.php` 云端查杀接口 |
| `class/config.py`（`nps.bt.cn` 多处） | 问卷/订单/证书接口（部分已被厂商 `get_nps_new` 短路） |
| `class/system.py:1423`、`class/ajax.py:927` | `$home/Api/SetupCount?type=Linux` |
| `public.py: read_node_host/read_bt_prefix/get_url()` | 用裸 `www/api/download.bt.cn` 动态拼回官方 URL；`CheckMyCnf` 内嵌脚本 ping `dg2.bt.cn/download.bt.cn` 及硬编码 IP `103.224.251.67`、`128.1.164.196` |
| `mod/base/public_aap/common.py:1763,4125,7191` | `geterror.aapanel.com/bt_error`、`brandnew.aapanel.com/api/setupCount/setupWP`、`wafapi*.aapanel.com/api/getIpAddress` |

### v1.2 的修复
- `tools/localize_panel.py` 新增正则：把所有 `http(s)://*.bt.cn`、`*.aapanel.com`、`*.aapanel.top` 全部替换为本地服务地址（本次共修改 483 个文件、1624 处）；同时把 `public.py` 的 `read_node_host()` 强制返回本地节点、`read_bt_prefix()`/`get_url()` 的拼接协议改 http，并替换 `CheckMyCnf` 内嵌脚本里的官方节点与硬编码 IP。
- `tools/patch_assets.py` 本地化 `bt6.init`/`bt7.init`/`site_total/install.sh`：官方 URL→本地，`bt7.init` 的延时 `SetupCount` 上报行删除。
- `local/server.py`：代理缓存只允许安装器需要的白名单（`/install/pyenv/ /install/src/ /install/conf/ /install/pip_select.sh /src/ /site_total/ /net_test`），**绝不会从官方拉取 `update*.sh`/更新包**；新增 `/panel/get_plugin_list`、`/panel/get_soft_list_status`、`/panel/get_unbinding`、`/panel/get_soft_list` 本地空桩。
- 验证结果：本地化 zip 中 `http(s)://*.bt.cn|aapanel.com|aapanel.top` 命中 **0**；`bt6.init/bt7.init/site_total/install.sh` 中官方域名/SetupCount 命中 **0**；`python3 tools/verify.py` 全部 PASS（见仓库最新运行输出）。

## 3. 仍然存在的外联（非官方上报 / 可选功能，供你决定是否继续切）

- 系统包源与 Python/npm 源：`mirrors.aliyun.com`、`mirrors.tencent.com`、`pypi.org`、`registry.npmmirror.com`、`github.com` 等；安装系统依赖/插件时触发。
- 证书/域名 API（用户主动申请证书时）：Let's Encrypt、`route53.amazonaws.com`、`dnsapi.cn`、`acme.litessl.com` 等。
- 第三方 IP/扫描接口：`ifconfig.me`（发信 IP 查询）、`scanner.baidu.com`（`public.upload_file_url` 文件扫描，用户触发）、`download.veinmind.tech`（Docker 安全扫描组件仓库）、`100.100.100.200`（阿里云元数据，仅云上内网）。
- 面板文档/更新日志/证书帮助等超链接已改为 localhost（点击不可用，但不会再访问官方）。
- 若要“完全无外网”，建议在防火墙层只放行面板/站点业务端口，或把本地面板放在无默认路由的容器里。

## 4. 复现审计

```bash
# 官方包对照（可重现）
curl -sS -o /tmp/official_panel6.zip https://download.bt.cn/install/src/panel6.zip
sha256sum /tmp/official_panel6.zip   # b61921bc9ae4a3fe98d4f6f38b42f7667292fb71bc8827e6129a6486a0434ad5
python3 tools/verify.py              # 全部 PASS
```

## 2026-12-26 复核：与宝塔官方通信检查（v3.0）

### 核心面板/安装器
- 已本地化面板 zip 中官方 `bt.cn/aapanel.com/aapanel.top` **URL 共 341 处，全部是 `https://www.bt.cn/bbs` 论坛/帮助超链接**（用户要求保留官方地址；仅点击触发，不是自动上报/请求）；其余官方 API/下载 URL 残留 0，`svip/vip/yz.btqyb.top` 残留 0。
- `data/node.json`、`config/node.json` 的所有官方节点地址/IP 已改为 `panel-local:18080`；`config/api_node.json` 的节点 IP 全部清空。
- `tools.py`、`upgrade_panel_optimized.py`、`upgrade_py313.sh`、`upgrade_py313_bundle.sh` 的 `ping6 download.bt.cn` 已改为 `ping panel-local`；`BTPanel/__init__.py` 的终端快捷命令 `ping www.bt.cn` 改为 `ping panel-local`。
- 面板核心代码仍保留若干写 `/etc/hosts` 的辅助函数（绑定/清理 www/api.bt.cn）以及节点域名比较列，这些函数本身不发网络请求；由于所有 URL 已指向 panel-local 且节点配置已本地化，不会触发官方 HTTP 上报。
- 安装器/引导脚本对外只访问 GitHub（下载套件）和本机 `panel-local:18080`；面板安装资源由本地 server 按需从 `https://download.bt.cn` 拉取并缓存（CDN 下载，不是上报）。加 `LOCAL_MIRROR_OFFLINE=1` 或 `--offline` 后不再回源；未缓存的包会 404。
- `local/server.py` 默认自动探测公网 IP 会访问第三方回显服务（4.ipw.cn/myip.ipip.net/ipify 等），不属于宝塔官方；可用 `--ip <公网IP>` 或 `LOCAL_MIRROR_IP` 避免。

### 尚未切断的官方触点（插件包层面）
- 离线插件库 549 个 zip 中，467 个含非 `/bbs` 的官方域名引用（共 1621 处），其中 344 个含 `api.bt.cn`/`www.bt.cn/api`/`download.bt.cn`/`w-check.bt.cn`/`mts.bt.cn` 等 API/下载类引用。
- 例：`btwaf 9.9.0` 内 `btwaf_main.py` 会向 `https://api.bt.cn/bt_waf/submit_waf_block_logs` 提交 WAF 拦截日志、请求 `get_malicious_ip`、`checkWebShell.php`、`get_ip_info`、`get_geo2ip` 等；`total` 插件安装脚本从 `download.bt.cn` 下载 Lua 库，并请求 `www.bt.cn/api/panel/get_ip_info`。
- 这些是原厂商插件包内容，为免破坏插件 MD5/功能未改动；如果要求“任何插件都零官方通信”，需要把这 467 个插件包内官方 URL 批量改写为 `http://panel-local:18080` 并同步更新 `panel_plugin_list.json` 的 md5/size 与 `.meta.json`，或在系统防火墙/hosts 层阻断 `*.bt.cn`（会同时影响官方论坛链接与插件云功能）。

### 其它非官方外联（正常功能/系统级）
- 系统 apt/yum 源、PyPI、npm 镜像、Let's Encrypt/云 DNS API（申请证书）、`ifconfig.me`、`scanner.baidu.com`、`download.veinmind.tech` 等。

### v3.1 补充：移除厂商运行时回退
- `local/server.py` 已删除 `VENDOR_UPSTREAM` / `_proxy_vendor`，所有插件下载接口仅读本地 `plugin_zips` / `plugin_pkgs`，本地缺失直接返回本地 JSON 错误，不再请求 `svip.btqyb.top`。
- 厂商上游现仅存在于离线库构建脚本 `tools/prefetch_plugins.py`（手动运行，不参与面板运行）。
