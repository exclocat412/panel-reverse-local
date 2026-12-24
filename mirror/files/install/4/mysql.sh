#!/bin/bash
PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin:~/bin
export PATH
fail() {
    echo "ERROR: $*" >&2
    exit 1
}
require_file() {
    [ -s "$1" ] || fail "文件不存在或为空: $1"
}
get_download_url(){
    public_file=/www/server/panel/install/public.sh
    . $public_file
    publicFileMd5=$(md5sum ${public_file} 2>/dev/null|awk '{print $1}')
    md5check="484c945780dc4a802cff267f3fb15a66"
    if [ "${publicFileMd5}" != "${md5check}"  ] && [ -z "${NODE_URL}" ]; then
        wget -O Tpublic.sh http://panel-local:18080/install/public.sh -T 20;
        publicFileMd5=$(md5sum Tpublic.sh 2>/dev/null|awk '{print $1}')
        if [ "${publicFileMd5}" == "${md5check}"  ]; then
            \cp -rpa Tpublic.sh $public_file
        fi
        rm -f Tpublic.sh
        . $public_file
    fi
    download_Url=$NODE_URL
    echo "下载节点: $download_Url"
}
Set_Cpu_Core(){
    MEM_INFO=$(free -m|grep Mem|awk '{printf("%.f",($2)/1024)}')
    if [ "${cpuCore}" != "1" ] && [ "${MEM_INFO}" != "0" ];then
        if [ "${cpuCore}" -gt "${MEM_INFO}" ];then
            cpuCore="${MEM_INFO}"
        fi
    else
        cpuCore="1"
    fi
    if [ -z "${cpuCore}" ]; then
        cpuCore="1"
    fi
}
Set_Hosts(){
    hostfile=`cat /etc/hosts | grep 127.0.0.1 | grep localhost`
    if [ "${hostfile}" = '' ]; then
        echo "127.0.0.1  localhost  localhost.localdomain" >> /etc/hosts
    fi
}
Init_Env(){
    Root_Path=`cat /var/bt_setupPath.conf`
    Setup_Path=$Root_Path/server/mysql
    Data_Path=$Root_Path/server/data
    Is_64bit=`getconf LONG_BIT`
    run_path='/root'
    aarch64Check=$(uname -a|grep aarch64)
    Centos7Check=$(cat /etc/redhat-release 2>/dev/null | grep ' 7.' | grep -iE 'centos|Red Hat')
    Centos8Check=$(cat /etc/redhat-release 2>/dev/null | grep ' 8.' | grep -iE 'centos|Red Hat')
    CentosStream8Check=$(cat /etc/redhat-release 2>/dev/null | grep -i "Centos Stream" | grep 8)
    Centos9Check=$(cat /etc/redhat-release 2>/dev/null | grep ' 9.')
    if [ -f "/usr/bin/rpm" ]; then
        rpm_list=$(rpm -aq 2>/dev/null)
        ky10Check=$(echo "$rpm_list" | grep ky10.loongarch64)
        ky1086Check=$(echo "$rpm_list" | grep ky10.x86_64)
    fi
    DEBIAN_12_C=$(cat /etc/issue|grep Debian|grep 12)
    DEBIAN_13_C=$(cat /etc/issue|grep Debian|grep 13)
    UBUNTU_22_C=$(cat /etc/issue|grep Ubuntu|grep 22)
    UBUNTU_24_C=$(cat /etc/issue|grep Ubuntu|grep 24)
    UBUNTU_26_C=$(cat /etc/issue|grep Ubuntu|grep 26)
    EL9_CHECK=$(uname -a|grep el9.x86)
    
    case "$(uname -m)" in
        x86_64|amd64)   ARCH_DIR="x86"   ;;
        aarch64|arm64)  ARCH_DIR="arm"   ;;
        loongarch64)    ARCH_DIR="loong" ;;
        *)             echo "暂不支持该架构"; exit 1 ;;
    esac
}
get_sql_version(){
    run_path='/root'
    mysql_51='5.1.73'
    mysql_55='5.5.62'
    mysql_56='5.6.50'
    mysql_57='5.7.44'
    mysql_80='8.0.46'
    mysql_84='8.4.13.1'
    mysql_90='9.0.1'
    mysql_97='9.7.4.1'
    greatsql_84='8.4.4-5'
    mariadb_55='5.5.55'
    mysql_mariadb_100='10.0.38'
    mysql_mariadb_101='10.1.47'
    mysql_mariadb_102='10.2.40'
    mysql_mariadb_103='10.3.39'
    mysql_mariadb_104='10.4.34'
    mysql_mariadb_105='10.5.27'
    mysql_mariadb_106='10.6.25'
    mysql_mariadb_107='10.7.3'
    mysql_mariadb_108='10.8.2'
    mysql_mariadb_1011='10.11.19'
    mysql_mariadb_113='11.3.2'
    mysql_mariadb_114='11.4.10'
    mysql_mariadb_118='11.8.9'
    mysql_mariadb_123='12.3.3'
    mysql_mariadb_130='13.0.2'
    alisql_version='AliSQL-5.6.32'
    case "$version" in
        '5.1')
            sqlVersion=${mysql_51}
            ;;
        '5.5')
            sqlVersion=${mysql_55}
            ;;
        '5.6')
            sqlVersion=${mysql_56}
            ;;
        '5.7')
            sqlVersion=${mysql_57}
            ;;
        '8.0')
            sqlVersion=${mysql_80}
            ;;
        '8.4')
            sqlVersion=${mysql_84}
            ;;
        '9.0')
            sqlVersion=${mysql_90}
            ;;
        '9.7')
            sqlVersion=${mysql_97}
            ;;
        'greatsql_8.4')
            sqlVersion=${greatsql_84}
            ;;        
        'alisql')
            sqlVersion=${alisql_version}
            ;;
        'mariadb_10.0')
            sqlVersion=${mysql_mariadb_100}
            ;;		
        'mariadb_10.1')
            sqlVersion=${mysql_mariadb_101}
            ;;
        'mariadb_10.2')
            sqlVersion=${mysql_mariadb_102}
            ;;
        'mariadb_10.3')
            sqlVersion=${mysql_mariadb_103}
            ;;
        'mariadb_10.4')
            sqlVersion=${mysql_mariadb_104}
            ;;
        'mariadb_10.5')
            sqlVersion=${mysql_mariadb_105}
            ;;
        'mariadb_10.6')
            sqlVersion=${mysql_mariadb_106}
            ;;
        'mariadb_10.7')
            sqlVersion=${mysql_mariadb_107}
            ;;
        'mariadb_10.8')
            sqlVersion=${mysql_mariadb_108}
            ;;
        'mariadb_10.11')
            sqlVersion=${mysql_mariadb_1011}
            ;;
        'mariadb_11.3')
            sqlVersion=${mysql_mariadb_113}
            ;;
        'mariadb_11.4')
            sqlVersion=${mysql_mariadb_114}
            ;;
        'mariadb_11.8')
            sqlVersion=${mysql_mariadb_118}
            ;;
        'mariadb_12.3')
            sqlVersion=${mysql_mariadb_123}
            ;;
        'mariadb_13.0')
            sqlVersion=${mysql_mariadb_130}
            ;;   
        *)
    esac
}
Get_Sys_Version(){
    if [ -f "/etc/os-release" ];then
        . /etc/os-release
        OS_V=${VERSION_ID%%.*}
        if [ "${ID}" == "opencloudos" ] && [[ "${OS_V}" =~ ^(9)$ ]];then
            OS_NAME=${ID}
        elif [ "${ID}" == "debian" ] && [[ "${OS_V}" =~ ^(10|11|12|13)$ ]];then
			OS_NAME=${ID}
        elif [ "${ID}" == "alinux" ] && [[ "${OS_V}" =~ ^(3|4)$ ]];then
            OS_NAME=${ID}
        elif [ "${ID}" == "hce" ] && [[ "${OS_V}" =~ ^(2)$ ]];then
            OS_NAME=${ID}
        elif [ "${ID}" == "ubuntu" ] && [[ "${OS_V}" =~ ^(18|20|22|24|26)$ ]];then
			OS_NAME=${ID}
		elif [ "${ID}" == "centos" ] && [[ "${OS_V}" =~ ^(7|8|9)$ ]];then
			OS_NAME="el"
        elif [ "${ID}" == "anolis" ] && [[ "${OS_V}" =~ ^(8)$ ]];then
            OS_NAME=${ID}
        elif [ "${ID}" == "ol" ] && [[ "${OS_V}" =~ ^(9)$ ]];then
            OS_NAME=${ID}                            
		elif [ "${ID}" == "tencentos" ] && [[ "${OS_V}" =~ ^(3|4)$ ]];then
		    OS_NAME=${ID}
		elif { [ "${ID}" == "almalinux" ] || [ "${ID}" == "centos" ] || [ "${ID}" == "rocky" ] || [ "${ID}" == "rhel" ]; } && [[ "${OS_V}" =~ ^(8|9)$ ]]; then
            OS_NAME="el"
        fi
    fi

    X86_CHECK=$(uname -m|grep x86_64)
}
limit_switch(){
    if [ "${DEBIAN_12_C}" ] || [ "${UBUNTU_22_C}" ] || [ "${EL9_CHECK}" ];then
        if [ "${version}" == "5.1" ] || [ "${version}" == "alisql" ];then
            echo "============================================================================"
            echo "${DEBIAN_12_C}${UBUNTU_22_C}${EL9_CHECK}系统不支持安装mysql-${version}"
            echo "请选择安装mysql-/5.7/8.0/8.4/9.0/9.7!"
            exit 1
        fi
    fi

    if [ "${actionType}" == "install" ]; then
        MYSQL_RUN=$(ps -ef | grep -E 'mysqld|mariadbd' | grep -v grep) 
        if [ "${MYSQL_RUN}" ] && [ -f "/www/server/mysql/bin/mysql" ];then
            echo "当前已有数据库正在运行 停止安装!"
            exit 1 
        fi
    fi
}
Error_Send(){
    echo "============================================"
    echo "[错误] MySQL ${version} ${actionType} 失败: $1"
    echo "系统: ${OS_NAME} ${OS_V} | 架构: $(uname -m)"
    echo "详情请查看上方安装日志"
    echo "============================================"
    exit 1
}
Mem_Check(){
    MEM_MB=$(free -m|grep Mem|awk '{print $4}')
    disk_free=$(df -m "${Root_Path}" 2>/dev/null | awk 'NR==2{print $4}')
    if [ "${version}" == "8.0" ] && [ "${actionType}" == "update" ] && [ "${MEM_MB}" -lt "4096" ];then
        if [ ! -f "/www/server/panel/install/u_mysql.pl" ];then
            echo "升级Mysql将会耗损大量服务器资源性能"
            echo "检测到当前空闲内存为${MEM_MB}MB 升级Mysql至少需要4096MB空闲才可以升级"
            echo "请尝试在面板首页中释放内存后再尝试升级"
            echo "如内存仍不足，可执行以下命令后尝试升级，将会跳过内存验证，强制升级"
            echo "touch /www/server/panel/install/u_mysql.pl"
            echo "注：强制升级将可能导致服务器异常，请做好备份"
            exit 1
        else
            rm -f /www/server/panel/install/u_mysql.pl
            return
        fi
    fi

    if [ -n "${disk_free}" ] && [ "${disk_free}" -lt 5120 ]; then
        echo "磁盘可用空间不足(${disk_free}M < 5G), 请清理 ${Root_Path} 所在分区后重试"
        exit 1
    fi
}
System_Lib(){
	if [ "${PM}" == "yum" ] || [ "${PM}" == "dnf" ] ; then
		if [ "${EL9_CHECK}" ] || [ "${EL10_CHECK}" ] || [ "${Centos9Check}" ]; then
			${PM} config-manager --set-enabled crb >/dev/null 2>&1 || \
			${PM} --enablerepo=crb install -y libtirpc-devel gnutls gnutls-devel
		fi
		Pack="cmake bison gcc gcc-c++ make pkgconfig libarchive libuv openldap-devel libaio numactl-libs"
		OptPack="libtirpc libtirpc-devel pcre2-devel ncurses-compat-libs openldap-devel patchelf ncurses-compat-libs"

		if [ "${ky10Check}" ]; then
			OptPack="${OptPack} libtirpc-devel.loongarch64"
		elif [ "${ky1086Check}" ]; then
			OptPack="${OptPack} libtirpc-devel.x86_64"
		elif [ "${ky10armCheck}" ]; then
			OptPack="${OptPack} libtirpc-devel.aarch64"
		fi

		if [ "${version}" == "greatsql_8.4" ]; then
			Pack="${Pack} jemalloc-devel cyrus-sasl-scram cyrus-sasl-gssapi libatomic vim-common"
			[ -x /opt/rh/gcc-toolset-10/root/usr/bin/gcc ] && OptPack="${OptPack} gcc-toolset-10-libatomic-devel libaio"
		fi

	elif [ "${PM}" == "apt-get" ]; then
		Pack="cmake bison gcc g++ make pkg-config libarchive-dev libuv1-dev libnuma1"
		OptPack="libldap2-dev libldap-dev libtirpc-dev libgnutls28-dev libcurl4-openssl-dev libaio-dev libncurses5 patchelf"
		if apt-cache policy libaio1 2>/dev/null | grep -qE "Candidate: [0-9]"; then
			Pack="${Pack} libaio1"
		else
			Pack="${Pack} libaio1t64"
		fi

		if [ "${version}" == "greatsql_8.4" ]; then
			Pack="${Pack} libjemalloc-dev libsasl2-modules-gssapi-mit xxd libaio-dev"
		fi
	fi

	${PM} install ${OptPack} -y 2>/dev/null || true
	${PM} install ${Pack} -y

	if [ "${PM}" == "apt-get" ] && [ -e "/usr/lib/$(uname -m)-linux-gnu/libaio.so.1t64" ] && \
	   [ ! -e "/usr/lib/$(uname -m)-linux-gnu/libaio.so.1" ]; then
		ln -sf libaio.so.1t64 "/usr/lib/$(uname -m)-linux-gnu/libaio.so.1"
	fi
}
Install_Glibc_Lib(){

    if [ -f "/usr/lib/x86_64-linux-gnu/libncurses.so.6" ];then
        ln -sf /usr/lib/x86_64-linux-gnu/libncurses.so.6 /usr/lib/x86_64-linux-gnu/libncurses.so.5
    fi

    if [ -f "/usr/lib/x86_64-linux-gnu/libaio.so.1t64.0.2" ];then
        ln -sf /usr/lib/x86_64-linux-gnu/libaio.so.1t64.0.2 /usr/lib/x86_64-linux-gnu/libaio.so.1
    fi

    if [ -f "/usr/lib/x86_64-linux-gnu/libtinfo.so.6" ];then
        ln -sf /usr/lib/x86_64-linux-gnu/libtinfo.so.6 /usr/lib/x86_64-linux-gnu/libtinfo.so.5
    fi

}
Service_Add(){
    if [ "${PM}" == "yum" ] || [ "${PM}" == "dnf" ]; then
        chkconfig --add mysqld
        chkconfig --level 2345 mysqld on
    elif [ "${PM}" == "apt-get" ]; then
        update-rc.d mysqld defaults
    fi 
    if [ "$?" == "127" ];then
		wget -O /usr/lib/systemd/system/mysqld.service ${download_Url}/init/systemd/mysqld.service
		systemctl enable mysqld.service
	fi
}
Service_Del(){
     if [ "${PM}" == "yum" ] || [ "${PM}" == "dnf" ]; then
        chkconfig --del mysqld
        chkconfig --level 2345 mysqld off
    elif [ "${PM}" == "apt-get" ]; then
        update-rc.d mysqld remove
    fi
    if [ -f "/usr/lib/systemd/system/mysqld.service" ];then
        systemctl disable mysqld
    fi 
}
printVersion(){
    if [ "${version}" = "alisql" ];then
        echo "${alisql_version}" > ${Setup_Path}/version.pl
    elif [ -n "${GREATSQL_VER}" ];then
        echo "greatsql_${sqlVersion}" > ${Setup_Path}/version.pl
        echo "greatsql_${sqlVersion}" > ${Setup_Path}/version_check.pl
    elif echo "${version}" | grep -q mariadb; then
        echo "mariadb_${sqlVersion}" > ${Setup_Path}/version.pl
        echo "mariadb_${sqlVersion}" > ${Setup_Path}/version_check.pl
    else
        echo "${sqlVersion}" > ${Setup_Path}/version.pl
        echo "${sqlVersion}" > ${Setup_Path}/version_check.pl
    fi

    grep -qE '[0-9]+\.[0-9]+' ${Setup_Path}/version.pl 2>/dev/null || \
        Error_Send "version.pl 写入失败，请检查 ${Setup_Path}/bin 下的 MySQL 二进制"
}
Install_Patchelf(){
    if [ ! -f "/usr/bin/patchelf" ];then
        wget -O patchelf-0.18.0.tar.gz ${download_Url}/src/patchelf-0.18.0.tar.gz
        tar -xvf patchelf-0.18.0.tar.gz
        cd patchelf-0.18.0
        ./bootstrap.sh
        ./configure
        make
        make install
        cd ..
        rm -rf patchelf-0.18.0
        rm -f patchelf-0.18.0.tar.gz
    fi
}
Openssl_Env(){
    if ! /usr/local/openssl111/bin/openssl version 2>/dev/null | grep -q 'OpenSSL 1\.1\.1' \
       && ! openssl version 2>/dev/null | grep -q 'OpenSSL 1\.1\.1'; then
        Get_Sys_Version
        cd /usr/local
        if [ -z "${OS_NAME}" ];then
            opensslVersion="1.1.1o"
            cd ${run_path}
            wget -O openssl-${opensslVersion}.tar.gz ${download_Url}/src/openssl-${opensslVersion}.tar.gz -T 20 || fail "openssl 源码下载失败"
            tar -zxf openssl-${opensslVersion}.tar.gz || fail "openssl 源码解压失败"
            rm -f openssl-${opensslVersion}.tar.gz
            cd openssl-${opensslVersion} || fail "无法进入 openssl 源码目录"
            ./config --prefix=/usr/local/openssl111 shared no-zlib || fail "openssl 配置失败"
            make -j${cpuCore} || fail "openssl 编译失败"
            make install || fail "openssl 安装失败"
            cd ${run_path}
            rm -rf openssl-${opensslVersion}
        else
            wget -O ${OS_NAME}-${OS_V}-openssl111.tar.gz ${download_Url}/soft/lib/openssl/${ARCH_DIR}/${OS_NAME}-${OS_V}-openssl111.tar.gz -T 20 || fail "openssl111 包下载失败(${OS_NAME}-${OS_V})"
            tar -zxf ${OS_NAME}-${OS_V}-openssl111.tar.gz || fail "openssl111 包解压失败(${OS_NAME}-${OS_V})"
            rm -f ${OS_NAME}-${OS_V}-openssl111.tar.gz
            cd ${run_path}
        fi
        echo "/usr/local/openssl111/lib" > /etc/ld.so.conf.d/zopenssl111.conf
        rm -f /etc/ld.so.conf.d/openssl111.conf
        ldconfig
    elif [ -d /usr/local/openssl111/lib ]; then
        echo "/usr/local/openssl111/lib" > /etc/ld.so.conf.d/zopenssl111.conf
        rm -f /etc/ld.so.conf.d/openssl111.conf
        ldconfig
    fi
}
Setup_Mysql_PyDb(){
    pyMysql=$1
    pyMysqlVer=$2

    wget -O src.zip ${download_Url}/install/src/${pyMysql}-${pyMysqlVer}.zip -T 20
    unzip src.zip
    mv ${pyMysql}-${pyMysqlVer} src
    cd src
    python setup.py install
    cd ..
    rm -f src.zip
    rm -rf src 
    /etc/init.d/bt reload

}
Install_Mysql_PyDb(){
    if [ -f "/usr/bin/btpip" ];then
        btpip install PyMySQL
        return 
    fi
    pip uninstall MySQL-python mysqlclient PyMySQL -y
    pipUrl=$(cat /root/.pip/pip.conf|awk 'NR==2 {print $3}')
    [ "${pipUrl}" ] && checkPip=$(curl --connect-timeout 5 --head -s -o /dev/null -w %{http_code} ${pipUrl})
    pyVersion=$(python -V 2>&1|awk '{printf ("%d",$2)}')
    if [ "${pyVersion}" == "2" ];then
        if [ -f "${Setup_Path}/mysqlDb3.pl" ]; then
            local pyMysql="mysqlclient"
            local pyMysqlVer="1.3.12"
        else
            local pyMysql="MySQL-python"
            local pyMysqlVer="1.2.5"
        fi 
        if [ "${checkPip}" = "200" ];then
            pip install ${pyMysql}
        else
            Setup_Mysql_PyDb ${pyMysql} ${pyMysqlVer}
        fi
    fi	
    
    if [ "${checkPip}" = "200" ];then
        pip install PyMySQL
    else
        Setup_Mysql_PyDb "PyMySQL" "0.9.3"
    fi
}
Set_Mysql_Pwd(){
    if [ -f '/www/server/panel/tools.py' ];then
        if command -v btpython >/dev/null 2>&1; then
            btpython /www/server/panel/tools.py root $mysqlpwd
        else
            python /www/server/panel/tools.py root $mysqlpwd 
        fi
    else
        python /www/server/panel/tools.pyc root $mysqlpwd
    fi
}
Drop_Test_Databashes(){
    _i=0
    while [ "${_i}" -lt 30 ]; do
        /www/server/mysql/bin/mysql -uroot -p"${mysqlpwd}" -e "select 1" >/dev/null 2>&1 && break
        sleep 1
        _i=$((_i + 1))
    done
    if ! /www/server/mysql/bin/mysql -uroot -p"${mysqlpwd}" -e "drop database if exists test; delete from mysql.user where user=''; flush privileges;" 2>/dev/null; then
        echo "警告: 清理 test 库/匿名用户失败（mysqld 未就绪或密码不匹配），请手动检查"
    fi
}
SetLink(){
    ln -sf ${Setup_Path}/bin/mysql /usr/bin/mysql
    ln -sf ${Setup_Path}/bin/mysqldump /usr/bin/mysqldump
    ln -sf ${Setup_Path}/bin/myisamchk /usr/bin/myisamchk
    ln -sf ${Setup_Path}/bin/mysqld_safe /usr/bin/mysqld_safe
    ln -sf ${Setup_Path}/bin/mysqlcheck /usr/bin/mysqlcheck
    ln -sf ${Setup_Path}/bin/mysql_config /usr/bin/mysql_config
    
    rm -f /usr/lib/libmysqlclient.so.16
    rm -f /usr/lib64/libmysqlclient.so.16
    rm -f /usr/lib/libmysqlclient.so.18
    rm -f /usr/lib64/libmysqlclient.so.18
    rm -f /usr/lib/libmysqlclient.so.20
    rm -f /usr/lib64/libmysqlclient.so.20
    rm -f /usr/lib/libmysqlclient.so.21
    rm -f /usr/lib64/libmysqlclient.so.21
    
    if [ -f "${Setup_Path}/lib/libmysqlclient.so.18" ];then
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.20
    elif [ -f "${Setup_Path}/lib/mysql/libmysqlclient.so.18" ];then
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.18 /usr/lib64/libmysqlclient.so.20
    elif [ -f "${Setup_Path}/lib/libmysqlclient.so.16" ];then
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.20
    elif [ -f "${Setup_Path}/lib/mysql/libmysqlclient.so.16" ];then
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.16 /usr/lib64/libmysqlclient.so.20
    elif [ -f "${Setup_Path}/lib/libmysqlclient_r.so.16" ];then
        ln -sf ${Setup_Path}/lib/libmysqlclient_r.so.16 /usr/lib/libmysqlclient_r.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient_r.so.16 /usr/lib64/libmysqlclient_r.so.16
    elif [ -f "${Setup_Path}/lib/mysql/libmysqlclient_r.so.16" ];then
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient_r.so.16 /usr/lib/libmysqlclient_r.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient_r.so.16 /usr/lib64/libmysqlclient_r.so.16
    elif [ -f "${Setup_Path}/lib/libmysqlclient.so.20" ];then
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.20
    elif [ -f "${Setup_Path}/lib/libmysqlclient.so.21" ];then
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib64/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib/libmysqlclient.so.21
        ln -sf ${Setup_Path}/lib/libmysqlclient.so.21 /usr/lib64/libmysqlclient.so.21
    elif [ -f "${Setup_Path}/lib/libmariadb.so.3" ]; then
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib64/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib/libmysqlclient.so.21
        ln -sf ${Setup_Path}/lib/libmariadb.so.3 /usr/lib64/libmysqlclient.so.21
    elif [ -f "${Setup_Path}/lib/mysql/libmysqlclient.so.20" ];then
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.16
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.18
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib/libmysqlclient.so.20
        ln -sf ${Setup_Path}/lib/mysql/libmysqlclient.so.20 /usr/lib64/libmysqlclient.so.20
    fi
}
My_Cnf(){
    if [ "${version}" == "5.1" ]; then
        defaultEngine="MyISAM"

    else
        defaultEngine="InnoDB"
    fi
    wget -O /etc/my.cnf  ${download_Url}/install/conf/my.cnf
    if [ ! -s /etc/my.cnf ] || ! grep -q 'server-id' /etc/my.cnf; then
        Error_Send "my.cnf 模板下载失败"
    fi
    sed -i "s#{Data_Path}#${Data_Path}#g" /etc/my.cnf
    sed -i "s#{defaultEngine}#${defaultEngine}#g" /etc/my.cnf
    grep -q "^basedir" /etc/my.cnf || sed -i "/^\[mysqld\]/a basedir = ${Setup_Path}" /etc/my.cnf


    if [ "${version}" == "greatsql_8.4" ]; then
        sed -i '/server-id/a\binlog_expire_logs_seconds = 600000' /etc/my.cnf
        sed -i '/expire_logs_days/d' /etc/my.cnf
        sed -i '/tmp_table_size/a\lower_case_table_names = 1' /etc/my.cnf
        sed -i '/query_cache_size/d' /etc/my.cnf
    elif [ "${version}" == "8.0" ] || [ "${version}" == "8.4" ]; then
        sed -i '/server-id/a\binlog_expire_logs_seconds = 600000' /etc/my.cnf
        if [ "${version}" == "8.0" ] ;then
            sed -i '/tmp_table_size/a\default_authentication_plugin = mysql_native_password' /etc/my.cnf
        else
            # 8.4 起 mysql_native_password 默认关闭，老账号会全部登录失败
            sed -i '/tmp_table_size/a\mysql_native_password = ON' /etc/my.cnf
        fi

        sed -i '/tmp_table_size/a\lower_case_table_names = 1' /etc/my.cnf
        sed -i '/query_cache_size/d' /etc/my.cnf
    else
        sed -i '/server-id/a\expire_logs_days = 10' /etc/my.cnf
    fi

    if [ "${version}" == "9.0" ] || [ "${version}" == "9.7" ];then
        sed -i '/server-id/a\binlog_expire_logs_seconds = 600000' /etc/my.cnf
        sed -i '/tmp_table_size/a\lower_case_table_names = 1' /etc/my.cnf
        sed -i '/query_cache_size/d' /etc/my.cnf
        sed -i '/expire_logs_days/d' /etc/my.cnf
    fi

    if [ "${version}" != "5.1" ]; then
        sed -i '/innodb_lock_wait_timeout/a\innodb_max_dirty_pages_pct = 90' /etc/my.cnf
        sed -i '/innodb_max_dirty_pages_pct/a\innodb_read_io_threads = 4' /etc/my.cnf
        sed -i '/innodb_read_io_threads/a\innodb_write_io_threads = 4' /etc/my.cnf
    fi

    [ "${version}" == "5.1" ] || [ "${version}" == "5.5" ] && sed -i '/STRICT_TRANS_TABLES/d' /etc/my.cnf
    [ "${version}" == "5.7" ] || [ "${version}" == "8.0" ] && sed -i '/#log_queries_not_using_indexes/a\early-plugin-load = ""' /etc/my.cnf
    [ "${version}" == "5.6" ] || [ "${version}" == "5.7" ] || [ "${version}" == "8.0" ] && sed -i '/#skip-name-resolve/i\explicit_defaults_for_timestamp = true' /etc/my.cnf
    chmod 644 /etc/my.cnf
}
MySQL_Opt(){
    cpuInfo=`cat /proc/cpuinfo |grep "processor"|wc -l`
    sed -i 's/innodb_write_io_threads = 4/innodb_write_io_threads = '${cpuInfo}'/g' /etc/my.cnf
    sed -i 's/innodb_read_io_threads = 4/innodb_read_io_threads = '${cpuInfo}'/g' /etc/my.cnf
    MemTotal=`free -m | grep Mem | awk '{print  $2}'`
    if [[ ${MemTotal} -gt 1024 && ${MemTotal} -lt 2048 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 32M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 128#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 768K#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 768K#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 8M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 16#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 16M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 32M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 128M#" /etc/my.cnf
        sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 64M#" /etc/my.cnf
        sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 16M#" /etc/my.cnf
    elif [[ ${MemTotal} -ge 2048 && ${MemTotal} -lt 4096 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 64M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 256#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 1M#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 1M#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 16M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 32#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 32M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 64M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 256M#" /etc/my.cnf
        sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 128M#" /etc/my.cnf
        sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 32M#" /etc/my.cnf
    elif [[ ${MemTotal} -ge 4096 && ${MemTotal} -lt 8192 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 128M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 512#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 2M#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 2M#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 32M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 64#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 64M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 64M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 512M#" /etc/my.cnf
        sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 256M#" /etc/my.cnf
        sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 64M#" /etc/my.cnf
    elif [[ ${MemTotal} -ge 8192 && ${MemTotal} -lt 16384 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 256M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 1024#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 4M#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 4M#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 64M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 128#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 128M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 128M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 1024M#" /etc/my.cnf
        sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 512M#" /etc/my.cnf
        sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 128M#" /etc/my.cnf
    elif [[ ${MemTotal} -ge 16384 && ${MemTotal} -lt 32768 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 512M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 2048#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 8M#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 8M#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 128M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 256#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 256M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 256M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 2048M#" /etc/my.cnf
        sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 1024M#" /etc/my.cnf
        sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 256M#" /etc/my.cnf
    elif [[ ${MemTotal} -ge 32768 ]]; then
        sed -i "s#^key_buffer_size.*#key_buffer_size = 1024M#" /etc/my.cnf
        sed -i "s#^table_open_cache.*#table_open_cache = 4096#" /etc/my.cnf
        sed -i "s#^sort_buffer_size.*#sort_buffer_size = 16M#" /etc/my.cnf
        sed -i "s#^read_buffer_size.*#read_buffer_size = 16M#" /etc/my.cnf
        sed -i "s#^myisam_sort_buffer_size.*#myisam_sort_buffer_size = 256M#" /etc/my.cnf
        sed -i "s#^thread_cache_size.*#thread_cache_size = 512#" /etc/my.cnf
        sed -i "s#^query_cache_size.*#query_cache_size = 512M#" /etc/my.cnf
        sed -i "s#^tmp_table_size.*#tmp_table_size = 512M#" /etc/my.cnf
        sed -i "s#^innodb_buffer_pool_size.*#innodb_buffer_pool_size = 4096M#" /etc/my.cnf
    if [ "${version}" == "5.5" ];then
            sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 1024M#" /etc/my.cnf
            sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 256M#" /etc/my.cnf
        else
            sed -i "s#^innodb_log_file_size.*#innodb_log_file_size = 2048M#" /etc/my.cnf
            sed -i "s#^innodb_log_buffer_size.*#innodb_log_buffer_size = 512M#" /etc/my.cnf
        fi
    fi
    if [ "${version}" == "9.7" ];then
        sed -i 's/^innodb_log_file_size[[:space:]]*=[[:space:]]*/innodb_redo_log_capacity = /' /etc/my.cnf
    fi
    chmod 644 /etc/my.cnf
}
Install_Ready(){
    Close_MySQL 
    cd ${run_path}
    mkdir -p ${Setup_Path}
    rm -rf ${Setup_Path}/*
    groupadd mysql
    useradd -s /sbin/nologin -M -g mysql mysql
}
Install_Mysql(){
    cd /www/server
    Install_Glibc_Lib
    if [ "${version}" == "9.7" ] || [ "${version}" == "9.0" ] || [ "${version}" == "8.4" ] || [ "${version}" == "8.0" ]; then
        if [ "${aarch64Check}" != "" ]; then
            Mysql_Pack="mysql-${sqlVersion}-linux-glibc2.28-aarch64"
        elif [ "${Centos7Check}" ] && [ "${version}" == "8.4" ]; then
            sqlVersion="8.4.10"
            Mysql_Pack="mysql-${sqlVersion}-linux-glibc2.17-x86_64-minimal"
        elif [ "${version}" == "8.0" ]; then
            Mysql_Pack="mysql-${sqlVersion}-linux-glibc2.17-x86_64-minimal"
        elif [ "${version}" == "9.0" ]; then
            Mysql_Pack="mysql-${sqlVersion}-linux-glibc2.17-x86_64-minimal"
        else
            Mysql_Pack="mysql-${sqlVersion}-linux-glibc2.28-x86_64-minimal"
        fi
        wget -O mysql.tar.xz ${download_Url}/src/${Mysql_Pack}.tar.xz || Error_Send "MySQL ${version} 二进制包下载失败(${Mysql_Pack})"
        rm -rf /www/server/mysql && mkdir -p /www/server/mysql
        tar -xf mysql.tar.xz --strip-components=1 -C /www/server/mysql
        rm -f mysql.tar.xz
        chown -R root:root /www/server/mysql
    else
        wget -O mysql.tar.gz ${download_Url}/soft/mysql/${ARCH_DIR}/${version}/${OS_NAME}-${OS_V}-mysql-${version}.tar.gz || Error_Send "MySQL ${version} 二进制包下载失败(${OS_NAME}-${OS_V})系统暂不支持极速安装，请使用编译安装"
        tar -tzf mysql.tar.gz >/dev/null 2>&1 || Error_Send "MySQL ${version} 二进制包不是有效的 tar.gz"
        rm -rf /www/server/mysql && mkdir -p /www/server/mysql
        tar -xf mysql.tar.gz --strip-components=1 -C /www/server/mysql
        rm -f mysql.tar.gz
        chown -R root:root /www/server/mysql
    fi
    cd /www/server/mysql
    /www/server/mysql/bin/mysql -V > /dev/null  2>&1
    if [ "$?" -ne 0 ];then
        cd /www/server || fail "无法进入 /www/server"
        wget -O mysql0.sh ${download_Url}/install/0/mysql.sh -T 20 || Error_Send "二进制包无法运行，且回退用的编译脚本下载失败"
        Close_MySQL del
        bash /www/server/mysql0.sh install $version
        exit $?
    fi

    [ "${version}" == "8.0" ] || [ "${version}" == "mariadb_10.2" ] || [ "${version}" == "mariadb_10.3" ] || [ "${version}" == "mariadb_10.4" ]&& echo "True" > ${Setup_Path}/mysqlDb3.pl
}
Stop_Mysql(){
    [ -f "/etc/init.d/mysqld" ] && /etc/init.d/mysqld stop >/dev/null 2>&1
    sleep 2
    for _sig in TERM KILL; do
        for _pid in $(pgrep -f "/www/server/mysql/bin/(mysqld|mariadbd)" 2>/dev/null); do
            kill -${_sig} "${_pid}" 2>/dev/null
        done
        sleep 3
        pgrep -f "/www/server/mysql/bin/(mysqld|mariadbd)" >/dev/null 2>&1 || break
    done
    rm -f /tmp/mysql.sock /tmp/mysql.sock.lock /tmp/mysqlx.sock /tmp/mysqlx.sock.lock
}
Mysql_Initialize(){
    mysqlpwd=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
    [ -n "${mysqlpwd}" ] || fail "无法生成 MySQL root 密码"
    Stop_Mysql
    if [ -d "${Data_Path}" ]; then
        rm -rf ${Data_Path}/*
    else
        mkdir -p ${Data_Path} || fail "无法创建 MySQL 数据目录"
    fi

    chown -R mysql:mysql ${Data_Path} || fail "MySQL 数据目录属主设置失败"
    chgrp -R mysql ${Setup_Path}/. || fail "MySQL 安装目录属组设置失败"

    case "${version}" in
        mariadb_10.4|mariadb_10.5)
            mkdir -p ${Setup_Path}/lib/plugin/auth_pam_tool_dir/auth_pam_tool_dir || fail "无法创建 MariaDB PAM 目录"
            if ! wget -O ${Setup_Path}/scripts/mysql_install_db ${download_Url}/tools/mysql_install_db -T 20; then
                fail "MariaDB 初始化脚本下载失败"
            fi
            require_file ${Setup_Path}/scripts/mysql_install_db
            Authentication_Method="--auth-root-authentication-method=normal"
            ;;
        mariadb_10.6|mariadb_10.7|mariadb_10.8|mariadb_10.11|mariadb_11.3|mariadb_11.4|mariadb_11.8|mariadb_12.3|mariadb_13.0)
            mkdir -p ${Setup_Path}/lib/plugin/auth_pam_tool_dir/auth_pam_tool_dir || fail "无法创建 MariaDB PAM 目录"
            Authentication_Method="--auth-root-authentication-method=normal"
            ;;
    esac
    if [ -d "/etc/mysql" ];then
        mv /etc/mysql /etc/mysql.bak
    fi

    if [ "${version}" == "5.1" ]; then
        if ! ${Setup_Path}/bin/mysql_install_db --defaults-file=/etc/my.cnf --basedir=${Setup_Path} --datadir=${Data_Path} --user=mysql; then
            fail "MySQL 5.1 数据库初始化失败"
        fi
    elif [ "${version}" == "5.7" ] || [ "${version}" == "8.0" ] || [ "${version}" == "greatsql_8.4" ] ||  [ "${version}" == "8.4" ] || [ "${version}" == "9.0" ] || [ "${version}" == "9.7" ] ; then
        if ! ${Setup_Path}/bin/mysqld --initialize-insecure --basedir=${Setup_Path} --datadir=${Data_Path} --user=mysql; then
            fail "MySQL ${version} 数据库初始化失败"
        fi
    else
        if ! ${Setup_Path}/scripts/mysql_install_db --defaults-file=/etc/my.cnf --basedir=${Setup_Path} --datadir=${Data_Path} --user=mysql ${Authentication_Method}; then
            fail "MariaDB ${version} 数据库初始化失败"
        fi
    fi

    rm -f /etc/init.d/mysqld
    [ -f support-files/mysql.server ] || fail "缺少 MySQL 服务脚本"
    \cp support-files/mysql.server /etc/init.d/mysqld || fail "MySQL 服务脚本安装失败"
    sed -i "s|/usr/local/mysql|${Setup_Path}|g" /etc/init.d/mysqld
    chmod 755 /etc/init.d/mysqld || fail "MySQL 服务脚本权限设置失败"

    if [[ "${version}" != "5.7" && "${version}" != "8.0" && "${version}" != "8.4" && "${version}" != "9.0" && "${version}" != "9.7" && "${version}" != "greatsql_8.4" ]]; then
        sed -i "s#\"\$\*\"#--sql-mode=\"NO_ENGINE_SUBSTITUTION\"#" /etc/init.d/mysqld
    fi
    
    sed -i 's/$bindir\/mysqld_safe /&--defaults-file="\/etc\/my.cnf" /' /etc/init.d/mysqld
    sed -i '/case "$mode" in/i\ulimit -s unlimited' /etc/init.d/mysqld

    cat > /etc/ld.so.conf.d/mysql.conf<<EOF
${Setup_Path}/lib
EOF
    ldconfig
    ln -sf ${Setup_Path}/lib/mysql /usr/lib/mysql
    ln -sf ${Setup_Path}/include/mysql /usr/include/mysql
    /etc/init.d/mysqld start || fail "初始化后启动 MySQL 服务失败"

    _i=0
    while [ "${_i}" -lt 30 ]; do
        ${Setup_Path}/bin/mysqladmin -u root ping >/dev/null 2>&1 && break
        if ! pgrep -f "/www/server/mysql/bin/(mysqld|mariadbd)" >/dev/null 2>&1; then
            _err=$(ls -t "${Data_Path}"/*.err 2>/dev/null | head -1)
            [ -n "${_err}" ] && tail -30 "${_err}"
            fail "初始化后启动 MySQL 服务失败"
        fi
        sleep 1
        _i=$((_i + 1))
    done

    if ! ${Setup_Path}/bin/mysql -u root -e "ALTER USER 'root'@'localhost' IDENTIFIED BY '${mysqlpwd}';" 2>/dev/null; then
        ${Setup_Path}/bin/mysqladmin -u root password "${mysqlpwd}" \
            || fail "设置 MySQL root 密码失败"
    fi

    cd ${Setup_Path} || fail "无法进入 MySQL 安装目录"
    rm -f src.tar.gz
    rm -rf src

    AAPANEL_CHECK=$(grep "English" /www/server/panel/config/config.json)
    if [ "${AAPANEL_CHECK}" ];then
        sed -i "s/log-bin=mysql-bin/#log-bin=mysql-bin/g" /etc/my.cnf
        if [ "${version}" == "8.0" ] || [ "${version}" == "8.4" ] || [ "${version}" == "9.0" ] || [ "${version}" == "9.7" ];then
            sed -i '/log-bin=/a\skip-log-bin' /etc/my.cnf
        fi
    fi

}
Close_MySQL(){	
    [ -f "/etc/init.d/mysqld" ] && /etc/init.d/mysqld stop
    if [ "${PM}" = "yum" ];then
        mysqlVersion=`rpm -qa |grep bt-mysql-`
        mariadbVersion=`rpm -qa |grep bt-mariadb-`
        [ "${mysqlVersion}" ] && rpm -e $mysqlVersion --nodeps
        [ "${mariadbVersion}" ] && rpm -e $mariadbVersion --nodeps
        [ -f "${Setup_Path}/rpm.pl" ] && yum remove $(cat ${Setup_Path}/rpm.pl) -y
    elif [ "${PM}" = "apt-get" ]; then
        [ -f "${Setup_Path}/deb.pl" ] && apt-get remove $(cat ${Setup_Path}/deb.pl) -y
    fi

    if [ -f "${Setup_Path}/bin/mysql" ];then
        Service_Del
        rm -f /etc/init.d/mysqld
        rm -rf ${Setup_Path}
        mkdir -p /www/backup
        [ -d "/www/backup/oldData" ] && rm -rf /www/backup/oldData
        mv -f $Data_Path  /www/backup/oldData
        rm -rf $Data_Path
        rm -f /usr/bin/mysql*
        rm -f /usr/lib/libmysql*
        rm -f /usr/lib64/libmysql*
    fi
}
actionType=$1
version=$2
Init_Env
get_download_url
Set_Cpu_Core
Set_Hosts
if [ "${actionType}" == 'install' ] || [ "${actionType}" == "update" ];then
    Get_Sys_Version
    limit_switch
    Mem_Check
    get_sql_version
    System_Lib
    if [ "${actionType}" == "install" ]; then
        Install_Ready
    fi
    Openssl_Env
    Install_Patchelf
    Install_Mysql
    My_Cnf
    MySQL_Opt
    Mysql_Initialize
    SetLink
    Service_Add
    printVersion
    if [ ! -f "/www/server/panel/pyenv/bin//python3.7" ] || [ ! -f "/www/server/panel/pyenv/bin/python3.12" ];then
		Install_Mysql_PyDb
	fi
    Set_Mysql_Pwd
    Drop_Test_Databashes
elif [ "$actionType" == 'uninstall' ];then
    Close_MySQL del
fi


