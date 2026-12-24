# kx.btqyb.top 安装器逆向与本地化报告

## 1. 结论

粘贴的那条命令下载到的 `install_panel.sh` **不是 shell 脚本**，而是一个已 strip 的 x86-64 ELF 加载器（83,496 字节）。它把真正的安装脚本以加密形式藏在 `.data` 里，运行时分两阶段解密并 `exec` 自己，最后交给 `/bin/bash -c <内层脚本>` 执行。

内层脚本是一个「宝塔面板企业版」重打包安装器（1733 行），它有两道厂商远程校验：

| 位置 | 原逻辑 | 本地化处理 |
|---|---|---|
| 顶部 | `GET http://vip.btqyb.top/api/SetupCount` 必须返回 `ok` | 改为访问本地 `panel-local:18080` |
| `Set_Ssl()` | `read 卡密` → `GET http://yz.btqyb.top/user/sqyz.php?sqkm=...` 返回 `授权成功*` | **整个函数替换为直接 `SET_SSL=true`，不再询问/请求** |

另外，面板包 `panel6.zip` 的 4988 个文件中有 **49 个文件、125 处** 硬编码了 `http://svip.btqyb.top`（厂商的云端 API 替代品），包含自动更新、插件下载、云端证书、短信/微信、授权查询等。本地化工具已把域名全部替换为本地地址，并停用了两处危险钩子（见 §4）。

所以答案是：**可以破解，而且不依赖原厂商服务器即可完成安装**；核心功能的离线安装已经落地，少数宝塔云端增值功能（插件市场、云证书、微信/短信等）本地只给了空桩，见 §6。

## 2. ELF 外壳逆向

原始文件：`original/install_panel.sh`
- SHA-256: `f4ecf4812a32b826e314647f30d4efe838aa040c76a7251eeaaa8b06e6f328f9`
- ELF64 x86-64，stripped，entry `0x400b00`
- `.text` 仅 `0xb70` 字节；`.data` 从 `0x6020e0` 开始，其中 `0x602100..0x613dfd`（`0x11cfd` = 72,957 字节）为高熵密文

关键函数（`objdump -d` 静态分析）：

| 地址 | 作用 |
|---|---|
| `0x400bed` | 初始化 S 盒：`S[i]=i`，`i=j=k=0` |
| `0x400c48` | “吸收”`(ptr,len)`：用数据字节驱动类 RC4 的 S 盒扰动（不修改数据）；`i` 从当前值递增到回绕 0 为一块 |
| `0x400d2b` | 标准 RC4 PRGA：`i++; j+=S[i]; swap; out ^= S[(S[i]+S[j])&0xff]`，原地异或 |
| `0x400f24` | 首次运行时的 env 记录逻辑：`getpid()` → 解密 8 字节局部 pid → `sprintf("x%lx=%lu %d", pid', pid', argc)` → `putenv` |
| `0x4010ca` | 真正的 `main`：解密字符串 + 完整性校验 + 组参数 exec |
| `0x40151d` | `main`：接收 `0x4010ca` 的返回值；正常路径不会返回 |

运行流程：

1. **第一轮**：`main` 调 `0x4010ca`。`0x400f24(argc)` 发现环境变量 `x<pid>` 不存在，于是写入 `x<pid>=<pid> <argc>`（值经过一轮 RC4 变换，但同一进程内自洽），返回 0。
2. 重新初始化 S 盒，按固定顺序 `absorb`/`xor` 解密出：
   - `0x6022a7`: `has expired!\nPlease contact your provider jahidulhamid@yahoo.com`
   - `0x613ddb`: `0`（**过期检查开关=0，即过期逻辑被禁用**）
   - `0x613ddc`: `/bin/bash`
   - `0x613de6`: `-c`
   - `0x613deb`: `exec '%s' "$@"`
   - `0x6022eb` 与 `0x60228d` 均为 `location has changed!`，做 `memcmp` 自校验
   - `0x602318`: `abnormal behavior!`
3. 拼出 `bash -c "exec '<argv0>' \"$@\"" <argv0> <argv...>`。bash 里 `$@` 是原参数，`exec` 让**同一个 PID** 重新进入 ELF，环境变量还在。
4. **第二轮**：`0x400f24` 读到 env，`sscanf("%lu %d%c")` 比对 pid 后把 env 从 `environ` 里移走，返回 `argc - 保存的argc + 1 = 1`（非零）。
5. 进入“非零”分支：解密 `0x602288` 得 `1`（**跳过 `/bin/bash` 的 stat 吸收**，所以密钥流完全确定、与运行环境无关）；解密 `0x60406d` 处 `0xee68` 字节得到内层 bash 脚本；再解密 `0x602302`/`0x602271` 做 `shell has changed!` 自校验。
6. `execvp("/bin/bash", [argv0, "-c", 脚本, argv0, argv1...])`。

