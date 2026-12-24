#!/bin/sh
set -eu

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

PANEL_PATH=/www/server/panel
SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
WORKER_USER=bt-ai-browser
AGENT_DATA="$PANEL_PATH/data/agent"
WORKER_DATA=/var/lib/bt-ai-browser
WORKER_SOURCE="$SCRIPT_DIR/browser_worker.py"
WORKER_SCRIPT="$WORKER_DATA/browser_worker.py"
BROWSER_CACHE="$WORKER_DATA/ms-playwright"
WORKER_TMP=/tmp/bt-ai-browser
WORKER_VENV="$WORKER_DATA/venv"
WORKER_PYTHON="$WORKER_VENV/bin/python3"
INSTALL_MARKER="$WORKER_DATA/maker_install.pl"
INSTALL_LOCK="$AGENT_DATA/browser_worker.install.lock"
SYSTEM_PYTHON=/usr/bin/python3
PLAYWRIGHT_VERSION=1.61.0

repair_runtime_permissions() {
    worker_group=$1
    install -d -o root -g "$worker_group" -m 0750 \
        "$WORKER_DATA" "$BROWSER_CACHE"
    driver_node=$(find "$WORKER_VENV" -type f \
        -path '*/playwright/driver/node' -print -quit 2>/dev/null || true)
    install -d -o "$WORKER_USER" -g "$worker_group" -m 0700 "$WORKER_TMP"
    if [ -n "$driver_node" ]; then
        chown root:"$worker_group" "$driver_node"
        chmod 0750 "$driver_node"
    fi
}

sync_worker_script() {
    worker_group=$1
    if [ ! -f "$WORKER_SOURCE" ]; then
        echo "Browser Worker source is missing" >&2
        exit 1
    fi
    staged_script="$WORKER_DATA/.browser_worker.py.new"
    install -o root -g "$worker_group" -m 0640 \
        "$WORKER_SOURCE" "$staged_script"
    mv -f "$staged_script" "$WORKER_SCRIPT"
}

worker_import_healthy() {
    [ -x "$WORKER_PYTHON" ] || return 1
    (
        cd "$WORKER_TMP"
        runuser -u "$WORKER_USER" -- env \
            HOME="$WORKER_TMP" TMPDIR="$WORKER_TMP" \
            "$WORKER_PYTHON" -c \
            'from playwright.sync_api import sync_playwright'
    )
}

repair_worker_venv() {
    worker_group=$1
    [ -d "$WORKER_VENV" ] || return 1
    chown -R root:"$worker_group" "$WORKER_VENV"
    chmod -R g+rX,o-rwx "$WORKER_VENV"
}

if [ "$(id -u)" -ne 0 ]; then
    echo "Runtime installer must run as root" >&2
    exit 1
fi

if [ ! -x "$SYSTEM_PYTHON" ]; then
    echo "System Python is missing" >&2
    exit 1
fi
if [ ! -r /etc/os-release ]; then
    echo "Unsupported Linux: /etc/os-release is missing; Browser WebCheck stays disabled" >&2
    exit 3
fi
. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
    debian:11|debian:12|debian:13|ubuntu:22.04|ubuntu:24.04|ubuntu:26.04) ;;
    *)
        echo "Unsupported Browser Worker platform: ${ID:-unknown} ${VERSION_ID:-unknown}; Browser WebCheck stays disabled" >&2
        exit 3
        ;;
esac
case "$(uname -m)" in
    x86_64|aarch64|arm64) ;;
    *)
        echo "Unsupported Browser Worker architecture: $(uname -m); Browser WebCheck stays disabled" >&2
        exit 3
        ;;
esac
if ! "$SYSTEM_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "Browser Worker requires system Python 3.10 or newer; Browser WebCheck stays disabled" >&2
    exit 3
fi
if [ ! -f /sys/fs/cgroup/cgroup.controllers ] \
        || ! grep -qw memory /sys/fs/cgroup/cgroup.controllers \
        || ! grep -qw pids /sys/fs/cgroup/cgroup.controllers; then
    echo "Browser Worker requires cgroup v2 memory and pids controllers; Browser WebCheck stays disabled" >&2
    exit 3
fi

