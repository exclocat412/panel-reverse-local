#!/bin/bash
# =====================================================================
# 本地化宝塔安装器 — 一键引导脚本（替代 kx.btqyb.top 那条命令）
# 流程：下载本地化套件 release -> 解压到 /opt/panel-local
#       -> 启动本地镜像服务（别名 panel-local:18080 -> 127.0.0.1）-> 执行 patched 安装器
# 用法： ./install_panel.sh  [-y] [其它原安装器参数]
# =====================================================================
set -u

KIT_DIR="${PANEL_KIT_DIR:-/opt/panel-local}"
KIT_VERSION="${PANEL_KIT_VERSION:-v2.9}"
KIT_URL="${PANEL_KIT_URL:-https://github.com/exclocat412/panel-reverse-local/releases/download/${KIT_VERSION}/panel-local-kit.tar.gz}"
PORT="${LOCAL_MIRROR_PORT:-18080}"
LOCAL_MIRROR="${LOCAL_MIRROR:-http://127.0.0.1:${PORT}}"

if [ "$(id -u)" != "0" ]; then
    echo "请使用 root 权限执行本脚本。" >&2
    exit 1
fi

# 本地服务使用别名 panel-local（/etc/hosts 指向 127.0.0.1），日志/UI 中不再出现 127.0.0.1 地址
if ! grep -qE '[[:space:]]panel-local([[:space:]]|$)' /etc/hosts 2>/dev/null; then
    echo '127.0.0.1 panel-local' >> /etc/hosts 2>/dev/null || true
fi

# ---------- 基础工具：curl / wget ----------
if [ ! -f /usr/bin/curl ] && ! command -v curl >/dev/null 2>&1; then
    echo "[0/3] 检测到缺少 curl，尝试安装..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -y >/dev/null 2>&1
        DEBIAN_FRONTEND=noninteractive apt-get install -y curl wget >/dev/null 2>&1
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y curl wget >/dev/null 2>&1
    elif command -v yum >/dev/null 2>&1; then
        yum install -y curl wget >/dev/null 2>&1
    fi
fi
if ! command -v curl >/dev/null 2>&1; then
    echo "缺少 curl，且自动安装失败，请先手动安装 curl。" >&2
    exit 1
fi

# ---------- 基础工具：python3（本地镜像服务需要） ----------
if ! command -v python3 >/dev/null 2>&1; then
    echo "[0/3] 检测到缺少 python3，尝试安装..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -y >/dev/null 2>&1
        DEBIAN_FRONTEND=noninteractive apt-get install -y python3 >/dev/null 2>&1
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y python3 >/dev/null 2>&1
    elif command -v yum >/dev/null 2>&1; then
        yum install -y python3 >/dev/null 2>&1
    fi
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "缺少 python3，且自动安装失败，请先手动安装 python3。" >&2
    exit 1
fi

# ---------- 1. 下载并解压本地化套件 ----------
KIT_MARK="$KIT_DIR/.kit-version"
if [ ! -f "$KIT_DIR/local/server.py" ] || [ "$(cat "$KIT_MARK" 2>/dev/null)" != "$KIT_VERSION" ]; then
    echo "[1/3] 下载本地化套件 (${KIT_VERSION}) ..."
    TMP="$(mktemp /tmp/panel-local-kit.XXXXXX.tar.gz)"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 --connect-timeout 15 -o "$TMP" "$KIT_URL" || { echo "套件下载失败" >&2; rm -f "$TMP"; exit 1; }
    else
        wget -O "$TMP" "$KIT_URL" || { echo "套件下载失败" >&2; rm -f "$TMP"; exit 1; }
    fi
    echo "[2/3] 解压到 ${KIT_DIR} ..."
    mkdir -p "$KIT_DIR"
    tar xzf "$TMP" -C "$KIT_DIR" --strip-components=1 || { echo "解压失败" >&2; rm -f "$TMP"; exit 1; }
    rm -f "$TMP"
    chmod +x "$KIT_DIR/run_install.sh" "$KIT_DIR/patched/install_panel.local.sh" "$KIT_DIR/local/server.py" 2>/dev/null || true
    echo "$KIT_VERSION" > "$KIT_MARK"
    # 套件已更新：停掉旧 server 进程（systemd 会自动拉起新代码；否则下面会重新 nohup 启动）
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet panel-local-mirror 2>/dev/null; then
        systemctl restart panel-local-mirror 2>/dev/null || true
    else
        pkill -f "$KIT_DIR/local/server.py" 2>/dev/null || true
    fi
    sleep 0.5
else
    echo "[1/3] 检测到本地套件已是最新: ${KIT_DIR} (${KIT_VERSION})"
fi

# ---------- 2. 启动本地镜像服务 ----------
up() { curl -fsS -m 2 "$LOCAL_MIRROR/__status" 2>/dev/null | grep -q '"ok": true'; }

if ! up; then
    echo "[3/3] 启动本地服务..."
    nohup python3 "$KIT_DIR/local/server.py" --port "$PORT" --root "$KIT_DIR/mirror/files" \
        >/tmp/panel_local_mirror.log 2>&1 &
    echo $! >/tmp/panel_local_mirror.pid
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        sleep 0.5
        up && break
    done
fi

if ! up; then
    echo "本地服务启动失败，日志: /tmp/panel_local_mirror.log" >&2
    tail -20 /tmp/panel_local_mirror.log 2>/dev/null >&2
    exit 1
fi

# ---------- 2b. 注册 systemd 服务（重启后本地服务仍在） ----------
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    PY3="$(command -v python3)"
    cat >/etc/systemd/system/panel-local-mirror.service <<EOF
[Unit]
Description=Panel local mirror API
After=network.target

[Service]
ExecStart=${PY3} ${KIT_DIR}/local/server.py --port ${PORT} --root ${KIT_DIR}/mirror/files
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl enable panel-local-mirror.service >/dev/null 2>&1 || true
fi

# ---------- 3. 执行本地化安装器 ----------
export LOCAL_MIRROR
exec bash "$KIT_DIR/run_install.sh" "$@"