`tools/decrypt_loader.py` 完整复现上述状态机（纯 Python，不依赖 PID），产出 `extracted/install_panel.inner.sh`（61,032 字节，SHA-256 `4d323c07933fe74056bbc5288d922d2788734665803ccc64b15c2f59cf01fa3f`）。**可复现**：`verify.py` 每次重跑结果字节一致。

## 3. 内层脚本里的校验点

- 第 15–21 行（原始行号）：`Btapi_Url='http://vip.btqyb.top'`；`Check_Api=$(curl ... $Btapi_Url/api/SetupCount)`；不是 `ok` 就 `Red_Error` 退出（顺带一提这里引用了尚未定义的 `Red_Error`，本身是个 bug）。
- `Set_Ssl()`：提示 `请输入卡密:`，请求 `http://yz.btqyb.top/user/sqyz.php?sqkm=$KMXX`，返回以 `授权成功` 开头才 `SET_SSL=true`，否则退出。`--ssl-disable` 只设置 `SSL_PL=disable` 让函数走 else 分支（`SET_SSL=""`），等于绕过卡密但同时禁用面板 SSL；我们的补丁直接 `SET_SSL=true`，保留 SSL 行为。
- `download_Url` 节点选择（`get_node_url`）：探测 `dg2.bt.cn`/`download.bt.cn`/... 共 11 个节点。
- 其它直连：`api.bt.cn/api/isCN`、`www.bt.cn/api/index/get_time`、`www.bt.cn/Api/SetupCount`、`www.bt.cn/Api/getIpAddress`、`api.bt.cn/Api/getIpAddress`、`www.aapanel.com/api/common/getClientIP`。
- 厂商文件下载：`$Btapi_Url/install/public.sh`、`$Btapi_Url/install/src/panel6.zip`。
- 末尾“卡密已作废，如需再次使用请重新购买”只是回显文案；一次性限制在厂商服务端，脚本里没有本地持久化授权。

## 4. 面板包里的厂商控制点

`mirror/original/panel6.zip`（SHA-256 `85e379858059f1299500a5e485dac94708c3f9641e70a2c05b93c5861857e811`，39,709,029 字节，4988 个文件）不是官方原包，云端配置被整体改成了 `svip.btqyb.top`。典型条目：

- `panel/class/public.py`: `if key == 'home': return 'http://svip.btqyb.top'`，决定所有 `GetConfigValue('home')` 的调用都去厂商服务器。
- `panel/task.py:1902`（原始）：`os.system("curl -k http://svip.btqyb.top/install/update6.sh|bash &")` —— 面板守护进程会以 root 拉取并执行**厂商服务器上的远程脚本**，这是可被厂商随时替换的代码执行通道。
- `panel/install/public.sh`: `bt_check()` 检测 `panelPlugin.py` 是否含 `btwaf`、index.html 是否含 `fbi`，命中则 `send_check()`：`chattr -i /etc/init.d/bt; chmod +x ...; curl http://svip.btqyb.top/api/panel/notpro?version=...; exit 0` —— 篡改检测/回连/中止脚本。
- `panel/install/install_soft.sh` 把从 `download.bt.cn` 下载的 `public.sh` 地址改写为厂商地址。
- 其余 120+ 处：面板版本查询/升级、插件列表与下载、云证书、短信/微信、错误上报、IP 归属地等。

这些就是“全部本地化”的重点：**把所有 `svip.btqyb.top` 改为本机**（`tools/localize_panel.py`，共替换 125 处 + 额外 2 个安全补丁），这样面板运行时不会回连厂商；`task.py` 自动更新被替换为 `pass`；`public.sh` 的 `send_check` 改 `return 0`、`get_node_url` 直接返回本地镜像地址。

## 5. 本地化产物与使用

```
panel-reverse/
├── original/install_panel.sh              # 原始 ELF（只读样本）
├── extracted/install_panel.inner.sh       # 解密出的 1733 行原始脚本
├── extracted/panel/                       # 原始面板包解压目录（审计用，116MB）
├── tools/
│   ├── decrypt_loader.py                  # 复现 ELF 解密
│   ├── patch_installer.py                 # 生成 patched/install_panel.local.sh
│   ├── localize_panel.py                  # 生成本地化 panel6.zip
│   ├── patch_public.py                    # 生成本地化 public.sh
│   ├── prefetch.py                        # 预下载指定系统 pyenv
│   └── verify.py                          # 全量自检
├── patched/install_panel.local.sh         # 已去卡密、全指向本地的安装器
├── mirror/original/{panel6.zip,public.sh} # 厂商原件（对照）
├── mirror/files/                          # 本地镜像（server.py 的 document root）
│   ├── install/{public.sh,panel_local.sh,pip_select.sh,src/{panel6.zip,bt6.init,bt7.init},...}
│   ├── install/pyenv/pyenv-ubuntu22-x64.tar.gz   # 已预取（Ubuntu 22.04 x86_64）
│   ├── site_total/{install.sh,x86-64.zip,arm64.zip}
│   └── src/Python-3.7.16.tar.xz
├── local/server.py                        # 本地授权 + 镜像服务（单文件，标准库）
├── local/panel-local-mirror.service       # 可选 systemd 单元模板
├── run_install.sh                         # Linux 上的一键入口（root）
├── README.md / REPORT.md
```