mkdir -p "$AGENT_DATA"
if command -v flock >/dev/null 2>&1; then
    exec 9>"$INSTALL_LOCK"
    flock -n 9 || exit 0
else
    INSTALL_LOCK_DIR="${INSTALL_LOCK}.d"
    mkdir "$INSTALL_LOCK_DIR" 2>/dev/null || exit 0
    trap 'rmdir "$INSTALL_LOCK_DIR" 2>/dev/null || true' EXIT HUP INT TERM
fi

if ! getent group "$WORKER_USER" >/dev/null 2>&1; then
    groupadd --system "$WORKER_USER"
fi
if ! getent passwd "$WORKER_USER" >/dev/null 2>&1; then
    NOLOGIN=/usr/sbin/nologin
    [ -x "$NOLOGIN" ] || NOLOGIN=/sbin/nologin
    [ -x "$NOLOGIN" ] || NOLOGIN=/bin/false
    useradd --system --gid "$WORKER_USER" --home-dir /nonexistent \
        --shell "$NOLOGIN" --no-create-home "$WORKER_USER"
fi
if [ "$(id -u "$WORKER_USER")" -eq 0 ]; then
    echo "Browser Worker account must not be root" >&2
    exit 1
fi
ACCOUNT_LINE=$(getent passwd "$WORKER_USER")
ACCOUNT_HOME=$(printf '%s\n' "$ACCOUNT_LINE" | cut -d: -f6)
ACCOUNT_SHELL=$(printf '%s\n' "$ACCOUNT_LINE" | cut -d: -f7)
case "$ACCOUNT_SHELL" in
    */nologin|*/false) ;;
    *) echo "Browser Worker account must have a non-login shell" >&2; exit 1 ;;
esac
if [ "$ACCOUNT_HOME" != /nonexistent ]; then
    echo "Browser Worker account home must be /nonexistent" >&2
    exit 1
fi
WORKER_GROUP=$(id -gn "$WORKER_USER")

if [ -f "$INSTALL_MARKER" ]; then
    repair_runtime_permissions "$WORKER_GROUP"
    sync_worker_script "$WORKER_GROUP"
    if worker_import_healthy; then
        exit 0
    fi
    # marker 仍在但专用用户无法导入时，只修复 venv 权限后复核一次。
    if repair_worker_venv "$WORKER_GROUP" && worker_import_healthy; then
        exit 0
    fi
    # venv 缺失或损坏时让旧 marker 失效，继续进入完整安装。
    rm -f "$INSTALL_MARKER"
fi

install -d -o root -g "$WORKER_GROUP" -m 0750 "$WORKER_DATA" "$BROWSER_CACHE"
sync_worker_script "$WORKER_GROUP"
# 完整安装也先恢复运行目录，避免后台 apt/pip 期间已有 Browser Worker 不可用。
repair_runtime_permissions "$WORKER_GROUP"

# Worker 不复用面板 pyenv；运行资源位于根控制的独立目录。
timeout --signal=TERM --kill-after=10s 600s apt-get update
timeout --signal=TERM --kill-after=10s 600s \
    apt-get install -y python3-venv
if [ ! -x "$WORKER_PYTHON" ]; then
    "$SYSTEM_PYTHON" -m venv "$WORKER_VENV"
fi
"$WORKER_PYTHON" -m pip install --disable-pip-version-check \
    "playwright==$PLAYWRIGHT_VERSION"
repair_runtime_permissions "$WORKER_GROUP"

# 系统依赖仍由 Playwright 维护；浏览器本体在 x86_64 上优先使用国内镜像。
# npmmirror 的 Chrome for Testing 目录不包含 Playwright 自动拼接的
# builds/cft 前缀，因此读取已安装 Playwright 自带的 browsers.json 后直取文件。
timeout --signal=TERM --kill-after=10s 900s \
    "$WORKER_PYTHON" -m playwright install-deps chromium

SHELL_BINARY=$(find "$BROWSER_CACHE" -type f -name chrome-headless-shell \
    -perm -111 -print -quit 2>/dev/null || true)
