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
import tarfile
import shutil

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

if '/www/server/panel' not in sys.path:
    sys.path.insert(0, '/www/server/panel')

import public


class SiteRestorer:
    """创建网站、恢复网站文件"""

    def restore_1panel_site(self, site_info, extract_root, log_func=print):
        """恢复1Panel站点

        :param site_info: 解析结果中的网站信息
        :param extract_root: 备份文件解压根目录
        :param log_func: 日志函数
        :return: True/False
        """
        domain = site_info["domain"]
        root_dir = site_info["root_dir"]
        port = site_info.get("port", 80)
        php_version = site_info.get("php_version")

        # 查找 web.tar.gz
        web_tar = None
        for f in os.listdir(extract_root):
            if f.endswith(".web.tar.gz"):
                web_tar = os.path.join(extract_root, f)
                break

        # 1. 创建网站
        log_func("正在创建网站: {}".format(domain))
        try:
            self._create_site(domain, root_dir, port, php_version, site_info.get("domainlist"))
            log_func("网站创建成功: {}".format(domain))
        except Exception as e:
            log_func("网站创建失败: {} - {}".format(domain, str(e)))
            return False

        # 2. 恢复网站文件
        if web_tar:
            log_func("正在恢复网站文件...")
            try:
                self._restore_1panel_files(web_tar, root_dir)
                log_func("网站文件恢复完成")
            except Exception as e:
                log_func("网站文件恢复异常（不影响后续操作）: {}".format(str(e)))

        # 3. 开启SSL（从web.tar.gz中读取证书直接调用SetSSL）
        if site_info.get("has_ssl") and web_tar:
            log_func("检测到SSL证书，正在开启SSL...")
            if self._enable_ssl(domain, web_tar, log_func):
                log_func("SSL开启成功")
            else:
                log_func("SSL开启失败，但网站已创建成功")

        return True

    def restore_amh_site(self, site_info, extract_root=None, log_func=print):
        """恢复AMH站点

        :param site_info: 解析结果中的网站信息（含 _amh_web_dir 字段）
        :param extract_root: 备份文件解压根目录（用于查找SSL证书）
        :param log_func: 日志函数
        :return: True/False
        """
        domain = site_info["domain"]
        root_dir = site_info["root_dir"]
        port = site_info.get("port", 80)
        php_version = site_info.get("php_version")
        amh_web_dir = site_info.get("_amh_web_dir")

        # 1. 创建网站
        log_func("正在创建网站: {}".format(domain))
        try:
            self._create_site(domain, root_dir, port, php_version, site_info.get("domainlist"))
            log_func("网站创建成功: {}".format(domain))
        except Exception as e:
            log_func("网站创建失败: {} - {}".format(domain, str(e)))
            return False

        # 2. 复制网站文件
        if amh_web_dir and os.path.exists(amh_web_dir):
            log_func("正在复制网站文件...")
            public.ExecShell("cp -rpa {}/* {}".format(amh_web_dir, root_dir))
            try:
                public.set_permissions(root_dir, 0o755)
            except:
                pass
            try:
                public.set_ownership(root_dir, "www")
            except:
                pass
            log_func("网站文件复制完成")
        else:
            log_func("未找到网站文件目录: {}".format(amh_web_dir))

        # 3. 开启SSL
        if site_info.get("has_ssl") and extract_root:
            log_func("检测到SSL证书，正在开启SSL...")
            if self._enable_amh_ssl(domain, site_info, extract_root, log_func):
                log_func("SSL开启成功")
            else:
                log_func("SSL开启失败，但网站已创建成功")

        return True

    def _create_site(self, domain, path, port=80, php_version=None, domainlist=None):
        """调用 panelSite.AddSite 创建网站"""
        if not os.path.exists(path):
            os.makedirs(path, exist_ok=True)

        import panelSite
        site = panelSite.panelSite()

        webname = json.dumps({
            "domain": domain,
            "domainlist": domainlist or [],
            "count": 0
        })

        get_params = public.to_dict_obj({
            "webname": webname,
            "path": path,
            "version": php_version or "00",
            "port": str(port),
            "type": "PHP",
            "type_id": 0,
            "project_type": "PHP",
            "ps": "从备份文件恢复",
            "ftp": False,
            "sql": False
        })

        result = site.AddSite(get_params)
        if isinstance(result, dict):
            # AddSite 成功返回 {'siteStatus': True, 'siteId': ...}（无 status 键）
            # 失败返回 {'status': False, 'msg': '...'}（有 status 键）
            if 'status' in result:
                raise Exception(result.get('msg', '创建网站失败'))
            return True
        if not result:
            raise Exception('创建网站失败: 未知错误')
        return True

    def _restore_1panel_files(self, web_tar_path, target_path):
        """解压1Panel网站文件到目标目录"""
        temp_extract = target_path + "_tmp_extract/"
        os.makedirs(temp_extract, exist_ok=True)

        try:
            with tarfile.open(web_tar_path, "r:gz") as tar:
                tar.extractall(path=temp_extract)

            # 解压后目录结构: {domain}/index/, {domain}/log/, {domain}/ssl/
            extracted_items = os.listdir(temp_extract)
            domain_folder = None
            for item in extracted_items:
                if os.path.isdir(os.path.join(temp_extract, item)) and not item.startswith("."):
                    domain_folder = item
                    break

            if domain_folder:
                index_dir = os.path.join(temp_extract, domain_folder, "index")
                if os.path.exists(index_dir):
                    public.ExecShell("cp -rpa {}/* {}".format(index_dir, target_path))
        finally:
            if os.path.exists(temp_extract):
                shutil.rmtree(temp_extract, ignore_errors=True)

        # 设置权限（忽略.user.ini等特殊文件的错误）
        try:
            public.set_permissions(target_path, 0o755)
        except:
            pass
        try:
            public.set_ownership(target_path, "www")
        except:
            pass

    def _enable_ssl(self, domain, web_tar_path, log_func=print):
        """从web.tar.gz中读取证书并调用SetSSL开启SSL

        :param domain: 域名
        :param web_tar_path: web.tar.gz 路径
        :param log_func: 日志函数
        :return: True/False
        """
        temp_extract = "/tmp/restore_other_panel_ssl_{}/".format(domain)
        os.makedirs(temp_extract, exist_ok=True)
        try:
            with tarfile.open(web_tar_path, "r:gz") as tar:
                tar.extractall(path=temp_extract)

            extracted_items = os.listdir(temp_extract)
            domain_folder = None
            for item in extracted_items:
                if os.path.isdir(os.path.join(temp_extract, item)) and not item.startswith("."):
                    domain_folder = item
                    break

            if not domain_folder:
                log_func("无法找到域名目录")
                return False

            ssl_dir = os.path.join(temp_extract, domain_folder, "ssl")
            if not os.path.exists(ssl_dir):
                log_func("未找到ssl目录")
                return False

            cert_file = os.path.join(ssl_dir, "fullchain.pem")
            key_file = os.path.join(ssl_dir, "privkey.pem")

            if not os.path.exists(cert_file) or not os.path.exists(key_file):
                log_func("证书文件不完整")
                return False

            csr = public.ReadFile(cert_file)
            key = public.ReadFile(key_file)
            if not csr or not key:
                log_func("证书文件读取失败")
                return False

            siteName = domain
            if ":" in domain:
                if domain.rsplit(":", 1)[1].isdigit():
                    siteName = domain.rsplit(":", 1)[0]
                    port = domain.rsplit(":", 1)[1]
                    site = public.M("sites").where("name=? or name=?", (siteName+"_"+port, siteName)).find()
                    if site:
                        siteName = site["name"]

            import panelSite
            site = panelSite.panelSite()
            get_params = public.to_dict_obj({
                "siteName": siteName,
                "key": key,
                "csr": csr,
            })
            result = site.SetSSL(get_params)
            if isinstance(result, dict) and result.get("status"):
                log_func("SSL证书配置成功")
                return True
            else:
                msg = result.get("msg", "未知错误") if isinstance(result, dict) else str(result)
                log_func("SSL证书配置失败: {}, site: {}".format(msg, siteName))
                return False
        except Exception as e:
            log_func("SSL配置异常: {}".format(str(e)))
            return False
        finally:
            if os.path.exists(temp_extract):
                shutil.rmtree(temp_extract, ignore_errors=True)

    def _enable_amh_ssl(self, domain, site_info, extract_root, log_func=print):
        """从AMH备份中读取证书并调用SetSSL开启SSL

        :param domain: 域名
        :param site_info: 网站信息（含 _amh_ssl_dir 路径）
        :param extract_root: 备份文件解压根目录
        :param log_func: 日志函数
        :return: True/False
        """
        # 优先使用解析时记录的SSL路径，若不存在则通过extract_root构造
        ssl_dir = site_info.get("_amh_ssl_dir")
        if ssl_dir and not os.path.exists(ssl_dir):
            ssl_dir = None

        if not ssl_dir and extract_root:
            # 在重新解压的目录中查找 ssl 证书目录
            wwwroot_path = os.path.join(extract_root, "wwwroot")
            if os.path.exists(wwwroot_path):
                ssl_dir_name = domain + "-ssl-ssl"
                for lnmp_name in os.listdir(wwwroot_path):
                    etc_path = os.path.join(wwwroot_path, lnmp_name, "etc")
                    if not os.path.isdir(etc_path):
                        continue
                    ssl_candidate = os.path.join(etc_path, ssl_dir_name)
                    if os.path.isdir(ssl_candidate):
                        ssl_dir = ssl_candidate
                        log_func("找到SSL证书目录: {}".format(ssl_dir))
                        break

        if not ssl_dir or not os.path.exists(ssl_dir):
            log_func("未找到SSL证书目录")
            return False

        # AMH证书文件命名: {domain}-ssl.{key|crt}
        cert_file = os.path.join(ssl_dir, "{}-ssl.crt".format(domain))
        key_file = os.path.join(ssl_dir, "{}-ssl.key".format(domain))

        if not os.path.exists(cert_file) or not os.path.exists(key_file):
            log_func("证书文件不完整，缺少: {} 或 {}".format(cert_file, key_file))
            return False

        csr = public.ReadFile(cert_file)
        key = public.ReadFile(key_file)
        if not csr or not key:
            log_func("证书文件读取失败")
            return False

        import panelSite
        site = panelSite.panelSite()
        get_params = public.to_dict_obj({
            "siteName": domain,
            "key": key,
            "csr": csr,
        })
        result = site.SetSSL(get_params)
        if isinstance(result, dict) and result.get("status"):
            log_func("SSL证书配置成功")
            return True
        else:
            msg = result.get("msg", "未知错误") if isinstance(result, dict) else str(result)
            log_func("SSL证书配置失败: {}".format(msg))
            return False