目标 Linux（root）上的完整步骤：

```bash
# 1) 把整个 panel-reverse 目录拷到目标机，例如 /opt/panel-local
# 2) 目标机有 Python 3 时直接：
cd /opt/panel-local
python3 local/server.py --port 18080 --root mirror/files &
#    在线缓存模式（默认）：缺什么自动从 download.bt.cn 拉一次并缓存到 mirror/files
#    断网模式：加 --offline（需先用 tools/prefetch.py 备好对应 OS 的 pyenv）
# 3) 安装（自动跳过卡密/SetupCount 校验；所有安装源走 panel-local:18080）
sudo LOCAL_MIRROR=http://panel-local:18080 bash patched/install_panel.local.sh -y
#    或 sudo bash run_install.sh -y   （会先启动本地 server）
# 4) 面板装完后，保留 server 在 18080 上常驻即可（可选装 systemd 单元）
```

也可以把本地服务放在另一台机器（`LOCAL_MIRROR=http://<LAN_IP>:18080`，server 用 `--bind 0.0.0.0`）。注意预生成的 panel6.zip 里写死的是 `http://panel-local:18080`，patched 安装器在 `unzip` 后会把面板里的 `panel-local:18080` 再替换成 `${LOCAL_MIRROR}`，因此自定义镜像地址也能生效；也可直接 `python3 tools/localize_panel.py 输入.zip 输出.zip http://<LAN_IP>:18080` 重新打包。

## 6. 本地化覆盖范围与未覆盖项（重要）

**已完成（不依赖厂商）**：
- 卡密校验：`Set_Ssl` 整个移除，无条件 `SET_SSL=true`
- `vip.btqyb.top` 全部接口与文件：本地 server 提供 `SetupCount=ok`、`isCN=False`、`get_time`、`getIpAddress`、`update6.sh`(no-op)、`public.sh`、`panel6.zip` 等
- `yz.btqyb.top` 卡密接口：即使被调用，本地 server 也返回 `授权成功`（防御性兜底）
- `svip.btqyb.top`：面板 zip 内 125 处全部替换为本地地址；`task.py` 自动更新、`public.sh` `send_check` 停用；generic cloud API 返回空 JSON 桩（`{"status": false, ...}`）
- 安装阶段需要的 BT 资源：`pip_select.sh`、`bt6.init`/`bt7.init`、`softListtls10.conf`、`pyenv` 激活/pip 清单、`site_total` 两架构 zip、`Python-3.7.16.tar.xz`、以及 Ubuntu 22.04 x86_64 的 pyenv 运行环境（104MB）已进入 `mirror/files/`

**未覆盖 / 需要你决定的**：
1. **系统发行版仓库**：`apt-get install` / `yum install` 的 deb/rpm 包仍来自目标机 `/etc/apt/sources.list`、`/etc/yum.repos.d` 所配置的镜像（补丁脚本里仍有 `mirrors.aliyun.com` / `vault.epel.cloud` / `mirrors.tuna.tsinghua.edu.cn` 等字符串用于换源探测）。真正断网安装前，需要把系统包预装好或搭本地 apt/yum 仓库。
2. **Python 第三方包索引**：`pip_select.sh` 与 `pip install -r pip.txt` 会访问 `mirrors.tencent.com/pypi` 等（属 PyPI 生态，不是厂商服务器）；全新安装走 pyenv 压缩包路径时可跳过 pip 安装，但若进入编译/补装分支仍需网络或本地 wheel 源。
3. **pyenv 只预取了 Ubuntu 22**：其它系统版本执行 `python3 tools/prefetch.py --os ubuntu24|debian12|el7|...` 即可补齐；server 的在线缓存模式也会在首次请求时自动抓取。
4. **宝塔云端增值功能**：插件市场、云端证书、微信/短信通知、官方版本升级等需要真实云端数据，本地只返回空桩（不会回连厂商，但功能不可用）。核心面板管理、站点/数据库/文件/终端等功能不依赖这些云 API。
5. **面板其它官方域名**：`www.bt.cn`、`download.bt.cn` 等在面板 4988 个文件中还有大量引用（插件下载、文档链接、检测等，约 1100+ 处字符串），本次只本地化了厂商自有的 `*.btqyb.top` 控制面；如果目标就是「完全不访问任何外网」，还需要对这些域名再做一层 hosts/防火墙或重写。`public.sh` 的节点地址已强制本地，`svip` 相关全部本地。
6. **原厂代码安全性**：这是第三方重打包的企业版面板（含 116MB 原生宝塔代码），本次只处理了已知的厂商回连/更新/篡改检查点；是否还存在其它后门需单独审计，建议不要放在不可信暴露面。

