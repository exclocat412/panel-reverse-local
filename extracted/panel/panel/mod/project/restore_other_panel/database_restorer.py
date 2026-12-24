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

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

if '/www/server/panel' not in sys.path:
    sys.path.insert(0, '/www/server/panel')

import public


class DatabaseRestorer:
    """创建数据库、导入SQL"""

    @staticmethod
    def create_database(db_name, log_func=print, db_user=None, db_password=None):
        """创建MySQL数据库

        :param db_name: 数据库名
        :param log_func: 日志函数
        :param db_user: 指定数据库用户名（可选）
        :param db_password: 指定数据库密码（可选）
        :return: True/False
        """
        import database
        if not db_user:
            db_user = db_name[:16] if len(db_name) > 16 else db_name
        if not db_password:
            db_password = public.md5(str(os.urandom(16)))[:16]

        get_params = public.to_dict_obj({
            "name": db_name,
            "db_user": db_user,
            "password": db_password,
            "codeing": "utf8mb4",
            "address": "127.0.0.1",
            "ps": "从备份文件导入",
            "sid": 0
        })

        try:
            result = database.database().AddDatabase(get_params)
            if result and result.get('status'):
                log_func("数据库创建成功: {} (用户: {})".format(db_name, db_user))
                return True
            else:
                log_func("数据库创建失败: {} - {}".format(db_name, result.get('msg', '未知错误')))
                return False
        except Exception as e:
            log_func("数据库创建异常: {} - {}".format(db_name, str(e)))
            return False

    @staticmethod
    def import_sql(db_name, sql_gz_path, log_func=print):
        """导入SQL文件到数据库

        :param db_name: 目标数据库名
        :param sql_gz_path: SQL文件的gzip压缩包路径
        :param log_func: 日志函数
        :return: True/False
        """
        if not os.path.exists(sql_gz_path):
            log_func("SQL文件不存在: {}".format(sql_gz_path))
            return False

        try:
            db_password = public.M("config").where("id=?", (1,)).getField("mysql_root")
        except:
            db_password = ""

        mysql_bin = public.get_mysql_bin()

        log_func("正在导入SQL到数据库: {}".format(db_name))

        # 先解压到临时文件
        temp_sql = "/tmp/restore_other_panel_{}.sql".format(db_name)
        try:
            # 尝试gzip解压
            with gzip.open(sql_gz_path, "rb") as f_in:
                with open(temp_sql, "wb") as f_out:
                    f_out.write(f_in.read())
        except:
            # 非gzip格式，直接复制
            public.ExecShell("cp '{}' '{}'".format(sql_gz_path, temp_sql))

        # 导入SQL
        if db_password:
            cmd = '{} -u root -p"{}" {} < "{}"'.format(mysql_bin, db_password, db_name, temp_sql)
        else:
            cmd = '{} -u root {} < "{}"'.format(mysql_bin, db_name, temp_sql)

        result = public.ExecShell(cmd)

        # 清理临时文件
        if os.path.exists(temp_sql):
            os.remove(temp_sql)

        if result[1] and "ERROR" in result[1]:
            log_func("SQL导入失败: {}".format(result[1][:200]))
            return False

        log_func("SQL导入成功")
        return True
