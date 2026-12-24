#!/bin/bash
PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin:~/bin
export PATH
LANG=en_US.UTF-8

public_file=/www/server/panel/install/public.sh
publicFileMd5=$(md5sum ${public_file} 2>/dev/null | awk '{print $1}')
md5check="484c945780dc4a802cff267f3fb15a66"
if [ "${publicFileMd5}" != "${md5check}" ]; then
    wget -O Tpublic.sh https://download.bt.cn/install/public.sh -T 20
    publicFileMd5=$(md5sum Tpublic.sh 2>/dev/null | awk '{print $1}')
    if [ "${publicFileMd5}" == "${md5check}" ]; then
        \cp -rpa Tpublic.sh $public_file
    fi
    rm -f Tpublic.sh
fi
. $public_file
download_Url=$NODE_URL
if [ -z "${cpuCore}" ]; then
    cpuCore="1"
fi

tengine_31='3.1.0'
tengine_32='3.2.1'
nginx_108='1.8.1'
nginx_112='1.12.2'
nginx_114='1.14.2'
nginx_115='1.15.10'
nginx_116='1.16.1'
nginx_117='1.17.10'
nginx_118='1.18.0'
nginx_119='1.19.8'
nginx_120='1.20.2'
nginx_121='1.21.4'
nginx_122='1.22.1'
nginx_123='1.23.4'
nginx_124='1.24.0'
nginx_125='1.25.5'
nginx_126='1.26.3'
nginx_127='1.27.4'
nginx_128='1.28.3'
nginx_129='1.29.8'
nginx_130='1.30.9'
nginx_131='1.31.11'
openresty='1.25.3.2'
openresty127='1.27.1.2'
openresty129='1.29.2.5'
openresty131='1.31.9.1'
Root_Path=$(cat /var/bt_setupPath.conf)
Setup_Path=$Root_Path/server/nginx
run_path="/root"
Is_64bit=$(getconf LONG_BIT)
loongarch64Check=$(uname -a | grep loongarch64)
ARM_CHECK=$(uname -a | grep -E 'aarch64|arm|ARM')
actionType=$1
version=$2
if [ "${version}" == "1.24" ];then
    ARM_CHECK=""
    JEM_CHECK="disable"
fi
LUAJIT_VER="2.0.4"
LUAJIT_INC_PATH="luajit-2.0"

if [ "${ARM_CHECK}" ]; then
    LUAJIT_VER="2.1.0-beta3"
    LUAJIT_INC_PATH="luajit-2.1"
fi
case "$(uname -m)" in
	x86_64|amd64)   ARCH_DIR="x86"   ;;
	aarch64|arm64)  ARCH_DIR="arm"   ;;
	loongarch64)    ARCH_DIR="loong" ;;
	*)             echo "暂不支持该架构"; exit 1 ;;
