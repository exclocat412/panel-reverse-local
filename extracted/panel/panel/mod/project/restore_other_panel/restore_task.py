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
import time
import tarfile
import shutil

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

if '/www/server/panel' not in sys.path:
    sys.path.insert(0, '/www/server/panel')

import public
from mod.project.restore_other_panel.site_restorer import SiteRestorer
from mod.project.restore_other_panel.database_restorer import DatabaseRestorer
from mod.project.restore_other_panel.backup_parser import BackupParser


class RestoreTask:
    """异步还原任务管理器"""

    def __init__(self):
        self.records_dir = '/www/backup/restore_other_panel/records'
        self.base_path = '/www/backup/restore_other_panel'

    def run(self, file_name):
        """执行还原任务"""
        # 日志文件
        log_file = "/tmp/restore_other_panel_{}.log".format(file_name)
        self.log_file = log_file

        def log(msg):
            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            log_line = "[{}] {}\n".format(timestamp, msg)
            with open(log_file, "a") as f:
                f.write(log_line)
            print(msg)

        log("===== 还原任务开始 =====")

        # 读取记录
        record = self._read_record(file_name)

        if not record:
            log("未找到 {} 的记录".format(file_name))
            return

        # 更新状态为 running
        record["restore_status"] = "running"
        record["restore_start_time"] = int(time.time())
        self._save_record(record)

        parse_result = record.get("parse_result", {})
        panel_type = record.get("panel_type", "")
        file_path = record.get("file_path", "")

        websites = parse_result.get("websites", [])
        databases = parse_result.get("databases", [])

        if not websites and not databases:
            log("没有可还原的数据")
            self._finish_record(file_name, "skipped", "没有可还原的数据")
            return

        # 执行还原
        temp_dir = "/tmp/restore_other_panel_{}/".format(file_name)
        extract_root = None
        all_skipped = True
        error_occurred = False

        try:
            # 重新解压备份文件
            if file_path and os.path.exists(file_path):
                os.makedirs(temp_dir, exist_ok=True)
                log("正在解压备份文件...")
                try:
                    with tarfile.open(file_path, "r:gz") as tar:
                        tar.extractall(path=temp_dir)
                    items = os.listdir(temp_dir)
                    if items:
                        # 只有一个顶层目录则使用它，多个顶层目录则用 temp_dir 作为根
                        if len(items) == 1 and os.path.isdir(os.path.join(temp_dir, items[0])):
                            extract_root = os.path.join(temp_dir, items[0])
                        else:
                            extract_root = temp_dir
                    else:
                        extract_root = temp_dir
                except tarfile.ReadError:
                    extract_root = temp_dir
                log("备份文件解压完成")

            # 重建AMH网站文件路径（解析时的临时目录已被清理）
            if panel_type == "amh" and extract_root and websites:
                wwwroot_new = os.path.join(extract_root, "wwwroot")
                if os.path.exists(wwwroot_new):
                    for site in websites:
                        old_web_dir = site.get("_amh_web_dir")
                        if old_web_dir and not os.path.exists(old_web_dir):
                            # 尝试在新的解压目录中查找匹配的网站文件
                            for lnmp in os.listdir(wwwroot_new):
                                domain_path = os.path.join(wwwroot_new, lnmp, "domain")
                                if not os.path.isdir(domain_path):
                                    continue
                                for dom_item in os.listdir(domain_path):
                                    web_candidate = os.path.join(domain_path, dom_item, "web")
                                    if not os.path.isdir(web_candidate):
                                        continue
                                    # 通过vhost配置中的server_name匹配域名
                                    vhost_path = os.path.join(wwwroot_new, lnmp, "vhost", dom_item + ".conf")
                                    if os.path.exists(vhost_path):
                                        vhost_content = public.ReadFile(vhost_path) or ""
                                        if site.get("domain", "") in vhost_content:
                                            site["_amh_web_dir"] = web_candidate
                                            log("AMH网站文件路径已更新: {}".format(web_candidate))
                                            break
                                else:
                                    continue
                                break
                else:
                    log("未找到 AMH wwwroot 目录: {}".format(wwwroot_new))

            # 还原网站
            restorer = SiteRestorer()
            parser = BackupParser()
            for site in websites:
                domain = site.get("domain", "unknown")
                conflicts = site.get("conflicts", {})

                # 复用 BackupParser 的冲突检测方法（与解析时保持一致）
                has_conflict = False
                reason = ""
                new_conflicts = parser._detect_site_conflicts(
                    domain,
                    site.get("php_version"),
                    site.get("domainlist", [])
                )

                if new_conflicts["domain_conflict"]["exists"]:
                    has_conflict = True
                    reason = new_conflicts["domain_conflict"]["msg"]
                conflicts["domain_conflict"] = new_conflicts["domain_conflict"]

                if new_conflicts["path_conflict"]["exists"]:
                    has_conflict = True
                    reason = new_conflicts["path_conflict"]["msg"]
                conflicts["path_conflict"] = new_conflicts["path_conflict"]

                if new_conflicts["php_version_conflict"]["exists"]:
                    has_conflict = True
                    reason = new_conflicts["php_version_conflict"]["msg"]
                conflicts["php_version_conflict"] = new_conflicts["php_version_conflict"]

                if has_conflict:
                    log("跳过网站 {}: {}".format(domain, reason))
                    site["_restore_status"] = "skipped"
                    site["_restore_msg"] = reason
                    continue

                all_skipped = False
                try:
                    if panel_type == "1panel":
                        result = restorer.restore_1panel_site(site, extract_root, log)
                    elif panel_type == "amh":
                        result = restorer.restore_amh_site(site, extract_root, log)
                    else:
                        log("不支持的面板类型: {}".format(panel_type))
                        site["_restore_status"] = "failed"
                        site["_restore_msg"] = "不支持的面板类型"
                        continue

                    if result:
                        site["_restore_status"] = "completed"
                        site["_restore_msg"] = "还原成功"
                        log("网站还原成功: {}".format(domain))
                    else:
                        site["_restore_status"] = "failed"
                        site["_restore_msg"] = "还原失败"
                        log("网站还原失败: {}".format(domain))
                except Exception as e:
                    site["_restore_status"] = "failed"
                    site["_restore_msg"] = str(e)
                    error_occurred = True
                    log("网站还原异常: {} - {}".format(domain, str(e)))

            # 还原数据库
            db_restorer = DatabaseRestorer()
            for db_info in databases:
                db_name = db_info.get("name", "")

                # 还原时实时检测数据库冲突（复用 BackupParser 方法）
                db_conflict_info = parser._detect_database_conflicts(db_name)
                db_conflict = db_conflict_info["exists"]

                if db_conflict:
                    log("跳过数据库 {}: {}".format(db_name, db_conflict_info["msg"]))
                    db_info["_restore_status"] = "skipped"
                    db_info["_restore_msg"] = db_conflict_info["msg"]
                    continue

                sql_path = db_info.get("_sql_path")
                # 如果记录的路径不存在（解析时临时目录已被清理），清空以便走fallback查找
                if sql_path and not os.path.exists(sql_path):
                    sql_path = None

                all_skipped = False

                # 查找SQL文件路径（1Panel）
                if not sql_path and panel_type == "1panel" and extract_root:
                    for f in os.listdir(extract_root):
                        if f.endswith(".sql.gz"):
                            sql_path = os.path.join(extract_root, f)
                            break

                # 查找SQL文件路径（AMH，解析时记录的路径已被清理）
                if not sql_path and panel_type == "amh" and extract_root:
                    module_data_path = os.path.join(extract_root, "module-data")
                    if os.path.exists(module_data_path):
                        for md_item in os.listdir(module_data_path):
                            if "mysql" in md_item.lower() and "generic" in md_item.lower():
                                data_dir = os.path.join(module_data_path, md_item, "data")
                                if os.path.isdir(data_dir):
                                    for sql_file in os.listdir(data_dir):
                                        if sql_file.endswith(".sql") and sql_file[:-4] == db_name:
                                            sql_path = os.path.join(data_dir, sql_file)
                                            break
                                break

                try:
                    # 创建数据库
                    created = db_restorer.create_database(
                        db_name, log,
                        db_user=db_info.get("db_user"),
                        db_password=db_info.get("db_password")
                    )
                    if not created:
                        db_info["_restore_status"] = "failed"
                        db_info["_restore_msg"] = "数据库创建失败"
                        continue

                    # 导入SQL
                    if sql_path and os.path.exists(sql_path):
                        imported = db_restorer.import_sql(db_name, sql_path, log)
                        if imported:
                            db_info["_restore_status"] = "completed"
                            db_info["_restore_msg"] = "数据库还原成功"
                            log("数据库还原成功: {}".format(db_name))
                        else:
                            db_info["_restore_status"] = "failed"
                            db_info["_restore_msg"] = "SQL导入失败"
                            log("数据库SQL导入失败: {}".format(db_name))
                    else:
                        db_info["_restore_status"] = "completed"
                        db_info["_restore_msg"] = "数据库已创建（无SQL文件）"
                        log("数据库已创建: {}（无SQL文件）".format(db_name))
                except Exception as e:
                    db_info["_restore_status"] = "failed"
                    db_info["_restore_msg"] = str(e)
                    error_occurred = True
                    log("数据库还原异常: {} - {}".format(db_name, str(e)))

        except Exception as e:
            log("还原过程异常: {}".format(str(e)))
            error_occurred = True
        finally:
            # 清理临时目录
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir, ignore_errors=True)
            log("临时目录已清理")

        # 更新最终状态
        if error_occurred:
            self._finish_record(file_name, "failed", "还原过程发生异常")
        elif all_skipped:
            self._finish_record(file_name, "skipped", "所有项目均因冲突跳过")
        else:
            self._finish_record(file_name, "completed", "还原完成")

        log("===== 还原任务结束 =====")

    def _finish_record(self, file_name, status, result_msg):
        """更新还原记录状态"""
        record = self._read_record(file_name)
        if record:
            record["restore_status"] = status
            record["restore_result"] = result_msg
            record["restore_done_time"] = int(time.time())
            self._save_record(record)

    def _read_record(self, file_name):
        """读取单个解析结果文件"""
        record_path = os.path.join(self.records_dir, '{}.json'.format(file_name))
        if not os.path.exists(record_path):
            return None
        try:
            return json.loads(public.ReadFile(record_path))
        except:
            return None

    def _save_record(self, record):
        """保存单个解析结果文件"""
        os.makedirs(self.records_dir, exist_ok=True)
        record_path = os.path.join(self.records_dir, '{}.json'.format(record['file_name']))
        public.WriteFile(record_path, json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("Usage: btpython restore_task.py <backup_id>")
        sys.exit(1)
    backup_id = sys.argv[1]
    task = RestoreTask()
    task.run(backup_id)