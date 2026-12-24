# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------
# Author: miku <wzz@bt.cn>
# -------------------------------------------------------------------
import json
import os
import sys
import gzip
import tarfile
import time
import re
import shutil

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

if '/www/server/panel' not in sys.path:
    sys.path.insert(0, '/www/server/panel')

import public


class BackupParser:
    """解析1Panel和AMH备份文件"""

    def __init__(self):
        self.temp_dir = None
        self.extract_root = None

    def parse(self, file_path, panel_type):
        """解析备份文件入口

        :param file_path: 备份文件绝对路径
        :param panel_type: "1panel" 或 "amh"
        :return: {
            "websites": [...],
            "databases": [...]
        }
        """
        if not os.path.exists(file_path):
            raise Exception("备份文件不存在: {}".format(file_path))

        backup_id = int(time.time())
        self.temp_dir = "/tmp/restore_other_panel_{}/".format(backup_id)
        os.makedirs(self.temp_dir, exist_ok=True)

        try:
            if panel_type == "1panel":
                return self._parse_1panel(file_path)
            elif panel_type == "amh":
                return self._parse_amh(file_path)
            else:
                raise Exception("不支持的面板类型: {}".format(panel_type))
        finally:
            self._cleanup()

    def _cleanup(self):
        """清理临时目录"""
        if self.temp_dir and os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _extract_tar(self, file_path):
        """解压 tar.gz 文件到临时目录"""
        extract_to = self.temp_dir + "extract/"
        os.makedirs(extract_to, exist_ok=True)
        with tarfile.open(file_path, "r:gz") as tar:
            tar.extractall(path=extract_to)
        # 返回解压后的顶层目录
        items = os.listdir(extract_to)
        if len(items) == 1 and os.path.isdir(os.path.join(extract_to, items[0])):
            self.extract_root = os.path.join(extract_to, items[0])
        else:
            self.extract_root = extract_to
        return self.extract_root

    def _get_file_size_str(self, file_path):
        """获取文件大小（格式化）"""
        size = os.path.getsize(file_path)
        if size < 1024:
            return "{} B".format(size)
        elif size < 1024 * 1024:
            return "{:.1f} KB".format(size / 1024)
        elif size < 1024 * 1024 * 1024:
            return "{:.1f} MB".format(size / 1024 / 1024)
        else:
            return "{:.1f} GB".format(size / 1024 / 1024 / 1024)

    def _detect_site_conflicts(self, domain, php_version=None, domainlist=None):
        """检测网站相关冲突"""
        conflicts = {"domain_conflict": {}, "path_conflict": {}, "php_version_conflict": {}}

        # 1. 域名冲突（主域名 + 附加域名）
        conflict_domains = []

        # 检测域名是否存在
        domains = [domain] + (domainlist or [])
        # if domainlist:
        #     domainlist.append(domain)
        # else:
        #     domainlist = [domain]
        public.print_log("检测域名冲突，域名列表: {}".format(domains))
        for d in domains:
            name_port = d.rsplit(":", 1)
            name = name_port[0]
            port = name_port[1] if len(name_port) > 1 else '80'
            exist_bind = public.M('domain').where('name=? and port=?', (name, port)).find()
            public.print_log("检查域名 {}: {}".format(name, exist_bind))
            if exist_bind:
                conflict_domains.append({
                    "domain": name,
                    "type": "primary" if name == domain else "additional",
                    "msg": "域名 {} 端口 {} 已被绑定到网站ID: {}".format(name, port, exist_bind['pid']),
                    "existing_site_id": exist_bind['pid']
                })


        if conflict_domains:
            conflicts["domain_conflict"] = {
                "exists": True,
                "msg": "、".join([d["msg"] for d in conflict_domains]),
                "conflict_domains": conflict_domains
            }
        else:
            conflicts["domain_conflict"] = {"exists": False, "msg": None, "conflict_domains": []}

        # 2. 路径冲突
        target_path = "/www/wwwroot/{}".format(domain.replace(":", "_"))
        if os.path.exists(target_path):
            conflicts["path_conflict"] = {
                "exists": True,
                "msg": "目标路径 {} 已存在，无法恢复（冲突）".format(target_path),
                "existing_path": target_path
            }
        else:
            conflicts["path_conflict"] = {"exists": False, "msg": None, "existing_path": None}

        # 3. PHP版本冲突
        if php_version and php_version != "00":
            try:
                import panelSite
                php_versions = panelSite.panelSite().GetPHPVersion(public.to_dict_obj({"s_type": 1, "all": 1}))
                conflicts["php_version_conflict"] = {
                    "exists": True,
                    "msg": "PHP版本 {} 在当前面板中不存在，无法恢复（冲突）".format(php_version),
                    "php_version": php_version
                }

                for pv in php_versions:
                    if pv["version"] == php_version and pv["status"]:
                        conflicts["php_version_conflict"] = {"exists": False, "msg": None, "php_version": php_version}
                        
            except Exception as e:
                public.print_log("检测PHP版本冲突时发生异常: {}".format(str(e)))
                conflicts["php_version_conflict"] = {
                    "exists": True,
                    "msg": "检测PHP版本时发生错误，无法确定是否存在冲突（异常）",
                    "php_version": php_version
                }
        else:
            conflicts["php_version_conflict"] = {"exists": False, "msg": None, "php_version": php_version}

        return conflicts

    def _detect_database_conflicts(self, db_name):
        """检测数据库冲突"""
        try:
            mysql_obj = public.get_mysql_obj_by_sid(0)
            if mysql_obj:
                result = mysql_obj.query("show databases")
                if isinstance(result, list):
                    for row in result:
                        if row and row[0] == db_name:
                            return {
                                "exists": True,
                                "msg": "数据库 {} 已存在，无法导入（冲突）".format(db_name),
                                "existing_db_name": db_name
                            }
        except:
            pass
        return {"exists": False, "msg": None, "existing_db_name": None}

    @staticmethod
    def detect_env():
        """检测当前服务器是否安装了MySQL和Nginx"""
        info = {"mysql": False, "nginx": False}
        try:
            import panelPlugin
            plugin_obj = panelPlugin.panelPlugin()
            mysql_find = plugin_obj.get_soft_find(public.to_dict_obj({"sName": "mysql"}))
            nginx_find = plugin_obj.get_soft_find(public.to_dict_obj({"sName": "nginx"}))
            info["mysql"] = bool(mysql_find and mysql_find.get("setup"))
            info["nginx"] = bool(nginx_find and nginx_find.get("setup"))
        except:
            pass

        return info

    def _parse_1panel(self, file_path):
        """解析1Panel备份文件"""
        extract_root = self._extract_tar(file_path)

        # 查找关键文件
        files_in_dir = os.listdir(extract_root)
        website_json = None
        web_tar = None
        sql_gz = None
        conf_file = None
        domain_name = None

        for f in files_in_dir:
            f_lower = f.lower()
            if f == "website.json":
                website_json = os.path.join(extract_root, f)
            elif f.endswith(".web.tar.gz"):
                web_tar = os.path.join(extract_root, f)
                # 从文件名提取域名: {domain}.web.tar.gz
                domain_name = f.replace(".web.tar.gz", "")
            elif f.endswith(".sql.gz"):
                sql_gz = os.path.join(extract_root, f)
            elif f.endswith(".conf"):
                conf_file = os.path.join(extract_root, f)

        if not website_json:
            raise Exception("未找到 website.json，不是有效的1Panel备份文件")

        # 读取 website.json
        site_config = json.loads(public.ReadFile(website_json))

        # 提取网站信息
        primary_domain = site_config.get("primaryDomain", domain_name or "unknown.com")

        port = 80
        domains = site_config.get("domains", [])
        if domains:
            port = domains[0].get("port", port)


        # 从runtime.tar.gz获取PHP版本
        php_version = None
        runtime_tar = None
        for f in files_in_dir:
            if f.endswith(".runtime.tar.gz"):
                runtime_tar = os.path.join(extract_root, f)
                break
        if runtime_tar:
            try:
                with tarfile.open(runtime_tar, "r:gz") as rt:
                    # 查找runtime.json
                    for m in rt.getmembers():
                        if m.name.endswith("runtime.json"):
                            rf = rt.extractfile(m)
                            if rf:
                                runtime_data = json.loads(rf.read().decode("utf-8"))
                                # 从image字段提取版本: "1panel-php-fpm:8.5.0" → "85"
                                image = runtime_data.get("image", "")
                                ver_match = re.search(r"php-fpm:(\d+)\.(\d+)", image)
                                if ver_match:
                                    php_version = ver_match.group(1) + ver_match.group(2)
                                # 或者从env中提取
                                if not php_version:
                                    env_str = runtime_data.get("env", "")
                                    env_match = re.search(r'PHP_VERSION="?(\d+)\.(\d+)"?', env_str)
                                    if env_match:
                                        php_version = env_match.group(1) + env_match.group(2)
                                break
            except:
                pass

        # 获取数据库信息
        db_name = None
        db_type = site_config.get("dbType", None)
        if sql_gz:
            # 从SQL文件头部读取数据库名
            try:
                with gzip.open(sql_gz, "rt", encoding="utf-8", errors="ignore") as f:
                    for _ in range(20):
                        line = f.readline()
                        if "Current Database:" in line or "Database:" in line:
                            db_name = line.split(":")[-1].strip().strip("`").strip("'")
                            break
                        if "CREATE DATABASE" in line.upper():
                            m = re.search(r"CREATE DATABASE\s+`?(\w+)`?", line, re.IGNORECASE)
                            if m:
                                db_name = m.group(1)
                                break
            except:
                pass

        # 如果website.json中有数据库信息
        if not db_name and site_config.get("dbID"):
            db_name = "db_{}".format(site_config["dbID"])

        # 构建域名列表
        domainlist = []
        if domains:
            for d in domains:
                domain_name_item = d.get("domain", "")
                if not domain_name_item:
                    continue
                # domains 中 domain 和 port 是分开的（如 {"domain": "rewhtytyk.com", "port": 443}）
                # primaryDomain 可能带端口（如 "rewhtytyk.com:443"）
                # 拼接 domain:port 进行比较，排除主域名
                domain_item_port = d.get("port")
                if domain_item_port and domain_item_port != 80:
                    domain_with_port = "{}:{}".format(domain_name_item, domain_item_port)
                else:
                    domain_with_port = domain_name_item
                if domain_with_port != primary_domain:
                    domainlist.append(domain_with_port)

        # 冲突检测
        conflicts = self._detect_site_conflicts(primary_domain, php_version, domainlist)

        website_info = {
            "domain": primary_domain,
            "port": port,
            "domainlist": domainlist,
            "php_version": php_version,
            "root_dir": "/www/wwwroot/{}".format(primary_domain.replace(":", "_")),
            "has_ssl": bool(
                site_config.get("webSiteSSLId", 0) > 0
                or (site_config.get("webSiteSSL") and site_config["webSiteSSL"].get("id", 0) > 0)
            ),
            "conflicts": conflicts,
        }

        databases = []
        if sql_gz and db_name:
            db_conflict = self._detect_database_conflicts(db_name)
            databases.append({
                "name": db_name,
                "type": db_type or "mysql",
                "conflict": db_conflict,
                "db_user": db_name[:16] if len(db_name) > 16 else db_name,
                "db_password": public.md5(str(os.urandom(16)))[:16]
            })

        # 存储解析路径供后续restore使用
        self._parsed_data = {
            "file_path": file_path,
            "extract_root": extract_root,
            "website_json": website_json,
            "web_tar": web_tar,
            "sql_gz": sql_gz,
            "conf_file": conf_file,
        }

        return {
            "websites": [website_info],
            "databases": databases,
            "env": self.detect_env()
        }

    def _parse_amh(self, file_path):
        """解析AMH备份文件"""
        # AMH备份文件后缀可能是 .tar.gz.amh，但实际是标准的gzip tar
        # 尝试直接解压
        try:
            extract_root = self._extract_tar(file_path)
        except tarfile.ReadError:
            # 尝试去掉.amh后缀
            temp_copy = self.temp_dir + "archive.tar.gz"
            shutil.copy2(file_path, temp_copy)
            extract_root = self._extract_tar(temp_copy)

        # 查找网站目录结构
        wwwroot = os.path.join(extract_root, "wwwroot")
        websites = []
        databases = []

        if not os.path.exists(wwwroot):
            return {"websites": [], "databases": []}

        # 遍历 lnmpXX 目录
        for lnmp_name in os.listdir(wwwroot):
            lnmp_path = os.path.join(wwwroot, lnmp_name)
            if not os.path.isdir(lnmp_path):
                continue

            domain_dir = os.path.join(lnmp_path, "domain")
            vhost_dir = os.path.join(lnmp_path, "vhost")
            etc_dir = os.path.join(lnmp_path, "etc")

            # 解析 etc/main.conf 获取PHP版本
            php_version = "00"
            main_conf_path = os.path.join(etc_dir, "main.conf")
            if os.path.exists(main_conf_path):
                main_conf = public.ReadFile(main_conf_path) or ""
                for line in main_conf.split("\n"):
                    line = line.strip()
                    if "php-generic-" in line:
                        php_ver_match = re.search(r"php-generic-(\d+)\.(\d+)", line)
                        if php_ver_match:
                            php_version = php_ver_match.group(1) + php_ver_match.group(2)
                        break
                    elif "php-" in line:
                        php_ver_match = re.search(r"php-(\d+)\.(\d+)", line)
                        if php_ver_match:
                            php_version = php_ver_match.group(1) + php_ver_match.group(2)
                        break

            # 遍历 domain 下的每个站点（按IP或域名）
            if os.path.exists(domain_dir):
                for site_item in os.listdir(domain_dir):
                    site_path = os.path.join(domain_dir, site_item)

                    web_dir = os.path.join(site_path, "web")
                    if not os.path.isdir(web_dir):
                        continue

                    # 查找对应 vhost 配置
                    vhost_conf = None
                    if os.path.exists(vhost_dir):
                        for vf in os.listdir(vhost_dir):
                            if vf.startswith(site_item) and vf.endswith(".conf"):
                                vhost_conf = os.path.join(vhost_dir, vf)
                                break

                    # 从vhost配置中提取信息
                    port = 80
                    server_name = site_item
                    root_dir = "/www/wwwroot/{}".format(site_item)
                    nginx_conf_content = None

                    if vhost_conf:
                        nginx_conf_content = public.ReadFile(vhost_conf)
                        if nginx_conf_content:
                            port_m = re.search(r"listen\s+(\d+)", nginx_conf_content)
                            if port_m:
                                port = int(port_m.group(1))
                            name_m = re.search(r"server_name\s+(.+?)\s*;", nginx_conf_content)
                            if name_m:
                                all_names = name_m.group(1).split()
                                if all_names and all_names[0] != '_':
                                    server_name = all_names[0]
                            root_m = re.search(r"root\s+(\S+);", nginx_conf_content)
                            if root_m:
                                root_dir = "/www/wwwroot/{}".format(server_name)


                    # 检测SSL证书目录（wwwroot/{lnmp}/etc/{domain}-ssl-ssl/）
                    has_ssl = False
                    amh_ssl_dir = None
                    if os.path.exists(etc_dir):
                        ssl_dir_name = server_name + "-ssl-ssl"
                        ssl_candidate = os.path.join(etc_dir, ssl_dir_name)
                        public.print_log("检查SSL目录: {}".format(ssl_candidate))
                        if os.path.isdir(ssl_candidate):
                            has_ssl = True
                            amh_ssl_dir = ssl_candidate

                    # 冲突检测
                    amh_domainlist = [d for d in all_names[1:]] if name_m and all_names and all_names[0] != '_' else []
                    conflicts = self._detect_site_conflicts(server_name, php_version, amh_domainlist)

                    websites.append({
                        "domain": server_name,
                        "port": port,
                        "php_version": php_version if php_version != "00" else None,
                        "root_dir": root_dir,
                        "conflicts": conflicts,
                        "domainlist": [d for d in all_names[1:]] if name_m and all_names and all_names[0] != '_' else [],
                        "has_ssl": has_ssl,
                        "_amh_web_dir": web_dir,
                        "_amh_ssl_dir": amh_ssl_dir,
                    })

        # 查找数据库（移出lnmp循环避免重复，查找所有非MySQL系统库的.sql文件）
        module_data_dir = os.path.join(extract_root, "module-data")
        mysql_system_dbs = {"mysql", "performance_schema", "information_schema", "sys"}
        if os.path.exists(module_data_dir):
            for md_item in os.listdir(module_data_dir):
                if "mysql" not in md_item.lower() or "generic" not in md_item.lower():
                    continue
                data_dir = os.path.join(module_data_dir, md_item, "data")
                if not os.path.isdir(data_dir):
                    continue
                for sql_file in os.listdir(data_dir):
                    if not sql_file.endswith(".sql"):
                        continue
                    db_name = sql_file[:-4]  # 去掉 .sql 后缀
                    if db_name.lower() in mysql_system_dbs:
                        continue
                    db_conflict = self._detect_database_conflicts(db_name)
                    databases.append({
                        "name": db_name,
                        "type": "mysql",
                        "conflict": db_conflict,
                        "db_user": db_name[:16] if len(db_name) > 16 else db_name,
                        "db_password": public.md5(str(os.urandom(16)))[:16]
                    })

        return {"websites": websites, "databases": databases, "env": self.detect_env()}

    def _get_dir_size(self, dir_path):
        """获取目录大小的可读格式"""
        total = 0
        try:
            for dirpath, dirnames, filenames in os.walk(dir_path):
                for f in filenames:
                    fp = os.path.join(dirpath, f)
                    try:
                        total += os.path.getsize(fp)
                    except:
                        pass
        except:
            return "未知"
        if total < 1024:
            return "{} B".format(total)
        elif total < 1024 * 1024:
            return "{:.1f} KB".format(total / 1024)
        elif total < 1024 * 1024 * 1024:
            return "{:.1f} MB".format(total / 1024 / 1024)
        else:
            return "{:.1f} GB".format(total / 1024 / 1024 / 1024)

    def get_parsed_data(self):
        """获取解析数据（供restore使用）"""
        return getattr(self, '_parsed_data', {})