if [ -z "$SHELL_BINARY" ] && [ "$(uname -m)" = x86_64 ] \
        && command -v curl >/dev/null 2>&1 \
        && command -v unzip >/dev/null 2>&1; then
    BROWSER_META=$(
        "$WORKER_PYTHON" - <<'PY'
import json
from pathlib import Path

import playwright

manifest = Path(playwright.__file__).resolve().parent / "driver" / "package" / "browsers.json"
with manifest.open("r", encoding="utf-8") as handle:
    browsers = json.load(handle)["browsers"]
entry = next(item for item in browsers if item["name"] == "chromium-headless-shell")
print(entry["browserVersion"], entry["revision"])
PY
    )
    set -- $BROWSER_META
    if [ "$#" -eq 2 ]; then
        BROWSER_VERSION=$1
        BROWSER_REVISION=$2
        case "$BROWSER_VERSION:$BROWSER_REVISION" in
            *[!0-9.:-]*) BROWSER_VERSION="" ;;
        esac
        if [ -n "$BROWSER_VERSION" ]; then
            MIRROR_URL="https://cdn.npmmirror.com/binaries/chrome-for-testing/$BROWSER_VERSION/linux64/chrome-headless-shell-linux64.zip"
            STAGE_DIR=$(mktemp -d "$WORKER_DATA/.browser-install.XXXXXX")
            ARCHIVE="$STAGE_DIR/headless-shell.zip"
            EXTRACT_DIR="$STAGE_DIR/extract"
            TARGET_DIR="$BROWSER_CACHE/chromium_headless_shell-$BROWSER_REVISION"
            mkdir "$EXTRACT_DIR"
            if curl --fail --location --retry 3 --connect-timeout 15 \
                    --limit-rate 4M \
                    --max-time 600 --output "$ARCHIVE" "$MIRROR_URL" \
                    && unzip -tq "$ARCHIVE" >/dev/null \
                    && unzip -q "$ARCHIVE" -d "$EXTRACT_DIR" \
                    && [ -x "$EXTRACT_DIR/chrome-headless-shell-linux64/chrome-headless-shell" ]; then
                touch "$EXTRACT_DIR/INSTALLATION_COMPLETE"
                rm -rf "$TARGET_DIR"
                mv "$EXTRACT_DIR" "$TARGET_DIR"
            fi
            rm -rf "$STAGE_DIR"
        fi
    fi
fi

SHELL_BINARY=$(find "$BROWSER_CACHE" -type f -name chrome-headless-shell \
    -perm -111 -print -quit 2>/dev/null || true)
if [ -z "$SHELL_BINARY" ]; then
    PLAYWRIGHT_BROWSERS_PATH="$BROWSER_CACHE" \
        NODE_OPTIONS=--dns-result-order=ipv4first \
        timeout --signal=TERM --kill-after=10s 900s \
        "$WORKER_PYTHON" -m playwright install --only-shell chromium
fi

# 依赖只存在于 venv 与浏览器缓存；不得递归改写 WORKER_DATA，
# 否则并发 WebCheck 的 tmp 会短暂失去专用用户写权限。
chown -R root:"$WORKER_GROUP" "$WORKER_VENV" "$BROWSER_CACHE"
chmod -R g+rX,o-rwx "$WORKER_VENV" "$BROWSER_CACHE"
install -d -o "$WORKER_USER" -g "$WORKER_GROUP" -m 0700 "$WORKER_TMP"

INSTALLED_VERSION=$("$WORKER_PYTHON" -c \
    'from importlib.metadata import version; print(version("playwright"))')
if [ "$INSTALLED_VERSION" != "$PLAYWRIGHT_VERSION" ]; then
    echo "Playwright version mismatch: expected $PLAYWRIGHT_VERSION, got $INSTALLED_VERSION" >&2
    exit 1
fi

runuser -u "$WORKER_USER" -- env \
    HOME="$WORKER_TMP" TMPDIR="$WORKER_TMP" \
    PLAYWRIGHT_BROWSERS_PATH="$BROWSER_CACHE" \
    "$WORKER_PYTHON" -c \
    'from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True, chromium_sandbox=True); page=b.new_page(); page.set_content("<title>bt-ai-browser-ready</title>"); assert page.title() == "bt-ai-browser-ready"; b.close(); p.stop()'

install -o root -g "$WORKER_GROUP" -m 0640 /dev/null "$INSTALL_MARKER"

echo "Browser Worker dependency installation completed; browser_webcheck remains unchanged."
