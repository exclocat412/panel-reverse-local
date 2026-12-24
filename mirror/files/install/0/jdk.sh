#!/bin/bash
PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin:~/bin
export PATH
. /www/server/panel/install/public.sh
download_Url=$NODE_URL
Get_OS_Bit() {
  arcecho=$(uname -m)
  if [ "$arcecho" == "x86_64" ]; then
    arce="x64"
  elif [ "$arcecho" == "aarch64" ]; then
    arce="arm"
  elif [ "$arcecho" == "loongarch64" ];then
    arce="loongarch64"
  fi
}

Install_JavaJdk() {
  Get_OS_Bit
  echo /www/server/java/$version

  if [ -d "/www/server/java/$version" ]; then
    if "/www/server/java/$version/bin/java" -version >/dev/null 2>&1; then
      echo "安装java版本已存在"
      exit
    fi
    echo "检测到残留的无效安装目录，清理后重新安装"
    rm -rf "/www/server/java/$version"
  fi

  if [ ! -d "/www/server/java" ]; then
    mkdir -p /www/server/java
  fi
  cd /www/server/java

  wget -O $version.tar.gz $download_Url/src/jdk/$arce/$version.tar.gz
  if [ ! -s "$version.tar.gz" ]; then
    echo "下载jdk安装包失败"
    rm -f "$version.tar.gz"
    exit 1
  fi

  if ! tar -tzf "$version.tar.gz" >/dev/null 2>&1; then
    echo "jdk安装包损坏，请重试"
    rm -f "$version.tar.gz"
    exit 1
  fi

  if ! tar -xvf "$version.tar.gz"; then
    echo "解压jdk安装包失败"
    exit 1
  fi

  /www/server/java/$version/bin/java -version
  if [ "$?" -ne "0" ]; then
    echo "安装java失败"
    rm -rf "/www/server/java/$version"
    exit 1
  fi

  rm -f "/www/server/java/$version.tar.gz"
  echo "安装java成功"
}
uninstall_JavaJdk() {
  if [ -d "/www/server/java/$version" ]; then
    rm -rf "/www/server/java/$version"
    echo "卸载${version}成功"
    exit
  fi
}

actionType=$1
version=$2
if [ "$actionType" == 'install' ]; then
  Install_JavaJdk
elif [ "$actionType" == 'uninstall' ]; then
  uninstall_JavaJdk
fi