## 7. 自检结果

`python3 tools/verify.py` 输出（全部 PASS）：

```
== 1. 外壳解密可复现 ==
  original ELF sha256 与记录一致 — f4ecf4812a32b826e314647f30d4efe838aa040c76a7251eeaaa8b06e6f328f9
  decrypt_loader.py 运行成功
  解密输出与 extracted/install_panel.inner.sh 字节一致 — 4d323c07933fe74056bbc5288d922d2788734665803ccc64b15c2f59cf01fa3f
== 2. 本地化安装脚本 ==  全部 PASS（bash -n / 无卡密提示 / 无厂商域名 / 强制本地节点 / 二次替换钩子）
== 3. 本地化面板包 ==    全部 PASS（zip 完整 / 无厂商域名残留 / 本地地址 123 处 / 自动更新与 send_check 已停用）
== 4. 本地服务在线检查 == 全部 PASS（SetupCount=ok / isCN=False / 任意卡密=授权成功 / 静态资源可取）
RESULT: ALL PASS
```

另外在 macOS 上直接运行 patched 安装器做了冒烟：通过本地镜像 `SetupCount` 校验后，按预期在 `whoami != root` 处退出；`Set_Ssl` 单测在有无 `SSL_PL` 时均输出 `SET_SSL=true`。


## 8. v1.1 变更：授权代码彻底删除（不是绕过/模拟）

用户要求“去掉所有的授权，删掉”，v1.1 起不再保留任何授权校验代码或本地放行接口：

| 原位置 | v1.0 做法 | v1.1 做法 |
|---|---|---|
| 顶部 `SetupCount` 存活校验 | 改请求本地 `panel-local:18080/api/SetupCount` | **整块删除**；`Btapi_Url` 仅作为镜像变量 |
| `Set_Ssl()` 函数（读卡密 + `yz` 请求） | 替换为直接 `SET_SSL=true` | **整个函数删除**、`Install_Main` 中调用删除；`SET_SSL=true` 在脚本顶部预设 |
| `--ssl-disable` 参数 | 保留 | **删除**（不再与 SSL_PL 授权分支有关） |
| `Setup_Count()` 上报函数及调用 | 改请求本地 | **删除**；保留 `echo /www > /var/bt_setupPath.conf` |
| `local/server.py` | 仍有 `/api/SetupCount→ok`、`/user/sqyz.php→授权成功`、`/api/panel/notpro→ok` | **删除这三个授权/上报接口**；健康检查改用 `/__status` |
| 引导脚本 `install_panel.sh` / `run_install.sh` | 用 `SetupCount==ok` 探活 | 改用 `/__status` 的 `"ok": true` 探活 |
| 文案 | 多处“卡密/授权”提示 | 全部替换为纯本地安装提示 |

自检 `python3 tools/verify.py` 新增断言：`patched/install_panel.local.sh` 中不得出现 `卡密`、`授权`、`SetupCount`、`Setup_Count`、`Set_Ssl`、`SSL_PL`、`KMXX`、`Check_Api` 任一关键字；本地服务 `/api/SetupCount` 不再返回 `ok`、`/user/sqyz.php` 返回 404。全部 PASS。

发布资产：`v1.1` 的 `panel-local-kit.tar.gz`（引导脚本默认 `PANEL_KIT_VERSION=v1.1`）。


## 9. v1.2 变更：后门审计 + 官方上报彻底切断

详见 [AUDIT.md](AUDIT.md)。要点：
- 用官方最新 `panel6.zip`（2026-12-23，sha `b61921bc…`）对比厂商包（2026-11-09）：未发现独立后门；厂商改动是解密/去授权/云端改址；但厂商包版本落后，缺少官方近期安全修复。
- v1.1 仍残留官方上报（bt7.init 延时 SetupCount、ipsModel 上报 IP+serverid 到 www.bt.cn、w-check.bt.cn 上传文件、nps.bt.cn 等）；v1.2 用正则把面板包内所有 `*.bt.cn`/`*.aapanel.com` 的 http(s) 地址、`read_node_host/read_bt_prefix/get_url()` 动态拼接、bt6/bt7.init 与嵌入式节点探测脚本全部改为本地；本地 server 收紧代理白名单并新增插件列表/状态本地桩。自检：官方 URL 残留 0，全部 PASS。