esac
Get_Sys_Version(){
	if [ -f "/etc/os-release" ];then
		. /etc/os-release
		OS_V=${VERSION_ID%%.*}
		if [ "${ID}" == "debian" ] && [[ "${OS_V}" =~ ^(10|11|12|13)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "loongnix-server" ] && [[ "${OS_V}" =~ ^(23)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "kylin" ] && [[ "${OS_V}" =~ ^(V10|V11)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "uos" ] && [[ "${OS_V}" =~ ^(25)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "ubuntu" ] && [[ "${OS_V}" =~ ^(18|20|22|24|26)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "centos" ] && [[ "${OS_V}" =~ ^(7|8|9|10)$ ]];then
			OS_NAME="el"
		elif [ "${ID}" == "opencloudos" ] && [[ "${OS_V}" =~ ^(9)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "alinux" ] && [[ "${OS_V}" =~ ^(3|4)$ ]];then
		    OS_NAME=${ID}
		elif [ "${ID}" == "anolis" ] && [[ "${OS_V}" =~ ^(8)$ ]];then
		    OS_NAME=${ID}
		elif [ "${ID}" == "ol" ] && [[ "${OS_V}" =~ ^(9)$ ]];then
		 	OS_NAME=${ID}
		elif [ "${ID}" == "hce" ] && [[ "${OS_V}" =~ ^(2)$ ]];then
		    OS_NAME=${ID}
		elif [ "${ID}" == "tencentos" ] && [[ "${OS_V}" =~ ^(3|4)$ ]];then
		    OS_NAME=${ID}
 		elif { [ "${ID}" == "almalinux" ] || [ "${ID}" == "centos" ] || [ "${ID}" == "rocky" ]; } && [[ "${OS_V}" =~ ^(8|9|10)$ ]]; then
		    OS_NAME="el"
		fi
	fi
	if [ -z "${OS_NAME}" ] || [ -z "${OS_V}" ];then
		echo "==============================================================="
		echo "错误: 无法识别当前系统，OS_NAME / OS_V 为空"
		echo "ID=${ID}  VERSION_ID=${VERSION_ID}  OS_V=${OS_V}  可尝试编译安装"
		echo "==============================================================="
		exit 1
	fi
}
PHP_VERSIONS="52 53 54 55 56 70 71 72 73 74 75 80 81 82 83 84 85 86"
Is_Lua_Version() { case "${1:-${version}}" in 1.23|1.24|-Tengine*|1.25|1.26|1.27|1.28|1.29|1.30|1.31) return 0;; *) return 1;; esac; }
Is_LuaJIT21_Version() { case "${1:-${version}}" in 1.23|1.24|-Tengine*|1.25|1.26|1.27|1.28|1.29|1.30|1.31|openresty127|openresty129|openresty131) return 0;; *) return 1;; esac; }
Is_HTTP3_Version() { case "${1:-${version}}" in 1.25|1.26|1.27|1.28|1.29|1.30|1.31|openresty127|openresty129|openresty131) return 0;; *) return 1;; esac; }
Is_HTTP2_Fastcgi_Version() { case "${1:-${version}}" in 1.25|1.26|1.27|1.28|1.29|1.30|1.31) return 0;; *) return 1;; esac; }
Is_OpenResty_Version() { case "${1:-${version}}" in openresty|openresty127|openresty129|openresty131) return 0;; *) return 1;; esac; }
Get_Nginx_Version(){
    case "${version}" in
        '1.10')
            nginxVersion=${nginx_112}
            ;;
        '1.12')
            nginxVersion=${nginx_112}
            ;;
        '1.14')
            nginxVersion=${nginx_114}
            ;;
        '1.15')
            nginxVersion=${nginx_115}
            ;;
        '1.16')
            nginxVersion=${nginx_116}
            ;;
        '1.17')
            nginxVersion=${nginx_117}
            ;;
        '1.18')
            nginxVersion=${nginx_118}
            ;;
        '1.18.gmssl')
            nginxVersion=${nginx_118}
            GMSSL="True"
            ;;
        '1.19')
            nginxVersion=${nginx_119}
            ;;
        '1.20')
            nginxVersion=${nginx_120}
            ;;
        '1.21')
            nginxVersion=${nginx_121}
            ;;
        '1.22')
            nginxVersion=${nginx_122}
            ;;
        '1.23')
            nginxVersion=${nginx_123}
            ;;
        '1.24')
            nginxVersion=${nginx_124}
            ;;
        '1.25')
            nginxVersion=${nginx_125}
            ;;
        '1.26')
            nginxVersion=${nginx_126}
            ;;
        '1.27')
            nginxVersion=${nginx_127}
            ;;
        '1.28')
            nginxVersion=${nginx_128}
            ;;
        '1.29')
            nginxVersion=${nginx_129}
            ;;
        '1.30')
            nginxVersion=${nginx_130}
            ;;
        '1.31')
            nginxVersion=${nginx_131}
            ;;
        '1.8')
            nginxVersion=${nginx_108}
            ;;
        'openresty')
            nginxVersion=${openresty}
            ;;  
        'openresty127')
            nginxVersion=${openresty127}
            ;;
        'openresty129')
            nginxVersion=${openresty129}
            ;;  
        'openresty131')
            nginxVersion=${openresty131}
            ;;
        -Tengine3.1)
            nginxVersion=${tengine_31}
            ;;
        -Tengine3.2)
            nginxVersion=${tengine_32}
            ;;
        -Tengine*)
            nginxVersion=${tengine_31}
            ;;              
        *)
            echo "ERROR: nginx version $version not supported."
            exit 1
            ;;
    esac    
}
limit_check(){
    return 0
}
Ready_Check(){
    WWW_DISK_SPACE=$(df |grep /www|awk '{print $4}')
    ROOT_DISK_SPACE=$(df |grep /$|awk '{print $4}')
 
   if [ "${ROOT_DISK_SPACE}" -le 112000 ];then
	df -h
        echo -e "系统盘剩余空间不足100M 无法继续安装！"
        echo -e "请尝试清理磁盘空间后再重新进行安装"
        exit 1
    fi
    if [ "${WWW_DISK_SPACE}" ] && [ "${WWW_DISK_SPACE}" -le 112000 ] ;then
        echo -e "/www盘剩余空间不足100M 无法继续安装！"
        echo -e "请尝试清理磁盘空间后再重新进行安装"
        exit 1
    fi

    SYS_BIN=(wget tar xz unzip)
    for RUN_BIN in ${SYS_BIN[@]};
    do
        which ${RUN_BIN} > /dev/null 2>&1
        if [ $? -ne 0 ];then
            if [ "${PM}" == "yum" ];then
                yum reinstall ${RUN_BIN} -y
            elif [ "${PM}" == "apt-get" ];then
                apt-get reinstall ${RUN_BIN} -y
            fi
            which ${RUN_BIN} > /dev/null 2>&1
            if [ $? -ne 0 ];then
                echo -e "检测到系统组件${RUN_BIN}不存在，无法继续安装"
                echo -e "请截图以上报错信息发帖至论坛www.bt.cn/bbs求助"
                exit 1
            fi
        fi
    done
}
System_Lib(){
	if [ "${PM}" == "yum" ] || [ "${PM}" == "dnf" ]; then
		Pack="gcc gcc-c++ make curl libcurl-devel ncurses-devel libevent-devel readline-devel libuuid-devel gd gd-devel libxml2-devel libxslt-devel zlib-devel perl perl-IPC-Cmd perl-Time-Piece"
		OptPack="autoconf automake libtermcap-devel perl-libs perl-FindBin"
		GroupPack="Development Tools"
		${PM} reinstall gd gd-devel -y >> /tmp/pack_i.pl 2>&1
		ls /usr/include/gd.h /usr/lib64/libgd.so.3 2>&1 | tee /tmp/gd_i.pl
		wget -O fix_install.sh $download_Url/tools/fix_install.sh
		nohup bash fix_install.sh > /www/server/panel/install/fix.log 2>&1 &
	elif [ "${PM}" == "apt-get" ]; then
		apt-get update
		LIBCURL_VER=$(dpkg -l | grep libx11-6 | awk '{print $3}')
		if [ "${LIBCURL_VER}" == "2:1.6.9-2ubuntu1.3" ]; then
			apt remove libx11* -y
			apt install build-essential libx11-6 libx11-dev libx11-data -y
		fi
		Pack="build-essential gcc g++ libgd3 libgd-dev libevent-dev libncurses-dev libreadline-dev uuid-dev libxml2-dev libxslt1-dev zlib1g-dev libcrypt-dev libperl-dev perl"
		OptPack="libncurses5-dev"
        GroupPack=""
	fi

	[ -n "${GroupPack}" ] && ${PM} groupinstall "${GroupPack}" -y
    
	for _p in ${OptPack} ${Pack}; do
		${PM} install ${_p} -y >/dev/null 2>&1
	done

    if ! perl -MFindBin -e 1 >/dev/null 2>&1; then
		if [ "${PM}" == "apt-get" ]; then
			apt-get install -y perl-modules 2>/dev/null
		else
			${PM} install -y perl perl-FindBin 2>/dev/null
		fi
		perl -MFindBin -e 1 >/dev/null 2>&1
	fi
}
Set_Init(){
    if Is_Lua_Version; then
        _init_file=124nginx.init
    else
        _init_file=nginx.init
    fi
    wget -O /etc/init.d/nginx.tmp ${download_Url}/init/${_init_file} -T 20
    if [ -s /etc/init.d/nginx.tmp ];then
        chmod +x /etc/init.d/nginx.tmp
        mv -f /etc/init.d/nginx.tmp /etc/init.d/nginx
    else
        rm -f /etc/init.d/nginx.tmp
    fi
    chmod +x /etc/init.d/nginx
}
bt_kill_nginx(){
	for _bt_x in $(pgrep -x nginx 2>/dev/null); do
		_bt_e=$(readlink /proc/$_bt_x/exe 2>/dev/null)
		_bt_e=${_bt_e% (deleted)}
		case "$_bt_e" in
			*/server/nginx/sbin/nginx|*/server/nginx/nginx/sbin/nginx)
				kill -9 "$_bt_x" 2>/dev/null
				;;
		esac
	done
	return 0
}
Service_Add(){
	if [ -n "${LOONGARCH_CHECK}" ] && [ -f /etc/init.d/nginx ] && ! grep -q "grep -q lua_nginx_module" /etc/init.d/nginx;then
		awk '
		/if \[ -z "\$\{LUA_CHECK\}" \];then/ {
			print "\tif [ -z \"${LUA_CHECK}\" ] && /www/server/nginx/sbin/nginx -V 2>&1 | grep -q lua_nginx_module;then"
			next
		}
		{ print }
		' /etc/init.d/nginx > /tmp/nginx.init.tmp && cat /tmp/nginx.init.tmp > /etc/init.d/nginx
		rm -f /tmp/nginx.init.tmp
		chmod +x /etc/init.d/nginx
		echo "提示：已为 init.d/nginx 增加 lua 模块存在性判断"
	fi
	rm -f /www/server/nginx/sys_install.pl
	if [ -d /run/systemd/system ];then
		if wget -O /etc/systemd/system/nginx.service ${download_Url}/init/systemd/nginx.service -T 20 && [ -s /etc/systemd/system/nginx.service ];then
			chmod 644 /etc/systemd/system/nginx.service
			if [ -f /usr/lib/systemd/system/nginx.service ] && grep -q "/www/server/nginx" /usr/lib/systemd/system/nginx.service; then
				rm -f /usr/lib/systemd/system/nginx.service
			fi
			systemctl daemon-reload
			systemctl reset-failed nginx >/dev/null 2>&1
			systemctl enable nginx
			systemctl restart nginx
			return 0
		fi
		rm -f /etc/systemd/system/nginx.service
	fi
	if [ -f "/usr/bin/yum" ];then
		chkconfig --add nginx
		chkconfig --level 2345 nginx on
	elif [ -f "/usr/bin/apt" ]; then
		update-rc.d nginx defaults
	fi
	/etc/init.d/nginx start 2>/dev/null
}
Service_Del(){
	if [ -d /run/systemd/system ];then
		if grep -qs "/www/server/nginx" /etc/systemd/system/nginx.service /usr/lib/systemd/system/nginx.service;then
			systemctl disable nginx 2>/dev/null
			systemctl stop nginx 2>/dev/null
		fi
		if [ -f /etc/systemd/system/nginx.service ] && grep -q "/www/server/nginx" /etc/systemd/system/nginx.service; then
			rm -f /etc/systemd/system/nginx.service
		fi
		if [ -f /usr/lib/systemd/system/nginx.service ] && grep -q "/www/server/nginx" /usr/lib/systemd/system/nginx.service; then
			rm -f /usr/lib/systemd/system/nginx.service
		fi
		systemctl daemon-reload 2>/dev/null
	else
		if [ -f "/usr/bin/yum" ];then
			chkconfig --level 2345 nginx off
		elif [ -f "/usr/bin/apt" ]; then
			update-rc.d nginx remove
		fi
	fi
}
Set_Time(){
    BASH_DATE=$(stat nginx.sh | grep Modify | awk '{print $2}' | tr -d '-')
    SYS_DATE=$(date +%Y%m%d)
    [ "${SYS_DATE}" -lt "${BASH_DATE}" ] && date -s "$(curl https://www.bt.cn//api/index/get_date)"
}
Install_Jemalloc(){
    if [ ! -f '/usr/local/lib/libjemalloc.so' ]; then
        wget -O ${OS_NAME}-${OS_V}-jemalloc-5.0.1.tar.gz ${download_Url}/soft/lib/jemalloc/${ARCH_DIR}/${OS_NAME}-${OS_V}-jemalloc-5.0.1.tar.gz
        tar -xvf ${OS_NAME}-${OS_V}-jemalloc-5.0.1.tar.gz
        cd jemalloc-5.0.1
        make install
        ldconfig
        cd ..
        rm -rf jemalloc*
        rm -f ${OS_NAME}-${OS_V}-jemalloc-5.0.1.tar.gz
    fi
}
Install_LuaJIT2(){
    LUAJIT_INC_PATH="luajit-2.1"
    wget -O ${OS_NAME}-${OS_V}-luajit2.tar.gz ${download_Url}/soft/lib/luajit2/${ARCH_DIR}/${OS_NAME}-${OS_V}-luajit2.tar.gz
    tar -xvf ${OS_NAME}-${OS_V}-luajit2.tar.gz
    cd luajit2-2.1-20230410
    make install
    cd .. 
    ln -sf /usr/local/lib/libluajit-5.1.so.2 /usr/local/lib64/libluajit-5.1.so.2
    LD_SO_CHECK=$(cat /etc/ld.so.conf|grep /usr/local/lib)
    if [ -z "${LD_SO_CHECK}" ];then
         echo "/usr/local/lib" >>/etc/ld.so.conf
    fi
    ldconfig
    rm -rf luajit2-2.1-20230410
    rm -f ${OS_NAME}-${OS_V}-luajit2.tar.gz
}
Install_LuaJIT(){
    if Is_Lua_Version; then
        Install_LuaJIT2
        return
    fi
    OEPN_LUAJIT=$(cat /usr/local/include/luajit-2.1/luajit.h|grep 2022)
    if [ ! -f '/usr/local/lib/libluajit-5.1.so' ] || [ ! -f "/usr/local/include/${LUAJIT_INC_PATH}/luajit.h" ] || [ "${OEPN_LUAJIT}" ]; then
        wget -O ${OS_NAME}-${OS_V}-luajit.tar.gz ${download_Url}/soft/lib/luajit/${ARCH_DIR}/${OS_NAME}-${OS_V}-luajit.tar.gz
        tar -xvf ${OS_NAME}-${OS_V}-luajit.tar.gz
        cd LuaJIT-2.0.4
        make install
        cd ..
        rm -rf LuaJIT-2.0.4
        rm -f ${OS_NAME}-${OS_V}-luajit.tar.gz
        export LUAJIT_LIB=/usr/local/lib
        export LUAJIT_INC=/usr/local/include/${LUAJIT_INC_PATH}/
        ln -sf /usr/local/lib/libluajit-5.1.so.2 /usr/local/lib64/libluajit-5.1.so.2
        LD_SO_CHECK=$(cat /etc/ld.so.conf|grep /usr/local/lib)
        if [ -z "${LD_SO_CHECK}" ];then
             echo "/usr/local/lib" >>/etc/ld.so.conf
        fi
        ldconfig
    fi
}
Install_cjson(){
    if [ ! -f /usr/local/lib/lua/5.1/cjson.so ]; then
        wget -O lua-cjson-2.1.0.tar.gz $download_Url/install/src/lua-cjson-2.1.0.tar.gz -T 20
        tar xvf lua-cjson-2.1.0.tar.gz
        rm -f lua-cjson-2.1.0.tar.gz
        cd lua-cjson-2.1.0
        make
        make install
        cd ..
        rm -rf lua-cjson-2.1.0
    fi
}
Install_Nginx(){
	Run_User="www"
    wwwUser=$(cat /etc/passwd | grep www)
    if [ "${wwwUser}" == "" ]; then
        groupadd ${Run_User}
        useradd -s /sbin/nologin -g ${Run_User} ${Run_User}
    fi

    cd /www/server
    rm -f nginx.tar.gz
    wget -O ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz ${download_Url}/soft/nginx/${ARCH_DIR}/${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz
    wget -O ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum ${download_Url}/soft/nginx/${ARCH_DIR}/${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum

    if [ -f "${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum" ] && [ -f "/usr/bin/sha256sum" ];then
        sha256sum -c ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum
        if [ "$?" -ne 0 ];then
            wget -O ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz ${download_Url}/soft/nginx/${ARCH_DIR}/${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz
            sha256sum -c ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum
            if [ "$?" -ne 0 ];then
                wget -O nginx.sh ${download_Url}/install/0/nginx.sh && sh nginx.sh install $version
                exit 0
            fi
        fi
    fi
    rm -f ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz.256sum
    mv ${OS_NAME}-${OS_V}-nginx-$nginxVersion.tar.gz nginx.tar.gz
    tar -xvf nginx.tar.gz
    if [ "$?" -ne 0 ];then
        wget -O nginx.sh ${download_Url}/install/0/nginx.sh && sh nginx.sh install $version
        exit 0
    fi
    rm -f nginx.tar.gz
    /www/server/nginx/sbin/nginx -V > /dev/null  2>&1
    if [ "$?" -ne 0 ];then
        wget -O nginx.sh ${download_Url}/install/0/nginx.sh && sh nginx.sh install $version
        exit 0
    fi

    \cp -rpa ${Setup_Path}/sbin/nginx /www/backup/nginxBak
	chmod -x /www/backup/nginxBak
	md5sum ${Setup_Path}/sbin/nginx > /www/server/panel/data/nginx_md5.pl
	ln -sf ${Setup_Path}/sbin/nginx /usr/bin/nginx
    rm -f ${Setup_Path}/conf/nginx.conf

    cd ${Setup_Path}
    rm -f src.tar.gz
}
Set_FnOS_Conf(){
    FNOS_CHECK=$(grep fnOS /etc/issue)
    if [ "${FNOS_CHECK}" ];then
        re_match1=$(grep listen /usr/trim/nginx/conf/nginx.conf|grep "0.0.0.0:80 ")
        re_match2=$(grep listen /usr/trim/nginx/conf/nginx.conf|grep "443 ssl default")
        sed -i "s/${re_match1}/#${re_match1}/g" /usr/trim/nginx/conf/nginx.conf
        sed -i "s/${re_match2}/#${re_match2}/g" /usr/trim/nginx/conf/nginx.conf
        sed -i "s/listen          \[::\]:80 ipv6only=on/#listen          [::]:80 ipv6only=on/g" /usr/trim/nginx/conf/nginx.conf
        sed -i "s/listen          \[::\]:443 ssl ipv6only/#listen          [::]:443 ssl ipv6only/g" /usr/trim/nginx/conf/nginx.conf
        systemctl stop trim_nginx
        wget -O /www/server/panel/vhost/nginx/0.default.conf ${download_Url}/install/conf/fnos-0.default.conf
        systemctl start trim_nginx
    fi
}

Init_Nginx_Conf(){
    mkdir -p "${Root_Path}/wwwroot/default" "${Root_Path}/wwwlogs" /usr/local/nginx/logs
    mkdir -p "${Setup_Path}/conf/vhost" "${Setup_Path}/conf/rewrite"
    mkdir -p /www/wwwlogs/load_balancing/tcp /www/server/panel/vhost/nginx/tcp

    wget -O ${Setup_Path}/conf/nginx.conf ${download_Url}/conf/nginx1.conf -T20
    if [ -n "${LOONGARCH_CHECK}" ];then
        sed -i '/^[[:space:]]*lua_[a-z_]*[[:space:]]/d' ${Setup_Path}/conf/nginx.conf
        echo "提示：预编译包不含 lua 模块，已移除配置模板中的 lua_* 指令"
    fi
    wget -O ${Setup_Path}/conf/pathinfo.conf ${download_Url}/conf/pathinfo.conf -T20
    wget -O ${Setup_Path}/conf/enable-php.conf ${download_Url}/conf/enable-php.conf -T20
    wget -O ${Setup_Path}/html/index.html ${download_Url}/error/index.html -T 20

    chmod 755 /www/server/nginx/ /www/server/nginx/html/ /www/wwwroot/
    chmod 644 /www/server/nginx/html/*

    sed -i "s#include vhost/\*.conf;#include /www/server/panel/vhost/nginx/\*.conf;#" ${Setup_Path}/conf/nginx.conf
    sed -i "s#/www/wwwroot/default#/www/server/phpmyadmin#" ${Setup_Path}/conf/nginx.conf
    sed -i "s/#limit_conn_zone.*/limit_conn_zone \$binary_remote_addr zone=perip:10m;\n\tlimit_conn_zone \$server_name zone=perserver:10m;/" ${Setup_Path}/conf/nginx.conf
    sed -i "s/mime.types;/mime.types;\n\t\tinclude proxy.conf;\n/" ${Setup_Path}/conf/nginx.conf
    sed -i "s/mime.types;/mime.types;\n\t\t#include luawaf.conf;\n/" ${Setup_Path}/conf/nginx.conf
}

Generate_Php_Fpm_Configs() {
    local phpV
    cat >${Root_Path}/server/panel/vhost/nginx/phpfpm_status.conf <<EOF
server {
    listen 80;
    server_name 127.0.0.1;
    allow 127.0.0.1;
    location /nginx_status {
        stub_status on;
        access_log off;
    }
EOF
    echo "" >"${Setup_Path}/conf/enable-php-00.conf"
    for phpV in ${PHP_VERSIONS}; do
        cat >${Setup_Path}/conf/enable-php-${phpV}.conf <<EOF
    location ~ [^/]\.php(/|$)
    {
        try_files \$uri =404;
        fastcgi_pass  unix:/tmp/php-cgi-${phpV}.sock;
        fastcgi_index index.php;
        include fastcgi.conf;
        include pathinfo.conf;
    }
EOF
        cat >>${Root_Path}/server/panel/vhost/nginx/phpfpm_status.conf <<EOF
    location /phpfpm_${phpV}_status {
        fastcgi_pass unix:/tmp/php-cgi-${phpV}.sock;
        include fastcgi_params;
        fastcgi_param SCRIPT_FILENAME \$fastcgi_script_name;
    }
EOF
    done
    echo \} >>${Root_Path}/server/panel/vhost/nginx/phpfpm_status.conf
}

Set_Php_Conf(){
    local phpVer PHPVersion=""
    local fastcgi="${Setup_Path}/conf/fastcgi.conf"
    Generate_Php_Fpm_Configs

    # PHP_VERSIONS 按升序排列，取最后一个已安装版本。
    for phpVer in ${PHP_VERSIONS}; do
        if [ -d "/www/server/php/${phpVer}/bin" ]; then
            PHPVersion=${phpVer}
        fi
    done

    if [ -n "$PHPVersion" ]; then
        \cp -a "${Setup_Path}/conf/enable-php-${PHPVersion}.conf" "${Setup_Path}/conf/enable-php.conf"
    elif [ -f "${Setup_Path}/conf/enable-php.conf" ]; then
        sed -i '/pathinfo/d' "${Setup_Path}/conf/enable-php.conf"
    else
        touch "${Setup_Path}/conf/enable-php.conf"
    fi

    if Is_HTTP2_Fastcgi_Version && ! grep -q 'HTTP_HOST' "$fastcgi"; then
        echo 'fastcgi_param  HTTP_HOST          $http_host;' >> "$fastcgi"
    fi
}

Set_Proxy_Conf(){
    cat >${Setup_Path}/conf/proxy.conf <<EOF
proxy_temp_path ${Setup_Path}/proxy_temp_dir;
proxy_cache_path ${Setup_Path}/proxy_cache_dir levels=1:2 keys_zone=cache_one:20m inactive=1d max_size=5g;
client_body_buffer_size 512k;
proxy_connect_timeout 60;
proxy_read_timeout 60;
proxy_send_timeout 60;
proxy_buffer_size 32k;
proxy_buffers 4 64k;
proxy_busy_buffers_size 128k;
proxy_temp_file_write_size 128k;
proxy_next_upstream error timeout invalid_header http_500 http_503 http_404;
proxy_cache cache_one;
EOF
}

Set_Waf_Conf(){
    cat >${Setup_Path}/conf/luawaf.conf <<EOF
lua_shared_dict limit 10m;
lua_package_path "/www/server/nginx/waf/?.lua";
init_by_lua_file  /www/server/nginx/waf/init.lua;
access_by_lua_file /www/server/nginx/waf/waf.lua;
EOF

    [ -n "${LOONGARCH_CHECK}" ] && : > ${Setup_Path}/conf/luawaf.conf

    cat >${Root_Path}/server/panel/vhost/nginx/waf2monitor_data.conf <<EOF
map \$http_host \$waf2monitor_blocked {
    default  "";
}
map \$remote_addr \$waf_ip_remote_addr {
    default  "";
}
map \$http_host \$waf_status_infos {
    default  "";
}
EOF

    mkdir -p /www/wwwlogs/waf
    chown www:www /www/wwwlogs/waf
    chmod 744 /www/wwwlogs/waf
    if [ -d "${Setup_Path}/waf/wafconf" ] && [ ! -e /www/server/panel/vhost/wafconf ]; then
        mv "${Setup_Path}/waf/wafconf" /www/server/panel/vhost/wafconf
    fi
}

Set_English_Conf(){
    local phpV
    local AA_PANEL_CHECK
    AA_PANEL_CHECK=$(grep "English" /www/server/panel/config/config.json)
    if [ "${AA_PANEL_CHECK}" ]; then
        wget -O /www/server/nginx/html/index.html ${download_Url}/error/index_en_nginx.html -T 20
        chmod 644 /www/server/nginx/html/index.html
        wget -O /www/server/panel/vhost/nginx/0.default.conf ${download_Url}/conf/nginx/en.0.default.conf
        for phpV in ${PHP_VERSIONS}; do
            wget -O ${Setup_Path}/conf/enable-php-${phpV}-wpfastcgi.conf ${download_Url}/install/wordpress_conf/nginx/enable-php-${phpV}-wpfastcgi.conf
        done
    fi
}

Set_HTTP3_Conf(){
    local modules
    modules=$("${Setup_Path}/sbin/nginx" -V 2>&1) || return 1
    if [[ "$modules" != *http_v3* ]] && grep -qs quic /www/server/panel/vhost/nginx/*.conf; then
        sed -i '/listen 443 quic/d; /quic=/d; /http2 on/d' /www/server/panel/vhost/nginx/*.conf
    fi
}

Set_Lua_Conf(){
    Is_Lua_Version || return 0
    [ -z "${LOONGARCH_CHECK}${loongarch64Check}" ] || return 0
    if [ -d "/www/server/btwaf" ];then
        rm -rf /www/server/btwaf/ngx
        rm -rf /www/server/btwaf/resty
        \cp -rpa /www/server/nginx/lib/lua/* /www/server/btwaf
    elif [ -d "/www/server/free_waf" ];then
        rm -rf /www/server/free_waf/ngx
        rm -rf /www/server/free_waf/resty
        \cp -rpa /www/server/nginx/lib/lua/* /www/server/free_waf
    else
        sed -i "/lua_package_path/d" /www/server/nginx/conf/nginx.conf
        sed -i '/include proxy\.conf;/a \        lua_package_path "/www/server/nginx/lib/lua/?.lua;;";' /www/server/nginx/conf/nginx.conf
    fi
    if [ "${ARM_CHECK}" ]; then
        sed -i '/lua_package_path/s|^|#|' /www/server/nginx/conf/nginx.conf
    fi
}

Set_Conf(){
    Init_Nginx_Conf
    Set_Php_Conf
    Set_Proxy_Conf
    Set_Waf_Conf
    Set_English_Conf
    Set_HTTP3_Conf
    Set_Lua_Conf
    Set_FnOS_Conf
}

Set_Version(){
    if [[ "${version}" == -Tengine* ]]; then
        echo "-Tengine${nginxVersion}" >${Setup_Path}/version.pl
        echo "-Tengine${nginxVersion}" >${Setup_Path}/version_check.pl
    elif [ "${version}" == "openresty" ]; then
        echo "openresty" >${Setup_Path}/version.pl
        echo "openresty-${openresty}" >${Setup_Path}/version_check.pl
    else
        echo "${nginxVersion}" >${Setup_Path}/version.pl
    fi

    if [ "${GMSSL}" ]; then
        echo "1.18国密版" >${Setup_Path}/version_check.pl
    fi
}
Backup_Nginx_Conf(){
    [ -d "${Setup_Path}/conf" ] || return 0
    local dir=/www/backup/nginx_conf_bak backup old
    backup="$dir/$(date +%Y%m%d%H%M%S)_$$"
    mkdir -p "$backup" && \cp -a "${Setup_Path}/conf/." "$backup/" || return 1
    ls -1 "$dir" | grep -E '^[0-9]{14}(_[0-9]+)?$' | sort -r | tail -n +6 | while read -r old; do
        rm -rf "$dir/$old"
    done
}
Uninstall_Nginx(){
    Backup_Nginx_Conf || { echo "nginx 配置备份失败，已中止卸载" >&2; exit 1; }
    Service_Del
    if [ -f "/etc/init.d/nginx" ]; then
        /etc/init.d/nginx stop
        rm -f /etc/init.d/nginx
    fi
    [ -f "${Setup_Path}/rpm.pl" ] && yum remove bt-$(cat ${Setup_Path}/rpm.pl) -y
    [ -f "${Setup_Path}/deb.pl" ] && apt-get remove bt-$(cat ${Setup_Path}/deb.pl) -y
    bt_kill_nginx
    rm -rf ${Setup_Path}
    [ "$(readlink /usr/bin/nginx 2>/dev/null)" == "${Setup_Path}/sbin/nginx" ] && rm -f /usr/bin/nginx
    rm -rf /www/server/btwaf/ngx
    rm -rf /www/server/btwaf/resty
    rm -rf /www/server/btwaf/librestysignal.so
    rm -rf /www/server/btwaf/rds
    rm -rf /www/server/btwaf/redis
    rm -rf /www/server/btwaf/tablepool.lua
}
if [ "${actionType}" == "uninstall" ]; then
    Uninstall_Nginx
fi
if [ "${actionType}" == "install" ]; then
    Get_Sys_Version
    limit_check
    Ready_Check
    Get_Nginx_Version
    Uninstall_Nginx
    System_Lib
    if [ -z "${LOONGARCH_CHECK}" ];then
        if [ -z "${ARM_CHECK}" ]; then
            Install_Jemalloc
            Install_LuaJIT
            Install_cjson
        fi
    fi
    Install_Nginx
    Set_Conf
    ${Setup_Path}/sbin/nginx -t 2>&1 | tee /tmp/nginx_test.pl
    if [ "${PIPESTATUS[0]}" -ne 0 ]; then
        echo "nginx 配置检测未通过，安装中止："; exit 1
    fi
    Set_Version
    Set_Init
    Service_Add
    if [ -f "/usr/bin/sqlite3" ] && [ -f "/www/server/panel/install/ins_lib.pl" ];then
        sqlite3 /www/server/panel/data/db/task.db "DELETE FROM tasks WHERE name = '安装必要环境库';"
        rm -f /www/server/panel/install/ins_lib.pl
    fi

    echo "安装基础网站流量统计程序..."
    wget -O site_new_total.sh ${download_Url}/site_total/install.sh &> /dev/null 
    bash site_new_total.sh &> /dev/null
    rm -f site_new_total.sh
    echo "安装基础网站流量统计程序完成"

elif [ "${actionType}" == "update" ]; then
    Get_Nginx_Version
    Download_Src
    limit_check
    Install_Configure
    Update_Nginx
fi
