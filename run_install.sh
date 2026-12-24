#!/bin/bash
# run_install.sh — 在目标 Linux 上一键启动本地镜像服务并运行本地化安装器（无授权校验）
# 用法: sudo bash run_install.sh -y
set -u
DIR=$(cd "$(dirname "$0")" && pwd)
export LOCAL_MIRROR="${LOCAL_MIRROR:-http://panel-local:18080}"

if [ "$(id -u)" != "0" ]; then
    echo "请用 root 运行: sudo bash $0 $*" >&2
    exit 1
fi

up() { curl -fsS -m 2 "$LOCAL_MIRROR/__status" 2>/dev/null | grep -q '"ok": true'; }
grep -qE '[[:space:]]panel-local([[:space:]]|$)' /etc/hosts 2>/dev/null || echo '127.0.0.1 panel-local' >> /etc/hosts 2>/dev/null || true

if ! up; then
    case "$LOCAL_MIRROR" in
        http://127.0.0.1:*|http://localhost:*)
            PORT="${LOCAL_MIRROR##*:}"; PORT="${PORT%%/*}"
            echo "[run_install] 启动本地服务..."
            nohup python3 "$DIR/local/server.py" --port "$PORT" --root "$DIR/mirror/files" \
                >/tmp/panel_local_mirror.log 2>&1 &
            echo $! >/tmp/panel_local_mirror.pid
            for _ in 1 2 3 4 5 6 7 8; do sleep 0.5; up && break; done
            ;;
    esac
fi

if ! up; then
    echo "[run_install] 无法连接本地服务" >&2
    echo "              查看 /tmp/panel_local_mirror.log 或手动运行 python3 $DIR/local/server.py" >&2
    exit 1
fi

# 只有显式 --offline 才让 server 全离线；默认在线缓存首次缺失的 BT 资源
exec bash "$DIR/patched/install_panel.local.sh" "$@"
