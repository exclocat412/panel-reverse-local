#!/bin/bash
set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

error_exit() {
    echo -e "${RED}错误: $1${NC}" >&2
    exit 1
}

info() {
    echo -e "${GREEN}信息: $1${NC}"
}

if [ "$EUID" -ne 0 ]; then
    error_exit "请使用root权限运行此脚本 (sudo $0)"
fi

ARCH=$(uname -m)
info "检测到系统架构: $ARCH"

if [ "$ARCH" != "x86_64" ] && [ "$ARCH" != "aarch64" ]; then
    error_exit "不支持的系统架构: $ARCH，仅支持x86_64和aarch64"
fi

# 是否为aaPanel
isAAPanel=false
lastUrl="${LOCAL_MIRROR:-http://panel-local:18080}"
if [ -d "/www/server/panel/class_v2" ]; then
    isAAPanel=true
    lastUrl="${LOCAL_MIRROR:-http://panel-local:18080}"
fi

# 根据架构设置下载地址
case "$ARCH" in
    x86_64)
        DOWNLOAD_URL="$lastUrl/site_total/x86-64.zip?t=1798083124.7rqhU5hnlj79Eqvbxn_ZMA"
        ;;
    aarch64)
        DOWNLOAD_URL="$lastUrl/site_total/arm64.zip?t=1798083124.7rqhU5hnlj79Eqvbxn_ZMA"
        ;;
esac

INSTALL_DIR="/www/server/"

TEMP_ZIP=$(mktemp /tmp/site_total.XXXXXX.zip) || error_exit "无法创建临时文件"
info "开始下载: $DOWNLOAD_URL"
wget -O "$TEMP_ZIP" "$DOWNLOAD_URL" || {
    # 带 token 的下载可能失败：token 过期（默认 15 分钟）、跨节点 secret 不一致、
    # 或下载时的出口 IP 与签发 token 时不同（IPv4/IPv6 双栈）。
    # 这几种情况本服务都会返回 403，直接 error_exit 会让安装彻底失败。
    # 这里退回不带 token 的地址重试：官方节点本来就忽略 ?t，本服务则按
    # 「无判定上下文」下发兜底版本（legacy_version），安装仍可完成。
    FALLBACK_URL=$(echo "$DOWNLOAD_URL" | cut -d'?' -f1)
    if [ -n "$FALLBACK_URL" ] && [ "$FALLBACK_URL" != "$DOWNLOAD_URL" ]; then
        echo "带 token 的下载失败，改用无 token 地址重试（本次将安装兜底版本）"
        info "重试下载: $FALLBACK_URL"
        wget -O "$TEMP_ZIP" "$FALLBACK_URL" || {
            rm -f "$TEMP_ZIP"
            error_exit "下载文件失败"
        }
    else
        rm -f "$TEMP_ZIP"
        error_exit "下载文件失败"
    fi
}

info "正在解压文件到 $INSTALL_DIR"
unzip -q -o "$TEMP_ZIP" -d "$INSTALL_DIR" || {
    rm -f "$TEMP_ZIP"
    error_exit "解压文件失败"
}

rm -f "$TEMP_ZIP"

chmod +x "$INSTALL_DIR/site_total" || error_exit "无法设置文件权限"

INSTALL_SCRIPT="$INSTALL_DIR/site_total/scripts/install.sh"
if [ -f "$INSTALL_SCRIPT" ]; then
    info "开始执行安装脚本..."
    bash "$INSTALL_SCRIPT" || error_exit "安装脚本执行失败"
else
    error_exit "未找到安装脚本: $INSTALL_SCRIPT"
fi

mkdir -p "$INSTALL_DIR/site_total/data/total"
mkdir -p "$INSTALL_DIR/site_total/data/cache"

info "所有操作完成"
