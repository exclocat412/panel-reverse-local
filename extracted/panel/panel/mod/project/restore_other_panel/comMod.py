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

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

if '/www/server/panel' not in sys.path:
    sys.path.insert(0, '/www/server/panel')

import public
from mod.project.restore_other_panel.backup_parser import BackupParser


class main:
    def __init__(self):
        self.base_path = '/www/backup/restore_other_panel'
        self.backup_dir_1panel = self.base_path + '/backup/1panel'   # 1Panel备份上传目录
        self.backup_dir_amh = self.base_path + '/backup/amh'         # AMH备份上传目录
        self.records_dir = self.base_path + '/records'               # 解析结果存放目录

    def _panel_type_by_path(self, file_path):
        """根据文件路径推断面板类型"""
        file_path = os.path.realpath(file_path)
        if file_path.startswith(self.backup_dir_1panel):
            return "1panel"
        if file_path.startswith(self.backup_dir_amh):
            return "amh"
        return None

    def _backup_dirs(self):
        """返回所有备份目录"""
        return {"1panel": self.backup_dir_1panel, "amh": self.backup_dir_amh}

    def return_data(self, status, msg=None, error_msg=None, data=None):
        return {
            "status": status,
            "msg": msg,
            "error_msg": error_msg,
            "data": data
        }

    def _is_backup_file(self, fname):
        """判断是否为备份文件"""
        name_lower = fname.lower()
        return name_lower.endswith('.tar.gz') or name_lower.endswith('.tar.gz.amh')

    def _format_size(self, file_bytes):
        """格式化文件大小"""
        if file_bytes < 1024:
            return "{} B".format(file_bytes)
        elif file_bytes < 1024 * 1024:
            return "{:.1f} KB".format(file_bytes / 1024)
        elif file_bytes < 1024 * 1024 * 1024:
            return "{:.1f} MB".format(file_bytes / 1024 / 1024)
        else:
            return "{:.1f} GB".format(file_bytes / 1024 / 1024 / 1024)

    # ==================== 记录文件读写（按文件名一对一） ====================

    def _record_key(self, file_name):
        """根据文件名生成记录key"""
        return file_name

    def _record_path(self, file_name):
        """获取记录文件路径"""
        return os.path.join(self.records_dir, '{}.json'.format(file_name))

    def _read_record_by_file(self, file_name):
        """按文件名读取记录"""
        rpath = self._record_path(file_name)
        if not os.path.exists(rpath):
            return None
        try:
            return json.loads(public.ReadFile(rpath))
        except:
            return None

    def _save_record(self, record):
        """保存记录"""
        os.makedirs(self.records_dir, exist_ok=True)
        rpath = self._record_path(record['file_name'])
        public.WriteFile(rpath, json.dumps(record, ensure_ascii=False, indent=2))

    # ==================== API: 备份列表 ====================

    def get_list(self, get):
        """扫描上传目录，返回所有备份文件及其解析/还原状态"""
        records = []

        for panel_type, backup_dir in self._backup_dirs().items():
            if not os.path.exists(backup_dir):
                continue
            for fname in sorted(os.listdir(backup_dir), reverse=True):
                fpath = os.path.join(backup_dir, fname)
                if not os.path.isfile(fpath) or not self._is_backup_file(fname):
                    continue

                try:
                    file_size = self._format_size(os.path.getsize(fpath))
                except:
                    file_size = "未知"

                record = self._read_record_by_file(fname)
                if record:
                    # 更新文件路径和面板类型，确保与当前目录一致
                    record["file_path"] = fpath
                    record["file_size"] = file_size
                    record["panel_type"] = panel_type
                    # 列表不返回解析结果，需要时调 get_result / refresh_result
                    list_item = {k: v for k, v in record.items() if k != "parse_result"}
                    records.append(list_item)
                else:
                    records.append({
                        "file_name": fname,
                        "file_path": fpath,
                        "file_size": file_size,
                        "panel_type": panel_type,
                        "parsed": False,
                        "parse_result": None,
                        "restore_status": "unparsed",
                        "restore_result": None,
                        "restore_start_time": None,
                        "restore_done_time": None
                    })

        total = len(records)

        # 分页
        try:
            page = max(1, int(getattr(get, "page", 1)))
            limit = max(1, min(100, int(getattr(get, "limit", 10))))
        except:
            page = 1
            limit = 10
        start = (page - 1) * limit
        end = start + limit
        page_records = records[start:end] if start < total else []

        return self.return_data(True, "获取成功", None, {
            "records": page_records,
            "total": total,
            "page": page,
            "limit": limit
        })

    # ==================== API: 解析 ====================

    def parse_backup(self, get):
        """解析备份文件，一个备份文件对应唯一一个解析结果"""
        if not hasattr(get, "file_path") or not get.file_path:
            return self.return_data(False, "参数错误，缺少file_path")

        file_path = get.file_path
        file_name = os.path.basename(file_path)

        # 从文件路径推断面板类型
        panel_type = self._panel_type_by_path(file_path)
        if not panel_type:
            # 不在标准目录中时，尝试从已有记录读取
            existing = self._read_record_by_file(file_name)
            if existing and existing.get("panel_type"):
                panel_type = existing["panel_type"]
            else:
                return self.return_data(False, "无法确定面板类型，请将备份文件放入正确的目录（backup/1panel/ 或 backup/amh/）")

        if not os.path.exists(file_path):
            return self.return_data(False, "备份文件不存在: {}".format(file_path))

        try:
            file_size = self._format_size(os.path.getsize(file_path))
        except:
            file_size = "未知"

        # 解析备份
        try:
            parser = BackupParser()
            parse_result = parser.parse(file_path, panel_type)
        except Exception as e:
            return self.return_data(False, "解析失败: {}".format(str(e)), str(e))

        # 按文件名查找已有记录，有则更新、无则新建
        existing = self._read_record_by_file(file_name)
        if existing:
            existing["parse_result"] = parse_result
            existing["parse_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
            existing["panel_type"] = panel_type
            existing["file_path"] = file_path
            existing["file_size"] = file_size
            # 不修改还原状态
            self._save_record(existing)
            return self.return_data(True, "解析成功（已更新）", None, existing)
        else:
            record = {
                "file_name": file_name,
                "file_path": file_path,
                "file_size": file_size,
                "panel_type": panel_type,
                "parse_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "parse_result": parse_result,
                "restore_status": "pending",
                "restore_result": None,
                "restore_start_time": None,
                "restore_done_time": None
            }
            self._save_record(record)
            return self.return_data(True, "解析成功", None, record)

    # ==================== API: 还原 ====================

    def restore(self, get):
        """执行还原任务（异步）"""
        if not hasattr(get, "file_name") or not get.file_name:
            return self.return_data(False, "参数错误，缺少file_name")

        file_name = get.file_name

        record = self._read_record_by_file(file_name)
        if not record:
            return self.return_data(False, "未找到 {} 的解析记录，请先解析".format(file_name))

        if not record.get("parse_result"):
            return self.return_data(False, "解析结果为空，请重新解析")

        if record.get("restore_status") == "running":
            return self.return_data(False, "该任务已在还原中")

        # 检查磁盘空间
        try:
            disk_info = public.get_disk_usage("/")
            if disk_info[2] < 100 * 1024 * 1024:
                return self.return_data(False, "磁盘空间不足，无法执行还原")
        except:
            pass

        # 检查是否有可还原的项
        parse_result = record.get("parse_result", {})
        has_available = False
        for site in parse_result.get("websites", []):
            conflicts = site.get("conflicts", {})
            has_site_conflict = (
                conflicts.get("domain_conflict", {}).get("exists")
                or conflicts.get("path_conflict", {}).get("exists")
                or conflicts.get("php_version_conflict", {}).get("exists")
            )
            if not has_site_conflict:
                has_available = True
                break
        if not has_available:
            for db in parse_result.get("databases", []):
                if not db.get("conflict", {}).get("exists"):
                    has_available = True
                    break

        if not has_available:
            return self.return_data(False, "所有项目均因冲突无法还原，请处理冲突后重试")

        # 更新状态
        record["restore_status"] = "running"
        record["restore_start_time"] = int(time.time())
        self._save_record(record)

        # 使用 subprocess.Popen 启动后台进程，start_new_session 使其完全脱离父进程
        import subprocess
        log_file = "/tmp/restore_other_panel_{}.log".format(file_name)
        with open(log_file, "w") as f:
            f.write("===== 还原任务启动 =====\n")
            subprocess.Popen(
                ["/usr/bin/btpython", "/www/server/panel/mod/project/restore_other_panel/restore_task.py", file_name],
                close_fds=True,
                stdout=f,
                stderr=subprocess.STDOUT,
                start_new_session=True
            )

        return self.return_data(True, "还原任务已启动", None, {"file_name": file_name})

    # ==================== API: 日志 ====================

    def get_log(self, get):
        """获取还原日志"""
        if not hasattr(get, "file_name") or not get.file_name:
            return self.return_data(False, "参数错误，缺少file_name")

        file_name = get.file_name
        log_file = "/tmp/restore_other_panel_{}.log".format(file_name)

        if not os.path.exists(log_file):
            return self.return_data(False, "日志文件不存在")

        try:
            log_content = public.ReadFile(log_file)
        except:
            log_content = ""

        if hasattr(get, "tail") and get.tail:
            try:
                tail_n = int(get.tail)
                lines = log_content.strip().split("\n")
                log_content = "\n".join(lines[-tail_n:])
            except:
                pass

        return self.return_data(True, "获取成功", None, log_content)

    # ==================== API: 查看还原结果 ====================

    def get_result(self, get):
        """获取指定文件的还原结果"""
        if not hasattr(get, "file_name") or not get.file_name:
            return self.return_data(False, "参数错误，缺少file_name")

        record = self._read_record_by_file(get.file_name)
        if not record:
            return self.return_data(False, "未找到 {} 的记录".format(get.file_name))

        return self.return_data(True, "获取成功", None, {
            "file_name": record["file_name"],
            "restore_status": record.get("restore_status"),
            "restore_result": record.get("restore_result"),
            "restore_start_time": record.get("restore_start_time"),
            "restore_done_time": record.get("restore_done_time"),
            "parse_result": record.get("parse_result")
        })

    # ==================== API: 刷新解析结果（重新检测冲突） ====================

    def refresh_result(self, get):
        """读取解析结果并重新检测所有冲突项，更新后返回"""
        if not hasattr(get, "file_path") or not get.file_path:
            return self.return_data(False, "参数错误，缺少file_path")
        
        file_name = os.path.basename(get.file_path)

        record = self._read_record_by_file(file_name)

        if not record or not record.get("parse_result"):
            return self.parse_backup(get)
        
        parse_result = record.get("parse_result", {})

        websites = parse_result.get("websites", [])
        databases = parse_result.get("databases", [])

        # 复用 BackupParser 的冲突检测方法
        parser = BackupParser()

        # 重新检测网站冲突
        for site in websites:
            site["conflicts"] = parser._detect_site_conflicts(
                site.get("domain", ""),
                site.get("php_version"),
                site.get("domainlist", [])
            )

        # 重新检测数据库冲突
        for db in databases:
            db["conflict"] = parser._detect_database_conflicts(db.get("name", ""))
        
        # 重新检测环境
        parse_result["env"] = parser.detect_env()

        record["parse_result"] = parse_result
        self._save_record(record)

        return self.return_data(True, "刷新成功", None, record)

    # ==================== API: 删除备份 ====================

    def delete_backup(self, get):
        """删除备份文件及对应的解析记录"""
        if not hasattr(get, "file_name") or not get.file_name:
            return self.return_data(False, "参数错误，缺少file_name")

        file_name = get.file_name
        record_path = self._record_path(file_name)

        # 在两个备份目录中查找文件
        file_path = None
        for backup_dir in [self.backup_dir_1panel, self.backup_dir_amh]:
            candidate = os.path.join(backup_dir, file_name)
            if os.path.exists(candidate):
                file_path = candidate
                break

        # 删除备份文件
        if file_path:
            try:
                os.remove(file_path)
            except Exception as e:
                return self.return_data(False, "删除备份文件失败: {}".format(str(e)))
        else:
            return self.return_data(False, "备份文件不存在: {}".format(file_name))

        # 删除解析记录
        if os.path.exists(record_path):
            try:
                os.remove(record_path)
            except Exception as e:
                pass

        return self.return_data(True, "删除成功", None, {"file_name": file_name})


    # ==================== API: 设置数据库认证信息 ====================

    def set_database_auth(self, get):
        """设置指定数据库的用户名和密码（非必填，不设置则自动生成）"""
        if not hasattr(get, "file_name") or not get.file_name:
            return self.return_data(False, "参数错误，缺少file_name")
        if not hasattr(get, "db_name") or not get.db_name:
            return self.return_data(False, "参数错误，缺少db_name")

        file_name = get.file_name
        db_name = get.db_name

        record = self._read_record_by_file(file_name)
        if not record:
            return self.return_data(False, "未找到 {} 的解析记录，请先解析".format(file_name))

        parse_result = record.get("parse_result", {})
        databases = parse_result.get("databases", [])
        found = False
        for db in databases:
            if db.get("name") == db_name:
                if hasattr(get, "db_user") and get.db_user:
                    db["db_user"] = get.db_user
                if hasattr(get, "db_password") and get.db_password:
                    db["db_password"] = get.db_password
                found = True
                break

        if not found:
            return self.return_data(False, "未找到数据库 {}".format(db_name))

        self._save_record(record)
        return self.return_data(True, "设置成功", None, {
            "file_name": file_name,
            "db_name": db_name,
            "db_user": getattr(get, "db_user", None),
            "db_password": getattr(get, "db_password", None)
        })


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print("Usage: btpython comMod.py <method> <json_params>")
        sys.exit(1)
    method_name = sys.argv[1]
    params = json.loads(sys.argv[2])
    get_params = public.to_dict_obj(params)
    com = main()
    if hasattr(com, method_name):
        result = getattr(com, method_name)(get_params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("方法 {} 不存在".format(method_name))
