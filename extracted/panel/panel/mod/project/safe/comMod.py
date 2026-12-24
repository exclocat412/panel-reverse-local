# coding: utf-8

import ipaddress
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import public


class main:
    PROTECT_TIME_FILE = "/www/server/panel/data/safeCloud/install_time.pl"
    REPORT_DIR = "/www/server/panel/data/security_reports"
    """聚合面板本机及节点的安全风险数据。"""

    WARNING_FILE = "/www/server/panel/data/warning/resultresult.json"
    HIDS_DB_FILE = "/www/server/panel/data/bt_hids.db"
    MALWARE_LOG_DIR = "/www/server/panel/data/safeCloud/log"
    VIRUS_RULES_DIR = "/www/server/panel/data/safeCloud/rules"
    WEB_BASIC_SCAN_RESULT_FILE = "/www/server/panel/data/safeCloud/webbasic_scan_result.json"
    PANEL_LOGIN_DB_FILE = "/www/server/panel/data/db/client_info.db"
    SAFE_DETECT_FILE = "/www/server/panel/data/safe_detect.json"
    LAST_SCAN_FILE = "/www/server/panel/data/safeCloud/last_scan.json"
    RISK_HISTORY_FILE = "/www/server/panel/data/safeCloud/risk_count_history.json"
    WAF_TOTAL_DB_FILE = "/www/server/btwaf/totla_db/totla_db.db"

    DEFAULT_PAGE = 1
    DEFAULT_LIMIT = 20
    MAX_LIMIT = 100
    RISK_HISTORY_DAYS = 31
    SECURITY_REPAIR_TIMEOUT = 1800

    _HIDS_LEVELS = {
        "low": 1,
        "medium": 2,
        "high": 3,
        "serious": 4,
    }
    _MALWARE_LEVELS = {0: 1, 1: 2, 2: 3}
    _RISK_TYPES = ("首页风险", "入侵检测", "恶意文件", "网站安全风险")
    _RISK_TYPE_CODES = {
        "首页风险": "home_risk",
        "入侵检测": "intrusion_detection",
        "恶意文件": "malicious_file",
        "网站安全风险": "website_security_risk",
    }
    _TIME_FORMATS = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    )

    def get_risk_list(self, get):
        """
        @name 获取聚合安全风险列表
        @param p int 页码，默认1
        @param limit int 每页数量，默认20，最大100
        @param search str 搜索关键字，匹配表格展示字段
        @param risk_type str 风险类型英文代码，为空时返回全部
        @param risk_level int 风险等级，支持0到4，为空时返回全部
        @param node_id int 节点ID；为空时汇总全部节点，0表示本机
        @return dict 风险列表及分页信息
        """
        try:
            page = int(get.get("p", self.DEFAULT_PAGE))
        except (TypeError, ValueError):
            page = self.DEFAULT_PAGE
        page = page if page > 0 else self.DEFAULT_PAGE
        try:
            limit = int(get.get("limit", self.DEFAULT_LIMIT))
        except (TypeError, ValueError):
            limit = self.DEFAULT_LIMIT
        limit = min(limit if limit > 0 else self.DEFAULT_LIMIT, self.MAX_LIMIT)
        search = str(get.get("search", "") or "").strip().casefold()
        risk_type = str(get.get("risk_type", "") or "").strip()
        if risk_type:
            risk_type = next(
                (name for name, code in self._RISK_TYPE_CODES.items() if risk_type == code),
                "",
            )
            if not risk_type:
                return public.return_data(False, {}, error_msg="风险类型不存在")
        raw_risk_level = get.get("risk_level", "")
        risk_level_text = "" if raw_risk_level is None else str(raw_risk_level).strip()
        if risk_level_text and not re.fullmatch(r"[0-4]", risk_level_text):
            return public.return_data(False, {}, error_msg="风险等级仅支持0到4")
        risk_level = int(risk_level_text) if risk_level_text else None
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_risk_list(page, limit, search, risk_type, risk_level)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {
                    "items": [],
                    "total": 0,
                    "page": page,
                    "limit": limit,
                    "risk_type_counts": self._empty_risk_type_counts(),
                    "virus_update_time": "",
                    "risk_scan_time": "",
                })
            return self._annotate_node_response(
                self._get_remote_risk_list(node_id, page, limit, search, risk_type, risk_level),
                node_id,
                "items",
            )
        return self._annotate_node_response(
            self._get_local_risk_list(page, limit, search, risk_type, risk_level),
            0,
            "items",
            "本机节点",
        )

    def get_risk_type(self, get):
        """获取风险类型中文名称和英文代码。"""
        return public.return_data(True, dict(self._RISK_TYPE_CODES))

    def _get_all_nodes_risk_list(self, page, limit, search, risk_type, risk_level):
        items = []
        risk_type_counts = self._empty_risk_type_counts()
        virus_update_time = ""
        risk_scan_time = ""
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_risk_list(1, self.MAX_LIMIT, search, risk_type, risk_level)
                    if node_id == 0
                    else self._get_remote_risk_list(
                        node_id,
                        1,
                        self.MAX_LIMIT,
                        search,
                        risk_type,
                        risk_level,
                    )
                )
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) else {}
                if isinstance(data, dict):
                    virus_update_time = self._latest_time_text(
                        virus_update_time,
                        data.get("virus_update_time"),
                    )
                    risk_scan_time = self._latest_time_text(
                        risk_scan_time,
                        data.get("risk_scan_time"),
                    )
                    node_items = data.get("items", []) if isinstance(data.get("items", []), list) else []
                    node_counts = data.get("risk_type_counts")
                    if not isinstance(node_counts, dict):
                        node_counts = self._count_risk_types(node_items)
                    for risk_type_name in self._RISK_TYPES:
                        try:
                            risk_type_counts[risk_type_name] += max(
                                int(node_counts.get(risk_type_name, 0) or 0),
                                0,
                            )
                        except (TypeError, ValueError):
                            continue
                    if self._nodes_query_ok:
                        node_name = self._node_name(node_id)
                        for item in node_items:
                            if isinstance(item, dict):
                                item["node_name"] = node_name
                    items.extend(node_items)
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}风险列表]读取失败：{}".format(node_id, error))
                pass
        items.sort(key=lambda item: (item.get("risk_level", 0), self._sort_time_value(item.get("discovery_time"))), reverse=True)
        start = (page - 1) * limit
        return public.return_data(True, {
            "items": items[start:start + limit],
            "total": len(items),
            "page": page,
            "limit": limit,
            "risk_type_counts": risk_type_counts,
            "virus_update_time": virus_update_time,
            "risk_scan_time": risk_scan_time,
        })

    def _get_remote_risk_list(self, node_id, page, limit, search, risk_type, risk_level):
        try:
            from mod.project.node.nodeutil import ServerNode
        except Exception as error:
            # public.print_log("安全风险数据源[节点管理模块]加载失败：{}".format(error))
            return public.return_data(False, {}, error_msg="节点管理模块加载失败")

        try:
            node = ServerNode.new_by_id(node_id)
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}]信息读取失败：{}".format(node_id, error))
            return public.return_data(False, {}, error_msg="获取节点信息失败")

        if not node:
            return public.return_data(False, {}, error_msg="节点不存在")
        if getattr(node, "is_local", False):
            return self._get_local_risk_list(page, limit, search, risk_type, risk_level)

        try:
            result, error = node._request(
                "/mod/safe/com/get_risk_list",
                "",
                pdata={
                    "p": page,
                    "limit": limit,
                    "search": search,
                    "risk_type": self._RISK_TYPE_CODES.get(risk_type, ""),
                    "risk_level": "" if risk_level is None else risk_level,
                    "node_id": 0,
                },
            )
        except Exception as request_error:
            # public.print_log("安全风险数据源[节点{}]请求失败：{}".format(node_id, request_error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")

        if error:
            return public.return_data(False, {}, error_msg=error)
        if not isinstance(result, dict):
            return public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
        return self._normalize_remote_safe_response(result)

    def set_security(self, get):
        """
        @name 一键修复首页安全风险
        @param node_id int 节点ID；为空或0时修复本机，正整数表示指定节点
        @param m_name str 单个风险项名称
        @return dict 统一响应格式，data为布尔类型的修复结果
        """
        name = get.get("m_name")
        if not isinstance(name, str):
            return public.return_data(False, False, error_msg="风险项参数格式错误，m_name必须为单个字符串")
        name = name.strip()
        if not name:
            return public.return_data(False, False, error_msg="请选择需要修复的首页风险项")
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, False, error_msg=node_error)
        if node_id > 0:
            success = self._set_remote_security(node_id, name)
        else:
            success = self._set_local_security(name)
        if not success:
            return public.return_data(False, False, error_msg="首页风险修复失败")
        return public.return_data(True, True)

    @staticmethod
    def _set_local_security(name):
        """通过原安全控制器执行本机首页风险修复，并保留原接口钩子。"""
        try:
            from panelSafeController import SafeController
            args = public.to_dict_obj({
                "mod_name": "security",
                "def_name": "set_security",
                "data": {"m_name": [name]},
            })
            return main._security_repair_success(SafeController().model(args))
        except Exception as error:
            public.print_log("首页风险一键修复[本机]执行失败：{}".format(error))
            return False

    @staticmethod
    def _security_repair_success(result):
        """将原首页风险修复结果统一转换为布尔值。"""
        if isinstance(result, bool):
            return result
        if not isinstance(result, dict):
            return False
        success = result.get("success")
        if isinstance(success, list):
            return bool(success)
        if isinstance(success, bool):
            return success
        return result.get("status") is True

    def _set_remote_security(self, node_id, name):
        """代理到指定远程节点执行首页风险修复。"""
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
        except Exception as error:
            public.print_log("首页风险一键修复[节点{}]信息读取失败：{}".format(node_id, error))
            return False

        if not node:
            return False
        if getattr(node, "is_local", False):
            return self._set_local_security(name)

        original_timeout = getattr(node, "timeout", None)
        try:
            try:
                node.timeout = max(int(original_timeout or 0), self.SECURITY_REPAIR_TIMEOUT)
            except (TypeError, ValueError):
                node.timeout = self.SECURITY_REPAIR_TIMEOUT
            result, error = node._request(
                "/safe/security/set_security",
                "",
                pdata={
                    "data": json.dumps({"m_name": [name]}, ensure_ascii=False),
                },
            )
        except Exception as request_error:
            public.print_log("首页风险一键修复[节点{}]请求失败：{}".format(node_id, request_error))
            return False
        finally:
            try:
                if original_timeout is None:
                    delattr(node, "timeout")
                else:
                    node.timeout = original_timeout
            except (AttributeError, TypeError):
                pass

        if error:
            return False
        return self._security_repair_success(result)

    def get_login_records(self, get):
        """获取最近5条面板登录记录和SSH登录记录。"""
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {"panel": [], "ssh": []})
            return self._annotate_node_response(self._get_remote_login_records(node_id), node_id, "login")
        return self._get_local_login_records()

    def get_waf_attack_trend(self, get):
        """
        @name 获取近7天或30天WAF攻击趋势
        @param days int 查询天数；支持7和30，默认7
        @param node_id int 节点ID；为空时汇总全部节点，0表示本机
        @return dict 每日恶意IP数、拦截请求数及周期总数
        """
        days = self._waf_days(get)
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_waf_attack_trend(days)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {
                    "daily": self._empty_waf_daily_data(days),
                    "malicious_ip_total": 0,
                    "blocked_request_total": 0,
                })
            return self._get_remote_waf_data(node_id, "get_waf_attack_trend", {"days": days})
        return self._get_local_waf_attack_trend(days)

    def get_waf_attack_ip_top(self, get):
        """
        @name 获取近7天或30天WAF攻击IP排行
        @param days int 查询天数；支持7和30，默认7
        @param node_id int 节点ID；为空时汇总全部节点，0表示本机
        @return dict 攻击IP排行榜前10名
        """
        days = self._waf_days(get)
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_waf_attack_ip_top(days)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {"items": []})
            return self._get_remote_waf_data(node_id, "get_waf_attack_ip_top", {"days": days})
        return self._get_local_waf_attack_ip_top(days)

    def get_waf_attack_region(self, get):
        """
        @name 获取近7天或30天WAF攻击地区统计
        @param days int 查询天数；支持7和30，默认7
        @param scope string 地区范围；china表示中国省份，world表示世界国家
        @param node_id int 节点ID；为空时汇总全部节点，0表示本机
        @return dict 各地区恶意请求数量
        """
        days = self._waf_days(get)
        scope = str(get.get("scope", "china") or "china").strip().lower()
        if scope not in ("china", "world"):
            return public.return_data(False, {}, error_msg="地区范围仅支持china或world")
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_waf_attack_region(days, scope)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {"scope": scope, "items": [], "total": 0})
            return self._get_remote_waf_data(
                node_id,
                "get_waf_attack_region",
                {"days": days, "scope": scope},
            )
        return self._get_local_waf_attack_region(days, scope)

    def _get_all_nodes_waf_attack_trend(self, days):
        result = {
            "daily": self._empty_waf_daily_data(days),
            "malicious_ip_total": 0,
            "blocked_request_total": 0,
        }
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_waf_attack_trend(days)
                    if node_id == 0
                    else self._get_remote_waf_data(node_id, "get_waf_attack_trend", {"days": days})
                )
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) and response.get("status") else {}
                if not isinstance(data, dict):
                    continue
                for record_date, target in result["daily"].items():
                    source = data.get("daily", {}).get(record_date, {})
                    if not isinstance(source, dict):
                        continue
                    for key in ("malicious_ip_count", "blocked_request_count"):
                        try:
                            target[key] += max(int(source.get(key, 0) or 0), 0)
                        except (TypeError, ValueError):
                            continue
                for key in ("malicious_ip_total", "blocked_request_total"):
                    try:
                        result[key] += max(int(data.get(key, 0) or 0), 0)
                    except (TypeError, ValueError):
                        continue
            except Exception as error:
                public.print_log("WAF数据源[节点{}攻击趋势]读取失败：{}".format(node_id, error))
        return public.return_data(True, result)

    def _get_all_nodes_waf_attack_ip_top(self, days):
        merged = {}
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_waf_attack_ip_top(days)
                    if node_id == 0
                    else self._get_remote_waf_data(node_id, "get_waf_attack_ip_top", {"days": days})
                )
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) and response.get("status") else {}
                items = data.get("items", []) if isinstance(data, dict) else []
                for item in items[:10] if isinstance(items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    ip_value = self._valid_ip(item.get("ip"))
                    if not ip_value:
                        continue
                    target = merged.setdefault(ip_value, {
                        "ip": ip_value,
                        "count": 0,
                        "country": self._first_text(item.get("country")),
                        "subdivision": self._first_text(item.get("subdivision")),
                        "city": self._first_text(item.get("city")),
                    })
                    try:
                        target["count"] += max(int(item.get("count", 0) or 0), 0)
                    except (TypeError, ValueError):
                        continue
            except Exception as error:
                public.print_log("WAF数据源[节点{}攻击IP排行]读取失败：{}".format(node_id, error))
        items = sorted(merged.values(), key=lambda item: (-item["count"], item["ip"]))[:10]
        return public.return_data(True, {"items": items})

    def _get_all_nodes_waf_attack_region(self, days, scope):
        merged = {}
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_waf_attack_region(days, scope)
                    if node_id == 0
                    else self._get_remote_waf_data(
                        node_id,
                        "get_waf_attack_region",
                        {"days": days, "scope": scope},
                    )
                )
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) and response.get("status") else {}
                items = data.get("items", []) if isinstance(data, dict) else []
                for item in items if isinstance(items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    name = self._first_text(item.get("name"), "未知")
                    try:
                        merged[name] = merged.get(name, 0) + max(int(item.get("count", 0) or 0), 0)
                    except (TypeError, ValueError):
                        continue
            except Exception as error:
                public.print_log("WAF数据源[节点{}攻击地区]读取失败：{}".format(node_id, error))
        items = [{"name": name, "count": count} for name, count in merged.items()]
        items.sort(key=lambda item: (-item["count"], item["name"]))
        return public.return_data(True, {
            "scope": scope,
            "items": items,
            "total": sum(item["count"] for item in items),
        })

    def _get_remote_waf_data(self, node_id, method_name, params):
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
            if not node:
                return public.return_data(False, {}, error_msg="节点不存在")
            if getattr(node, "is_local", False):
                if method_name == "get_waf_attack_trend":
                    return self._get_local_waf_attack_trend(params["days"])
                if method_name == "get_waf_attack_ip_top":
                    return self._get_local_waf_attack_ip_top(params["days"])
                return self._get_local_waf_attack_region(params["days"], params["scope"])
            request_data = dict(params)
            request_data["node_id"] = 0
            result, error = node._request(
                "/mod/safe/com/{}".format(method_name),
                "",
                pdata=request_data,
            )
            if error:
                return public.return_data(False, {}, error_msg=error)
            if not isinstance(result, dict):
                return public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            return self._normalize_remote_safe_response(result)
        except Exception as error:
            public.print_log("WAF数据源[节点{}接口{}]请求失败：{}".format(node_id, method_name, error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")

    def _get_local_waf_attack_trend(self, days):
        result = {
            "daily": self._empty_waf_daily_data(days),
            "malicious_ip_total": 0,
            "blocked_request_total": 0,
        }
        try:
            start_time, end_time = self._waf_time_range(days)
            connection = self._open_waf_database()
            try:
                rows = connection.execute(
                    "SELECT substr(time_localtime,1,10) AS record_date, "
                    "COUNT(*) AS request_count, COUNT(DISTINCT ip) AS ip_count "
                    "FROM totla_log WHERE time>=? AND time<? GROUP BY record_date",
                    (start_time, end_time),
                ).fetchall()
                total_row = connection.execute(
                    "SELECT COUNT(*) AS request_count, COUNT(DISTINCT ip) AS ip_count "
                    "FROM totla_log WHERE time>=? AND time<?",
                    (start_time, end_time),
                ).fetchone()
            finally:
                connection.close()
            for row in rows:
                record = dict(row)
                record_date = record.get("record_date")
                if record_date not in result["daily"]:
                    continue
                result["daily"][record_date] = {
                    "malicious_ip_count": max(int(record.get("ip_count", 0) or 0), 0),
                    "blocked_request_count": max(int(record.get("request_count", 0) or 0), 0),
                }
            total_data = dict(total_row) if total_row else {}
            result["malicious_ip_total"] = max(int(total_data.get("ip_count", 0) or 0), 0)
            result["blocked_request_total"] = max(int(total_data.get("request_count", 0) or 0), 0)
        except Exception as error:
            public.print_log("WAF数据源[攻击趋势]读取失败：{}".format(error))
        return public.return_data(True, result)

    def _get_local_waf_attack_ip_top(self, days):
        items = []
        try:
            start_time, end_time = self._waf_time_range(days)
            connection = self._open_waf_database()
            try:
                rows = connection.execute(
                    "SELECT ip, COUNT(*) AS attack_count, MAX(ip_country) AS country, "
                    "MAX(ip_subdivisions) AS subdivision, MAX(ip_city) AS city "
                    "FROM totla_log WHERE time>=? AND time<? AND ip IS NOT NULL AND trim(ip)!='' "
                    "GROUP BY ip ORDER BY attack_count DESC, ip ASC LIMIT 10",
                    (start_time, end_time),
                ).fetchall()
            finally:
                connection.close()
            for row in rows:
                data = dict(row)
                ip_value = self._valid_ip(data.get("ip"))
                if not ip_value:
                    continue
                items.append({
                    "ip": ip_value,
                    "count": max(int(data.get("attack_count", 0) or 0), 0),
                    "country": self._first_text(data.get("country")),
                    "subdivision": self._first_text(data.get("subdivision")),
                    "city": self._first_text(data.get("city")),
                })
        except Exception as error:
            public.print_log("WAF数据源[攻击IP排行]读取失败：{}".format(error))
        return public.return_data(True, {"items": items})

    def _get_local_waf_attack_region(self, days, scope):
        items = []
        try:
            start_time, end_time = self._waf_time_range(days)
            connection = self._open_waf_database()
            try:
                if scope == "china":
                    rows = connection.execute(
                        "SELECT COALESCE(NULLIF(trim(ip_subdivisions),''), "
                        "NULLIF(trim(ip_city),''), '未知') AS region_name, COUNT(*) AS request_count "
                        "FROM totla_log WHERE time>=? AND time<? AND "
                        "(ip_country IN ('中国','中国大陆','中华人民共和国') "
                        "OR lower(ip_country) IN ('china','cn')) "
                        "GROUP BY region_name ORDER BY request_count DESC, region_name ASC",
                        (start_time, end_time),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT COALESCE(NULLIF(trim(ip_country),''), '未知') AS region_name, "
                        "COUNT(*) AS request_count FROM totla_log WHERE time>=? AND time<? "
                        "GROUP BY region_name ORDER BY request_count DESC, region_name ASC",
                        (start_time, end_time),
                    ).fetchall()
            finally:
                connection.close()
            items = [
                {
                    "name": self._first_text(dict(row).get("region_name"), "未知"),
                    "count": max(int(dict(row).get("request_count", 0) or 0), 0),
                }
                for row in rows
            ]
        except Exception as error:
            public.print_log("WAF数据源[攻击地区]读取失败：{}".format(error))
        return public.return_data(True, {
            "scope": scope,
            "items": items,
            "total": sum(item["count"] for item in items),
        })

    def _open_waf_database(self):
        if not os.path.isfile(self.WAF_TOTAL_DB_FILE):
            raise FileNotFoundError("WAF统计数据库不存在")
        database_uri = Path(os.path.abspath(self.WAF_TOTAL_DB_FILE)).as_uri() + "?mode=ro"
        connection = sqlite3.connect(database_uri, uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _waf_days(get):
        try:
            days = int(get.get("days", 7) or 7)
        except (TypeError, ValueError):
            days = 7
        return days if days in (7, 30) else 7

    @staticmethod
    def _waf_time_range(days):
        current = time.localtime(time.time())
        today_start = int(time.mktime((
            current.tm_year,
            current.tm_mon,
            current.tm_mday,
            0, 0, 0, 0, 0, -1,
        )))
        return today_start - (days - 1) * 86400, today_start + 86400

    def _empty_waf_daily_data(self, days):
        start_time, _ = self._waf_time_range(days)
        return {
            time.strftime("%Y-%m-%d", time.localtime(start_time + offset * 86400)): {
                "malicious_ip_count": 0,
                "blocked_request_count": 0,
            }
            for offset in range(days)
        }

    def get_risk_statistics(self, get):
        """获取当前风险统计及昨日变化。"""
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_risk_statistics()
        node_counts = self._risk_node_counts()
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {
                    **node_counts,
                    "pending_risk": {"total": 0, "yesterday_difference": 0},
                    "high_risk": {"high": 0, "critical": 0},
                    "today_resolved": 0,
                    "risk_count": {"critical": 0, "high": 0, "medium": 0, "low": 0},
                })
            response = self._get_remote_risk_statistics(node_id)
        else:
            response = self._get_local_risk_statistics()
        if isinstance(response, dict) and isinstance(response.get("data"), dict):
            response["data"].update(node_counts)
        return response

    def _risk_node_counts(self):
        """根据节点管理的本地状态统计全量及可用节点，不请求远程接口。"""
        return {
            "total_node_count": len(self._all_node_ids(include_unavailable=True)),
            "available_node_count": len(self._all_node_ids()),
        }

    def get_risk_score(self, get):
        """获取本机、指定节点或全部节点的安全评分。"""
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_risk_score()
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, 0)
            return self._get_remote_risk_score(node_id)
        return self._get_local_risk_score()

    def get_risk_trend(self, get):
        """
        @name 获取近一周或近30天风险变化趋势
        @param node_id int 节点ID；为空时汇总全部节点，0表示本机
        @param days int 查询天数；支持7和30，默认7
        @return dict 以日期为键的风险总数及各风险等级数量
        """
        try:
            days = int(get.get("days", 7) or 7)
        except (TypeError, ValueError):
            days = 7
        if days not in (7, 30):
            days = 7
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if raw_node_id is None or raw_node_id == "":
            return self._get_all_nodes_risk_trend(days)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, self._empty_risk_trend_data(days))
            return self._get_remote_risk_trend(node_id, days)
        return self._get_local_risk_trend(days)

    def _get_all_nodes_risk_trend(self, days):
        result = self._empty_risk_trend_data(days)
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_risk_trend(days)
                    if node_id == 0
                    else self._get_remote_risk_trend(node_id, days)
                )
                if self._remote_safe_module_missing(response):
                    continue
                if not isinstance(response, dict) or not response.get("status"):
                    continue
                node_data = response.get("data", {})
                if not isinstance(node_data, dict):
                    continue
                for record_date, target_record in result.items():
                    node_record = node_data.get(record_date, {})
                    if not isinstance(node_record, dict):
                        continue
                    for key in ("critical", "high", "low", "medium", "total", "resolved"):
                        try:
                            target_record[key] += max(int(node_record.get(key, 0) or 0), 0)
                        except (TypeError, ValueError):
                            continue
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}风险趋势]读取失败：{}".format(node_id, error))
                pass
        return public.return_data(True, result)

    def _get_remote_risk_trend(self, node_id, days):
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
            if not node:
                return public.return_data(False, {}, error_msg="节点不存在")
            if getattr(node, "is_local", False):
                return self._get_local_risk_trend(days)
            result, error = node._request(
                "/mod/safe/com/get_risk_trend",
                "",
                pdata={"node_id": 0, "days": days},
            )
            if error:
                return public.return_data(False, {}, error_msg=error)
            if not isinstance(result, dict):
                return public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            return self._normalize_remote_safe_response(result)
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}风险趋势]请求失败：{}".format(node_id, error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")

    def _get_local_risk_trend(self, days):
        try:
            history = self._load_risk_history()
            result = self._empty_risk_trend_data(days)
            today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
            for current_date in result:
                if current_date == today:
                    continue
                record = history.get(current_date)
                if record is not None:
                    result[current_date] = {
                        "critical": record["critical"],
                        "high": record["high"],
                        "low": record["low"],
                        "medium": record["medium"],
                        "total": record["total"],
                    }
            try:
                result[today] = self._current_pending_risk_record()
            except Exception as error:
                # public.print_log("安全风险数据源[今日实时风险趋势]读取失败：{}".format(error))
                pass
            for current_date in result:
                current_total = result[current_date]["total"]
                previous_date = time.strftime(
                    "%Y-%m-%d",
                    time.localtime(time.mktime(time.strptime(current_date, "%Y-%m-%d")) - 86400),
                )
                # 只使用真实历史记录计算，缺失日期补零但不制造虚假的差值。
                previous_record = history.get(previous_date)
                previous_total = previous_record.get("total") if isinstance(previous_record, dict) else None
                result[current_date]["resolved"] = (
                    max(previous_total - current_total, 0)
                    if previous_total is not None else 0
                )
            return public.return_data(True, result)
        except Exception as error:
            # public.print_log("安全风险数据源[风险变化趋势]读取失败：{}".format(error))
            return public.return_data(True, {})

    @staticmethod
    def _empty_risk_trend_record():
        return {"critical": 0, "high": 0, "low": 0, "medium": 0, "total": 0, "resolved": 0}

    def _empty_risk_trend_data(self, days):
        today_timestamp = time.time()
        return {
            time.strftime(
                "%Y-%m-%d",
                time.localtime(today_timestamp - offset * 86400),
            ): self._empty_risk_trend_record()
            for offset in range(days - 1, -1, -1)
        }

    def _get_all_nodes_risk_statistics(self):
        result = {
            **self._risk_node_counts(),
            "pending_risk": {"total": 0, "yesterday_difference": 0},
            "high_risk": {"high": 0, "critical": 0},
            "today_resolved": 0,
            "risk_count": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        }
        for node_id in self._all_node_ids():
            try:
                response = (
                    self._get_local_risk_statistics()
                    if node_id == 0
                    else self._get_remote_risk_statistics(node_id)
                )
                if self._remote_safe_module_missing(response):
                    continue
                if not isinstance(response, dict) or not response.get("status"):
                    continue
                data = response.get("data", {})
                if not isinstance(data, dict):
                    continue
                self._merge_risk_statistics(result, data)
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}风险统计]读取失败：{}".format(node_id, error))
                pass
        return public.return_data(True, result)

    def _get_all_nodes_risk_score(self):
        scores = []
        for node_id in self._all_node_ids():
            score = 0
            pending_risk_count = 0
            online = False
            try:
                score_response = (
                    self._get_local_risk_score()
                    if node_id == 0
                    else self._get_remote_risk_score(node_id)
                )
                if self._remote_safe_module_missing(score_response):
                    continue
                statistics_response = (
                    self._get_local_risk_statistics()
                    if node_id == 0
                    else self._get_remote_risk_statistics(node_id)
                )
                if self._remote_safe_module_missing(statistics_response):
                    continue
                score_ok = isinstance(score_response, dict) and score_response.get("status") is True
                statistics_ok = (
                    isinstance(statistics_response, dict)
                    and statistics_response.get("status") is True
                )
                online = score_ok or statistics_ok
                if score_ok:
                    try:
                        score = max(0, min(100, int(score_response.get("data", 0))))
                    except (TypeError, ValueError):
                        score = 0
                if statistics_ok:
                    try:
                        pending_risk_count = max(int(
                            statistics_response.get("data", {})
                            .get("pending_risk", {})
                            .get("total", 0)
                            or 0
                        ), 0)
                    except (TypeError, ValueError, AttributeError):
                        pending_risk_count = 0
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}安全评分]读取失败：{}".format(node_id, error))
                pass
            scores.append({
                "node_id": node_id,
                "node_name": self._node_name(node_id),
                "ip": self._node_ip(node_id),
                "score": score,
                "pending_risk_count": pending_risk_count,
                "online": online,
            })
        return public.return_data(True, scores)

    @staticmethod
    def _merge_risk_statistics(target, source):
        try:
            for key in ("total", "yesterday_difference"):
                target["pending_risk"][key] += int(source.get("pending_risk", {}).get(key, 0) or 0)
        except Exception:
            pass
        try:
            for key in ("high", "critical"):
                target["high_risk"][key] += max(int(source.get("high_risk", {}).get(key, 0) or 0), 0)
        except Exception:
            pass
        for key in ("today_resolved",):
            try:
                target[key] += max(int(source.get(key, 0) or 0), 0)
            except Exception:
                pass
        for key in ("critical", "high", "medium", "low"):
            try:
                target["risk_count"][key] += max(int(source.get("risk_count", {}).get(key, 0) or 0), 0)
            except Exception:
                pass

    def _get_remote_risk_statistics(self, node_id):
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
            if not node:
                return public.return_data(False, {}, error_msg="节点不存在")
            if getattr(node, "is_local", False):
                return self._get_local_risk_statistics()
            result, error = node._request(
                "/mod/safe/com/get_risk_statistics",
                "",
                pdata={"node_id": 0},
            )
            if error:
                return public.return_data(False, {}, error_msg=error)
            if not isinstance(result, dict):
                return public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            return self._normalize_remote_safe_response(result)
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}风险统计]请求失败：{}".format(node_id, error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")

    def _get_remote_risk_score(self, node_id):
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
            if not node:
                return public.return_data(False, {}, error_msg="节点不存在")
            if getattr(node, "is_local", False):
                return self._get_local_risk_score()
            result, error = node._request(
                "/mod/safe/com/get_risk_score",
                "",
                pdata={"node_id": 0},
            )
            if error:
                return public.return_data(False, {}, error_msg=error)
            if not isinstance(result, dict):
                return public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            return self._normalize_remote_safe_response(result)
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}安全评分]请求失败：{}".format(node_id, error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")

    def _get_local_risk_statistics(self):
        items = self._load_pending_risk_items()
        current_record = self._current_pending_risk_record(items)
        counts = {
            "critical": current_record["critical"],
            "high": current_record["high"],
            "medium": current_record["medium"],
            "low": current_record["low"],
        }

        current_total = current_record["total"]
        yesterday_total = self._safe_load_yesterday_total()
        if yesterday_total is None:
            yesterday_total = current_total

        difference = current_total - yesterday_total

        data = {
            "total_node_count": 1,
            "available_node_count": 1,
            "pending_risk": {
                "total": current_total,
                "yesterday_difference": difference,
            },
            "high_risk": {
                "high": counts["high"],
                "critical": counts["critical"],
            },
            # 按需求使用“昨日风险总数减今日风险总数”，并确保结果不小于0。
            "today_resolved": max(yesterday_total - current_total, 0),
            "risk_count": counts,
        }
        return public.return_data(True, data)

    def _get_local_risk_score(self):
        return public.return_data(
            True,
            self._calculate_risk_score(self._load_pending_risk_items()),
        )

    def _safe_load_yesterday_total(self):
        try:
            return self._load_yesterday_total()
        except Exception as error:
            # public.print_log("安全风险数据源[安全趋势]读取失败：{}".format(error))
            return None

    def _load_yesterday_total(self):
        data = self._load_risk_history()
        yesterday = time.strftime(
            "%Y-%m-%d",
            time.localtime(time.time() - 86400),
        )
        if yesterday not in data:
            return None
        return data[yesterday]["total"]

    @staticmethod
    def _normalize_risk_history_record(record):
        """验证并统一每日风险数量记录。"""
        if not isinstance(record, dict):
            return None

        result = {}
        for key in ("critical", "high", "medium", "low"):
            try:
                result[key] = max(int(record.get(key, 0) or 0), 0)
            except (TypeError, ValueError):
                result[key] = 0
        try:
            result["total"] = max(int(record.get("total", sum(result.values())) or 0), 0)
        except (TypeError, ValueError):
            result["total"] = sum(result.values())
        return {
            "total": result["total"],
            "critical": result["critical"],
            "high": result["high"],
            "medium": result["medium"],
            "low": result["low"],
            "resolved": max(int(record.get("resolved", 0) or 0), 0),
        }

    def _load_risk_history(self):
        if not os.path.isfile(self.RISK_HISTORY_FILE):
            return {}
        try:
            data = self._read_json(self.RISK_HISTORY_FILE)
        except Exception as error:
            # public.print_log("安全风险数据源[风险数量历史]读取失败：{}".format(error))
            return {}
        if not isinstance(data, dict):
            return {}
        today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
        earliest_date = time.strftime(
            "%Y-%m-%d",
            time.localtime(time.time() - (self.RISK_HISTORY_DAYS - 1) * 86400),
        )
        result = {}
        for record_date, record in data.items():
            if not isinstance(record_date, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", record_date):
                continue
            try:
                time.strptime(record_date, "%Y-%m-%d")
            except (TypeError, ValueError, OverflowError):
                continue
            if record_date < earliest_date or record_date > today:
                continue
            normalized = self._normalize_risk_history_record(record)
            if normalized is not None:
                result[record_date] = normalized
        return result

    def save_daily_risk_count(self):
        """保存当天待处理风险总数及各等级数量，只保留最近31天。"""
        try:
            current_record = self._current_pending_risk_record()
            history = self._load_risk_history()
            today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
            yesterday = time.strftime(
                "%Y-%m-%d",
                time.localtime(time.time() - 86400),
            )
            yesterday_record = history.get(yesterday)
            if isinstance(yesterday_record, dict):
                current_record["resolved"] = max(
                    yesterday_record.get("total", 0) - current_record["total"],
                    0,
                )
            history[today] = current_record
            directory = os.path.dirname(self.RISK_HISTORY_FILE)
            os.makedirs(directory, mode=0o755, exist_ok=True)
            temporary_file = self.RISK_HISTORY_FILE + ".tmp"
            with open(temporary_file, "w", encoding="utf-8") as file_object:
                json.dump(history, file_object, ensure_ascii=False, sort_keys=True)
            os.replace(temporary_file, self.RISK_HISTORY_FILE)
            return True
        except Exception as error:
            # public.print_log("安全风险数据源[风险数量快照]保存失败：{}".format(error))
            return False

    def _current_pending_risk_record(self, items=None):
        """实时统计当前待处理风险总数及各风险等级数量。"""
        if items is None:
            items = self._load_pending_risk_items()
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        level_keys = {4: "critical", 3: "high", 2: "medium", 1: "low"}
        for item in items:
            if not isinstance(item, dict):
                continue
            level = level_keys.get(item.get("risk_level"))
            if level:
                counts[level] += 1
        return {
            "critical": counts["critical"],
            "high": counts["high"],
            "low": counts["low"],
            "medium": counts["medium"],
            "total": sum(counts.values()),
            "resolved": 0,
        }

    @staticmethod
    def _risk_item_timestamp(item):
        try:
            return float(item.get("_sort_time", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            return 0

    def _calculate_risk_score(self, items):
        """按评分文档第一至三节计算；末尾示例与规则表冲突，以规则表为准。"""
        modules = {
            "首页风险": {"high": 0, "medium": 0, "total": 0, "oldest": 0},
            "入侵检测": {"high": 0, "medium": 0, "total": 0, "oldest": 0},
            "恶意文件": {"high": 0, "medium": 0, "total": 0, "oldest": 0},
            "网站安全风险": {"high": 0, "medium": 0, "total": 0, "oldest": 0},
        }
        try:
            now = time.time()
            rules = {
                "首页风险": (3, 2, 0, 1.2, 20),
                "恶意文件": (4, 2, 0, 1.0, 30),
                "网站安全风险": (3, 3, 3, 1.5, 15),
                "入侵检测": (4, 2, 0, 1.0, 15),
            }
            raw_deductions = {name: 0 for name in modules}
            aged_deductions = {name: 0 for name in modules}
            for item in items:
                if not isinstance(item, dict) or item.get("_handled", False):
                    continue
                module = modules.get(item.get("risk_type"))
                if module is None:
                    continue
                level = item.get("risk_level", 0)
                if level not in (1, 2, 3, 4):
                    continue
                module["total"] += 1
                if level in (3, 4):
                    module["high"] += 1
                elif level == 2:
                    module["medium"] += 1
                timestamp = self._risk_item_timestamp(item)
                if timestamp > 0:
                    if not module["oldest"] or timestamp < module["oldest"]:
                        module["oldest"] = timestamp
                name = item["risk_type"]
                high, medium, low, weight, _ = rules[name]
                points = (high if level in (3, 4) else medium if level == 2 else low) * weight
                age_days = (now - timestamp) / 86400 if timestamp > 0 else 0
                multiplier = 1.5 if age_days > 15 else 1.2 if age_days > 7 else 1
                raw_deductions[name] += points
                aged_deductions[name] += points * multiplier

            baseline = self._safe_load_baseline_score_data()
            module_deductions = {}
            for name, raw in raw_deductions.items():
                # 先应用模块上限，再按各风险原始扣分占比分配时间加权。
                module_deductions[name] = (
                    min(raw, rules[name][4]) * (aged_deductions[name] / raw) if raw else 0
                )
            baseline_age = (now - baseline["time"]) / 86400 if baseline["time"] > 0 else 0
            baseline_multiplier = 1.5 if baseline_age > 15 else 1.2 if baseline_age > 7 else 1
            module_deductions["服务器安全检测"] = min(
                baseline["high"] * 3 + baseline["medium"] * 2, 15
            ) * baseline_multiplier

            deduction = sum(module_deductions.values())
            baseline_risk = baseline["total"]
            if baseline_risk:
                deduction += 3
            if modules["网站安全风险"]["total"]:
                deduction += 2
            if modules["入侵检测"]["total"]:
                deduction += 1

            # 当前快照及每日数量无法证明连续无新增、基线持续达标或有效报告，证据不足不奖励。
            reward = 0
            return max(0, min(100, int(100 - deduction + reward)))
        except Exception as error:
            # public.print_log("安全风险数据源[安全评分]计算失败：{}".format(error))
            return 100

    def _safe_load_baseline_score_data(self):
        result = {"high": 0, "medium": 0, "total": 0, "time": 0}
        try:
            data = self._read_json(self.SAFE_DETECT_FILE)
            if not isinstance(data, dict):
                return result
            counts = data.get("risk_count", {})
            if isinstance(counts, dict):
                result["high"] = self._nonnegative_int(
                    counts.get("danger", counts.get("high", 0))
                )
                result["medium"] = self._nonnegative_int(
                    counts.get("warning", counts.get("middle", counts.get("medium", 0)))
                )
                result["total"] = sum(
                    self._nonnegative_int(value) for value in counts.values()
                )
            else:
                result["total"] = self._nonnegative_int(counts)
                result["high"] = result["total"]
            _, result["time"] = self._normalize_time(
                data.get("time", data.get("scan_time"))
            )
        except Exception as error:
            # public.print_log("安全风险数据源[基线评分]读取失败：{}".format(error))
            pass
        return result

    @staticmethod
    def _nonnegative_int(value):
        try:
            return max(int(value or 0), 0)
        except (TypeError, ValueError):
            return 0

    def _get_local_login_records(self):
        return public.return_data(True, {
            "panel": self._safe_load("面板登录", self._load_panel_login_records),
            "ssh": self._safe_load("SSH登录", self._load_ssh_login_records),
        })

    def _annotate_node_response(self, response, node_id, mode, node_name=None):
        if not isinstance(response, dict):
            return response
        data = response.get("data")
        if not isinstance(data, dict):
            return response
        name = node_name or self._node_name(node_id)
        keys = ["items"] if mode == "items" else ["panel", "ssh"]
        for key in keys:
            values = data.get(key, [])
            if isinstance(values, list):
                for item in values:
                    if isinstance(item, dict):
                        item["node_name"] = name
        return response

    def _get_all_nodes_login_records(self):
        merged = {"panel": [], "ssh": []}
        for node_id in self._all_node_ids():
            try:
                response = self._get_local_login_records() if node_id == 0 else self._get_remote_login_records(node_id)
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) else {}
                if isinstance(data, dict):
                    for key in merged:
                        if isinstance(data.get(key), list):
                            values = data[key]
                            if self._nodes_query_ok:
                                for item in values:
                                    if isinstance(item, dict):
                                        item["node_name"] = self._node_name(node_id)
                            merged[key].extend(values)
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}登录记录]读取失败：{}".format(node_id, error))
                pass
        for key in merged:
            merged[key].sort(key=lambda item: self._sort_time_value(item.get("login_time")), reverse=True)
            merged[key] = merged[key][:5]
        return public.return_data(True, merged)

    def get_security_overview(self, get):
        """获取WAF及面板安全概览统计。"""
        public.set_module_logs('get_security_overview', 'get_security_overview', 1)
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {
                    "waf": {"today_blocked_request_count": 0, "blocked_request_total": 0},
                    "protect_days": 0,
                    "homepage_risk": {
                        "score": 0,
                        "risk_count": 0,
                        "risk_counts": {"low": 0, "medium": 0, "high": 0, "serious": 0, "unknown": 0},
                    },
                    "website_scan": {"risk_count": 0, "scan_time": ""},
                    "baseline": {"risk_count": 0, "scan_time": ""},
                    "trojan": {"high_risk_count": 0, "scan_time": "", "scanned_file_count": 0},
                })
            try:
                from mod.project.node.nodeutil import ServerNode
                node = ServerNode.new_by_id(node_id)
                if not node:
                    return public.return_data(False, {}, error_msg="节点不存在")
                if not getattr(node, "is_local", False):
                    result, error = node._request("/mod/safe/com/get_security_overview", "", pdata={})
                    if error:
                        return public.return_data(False, {}, error_msg=error)
                    return self._normalize_remote_safe_response(result) if isinstance(result, dict) else public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}安全概览]请求失败：{}".format(node_id, error))
                return public.return_data(False, {}, error_msg="请求目标节点失败")

        data = {
            "waf": self._safe_load("WAF概览", self._load_waf_overview),
            "protect_days": self._load_protect_days(),
            "homepage_risk": self._safe_load("首页风险概览", self._load_homepage_overview),
            "website_scan": self._safe_load("网站扫描概览", self._load_website_scan_overview),
            "baseline": self._safe_load("基线检查概览", self._load_baseline_overview),
            "trojan": self._safe_load("木马检测概览", self._load_trojan_overview),
        }
        return public.return_data(True, data)

    def get_security_report(self, get):
        """调用独立报告模块，导出指定节点的 HTML 和 PDF。"""
        from mod.project.safe.report import export_report

        return export_report(self, get)

    def _get_all_nodes_security_overview(self):
        result = {
            "waf": {"today_blocked_request_count": 0, "blocked_request_total": 0},
            "homepage_risk": [],
            "website_scan": {"risk_count": 0, "scan_time": ""},
            "baseline": {"risk_count": 0, "scan_time": ""},
            "trojan": {"high_risk_count": 0, "scan_time": "", "scanned_file_count": 0},
        }
        for node_id in self._all_node_ids():
            try:
                response = self._get_local_security_overview() if node_id == 0 else self._get_remote_security_overview(node_id)
                if self._remote_safe_module_missing(response):
                    continue
                data = response.get("data", {}) if isinstance(response, dict) else {}
                home = data.get("homepage_risk") if isinstance(data, dict) else None
                if isinstance(home, dict):
                    home = dict(home)
                    if self._nodes_query_ok:
                        home["node_name"] = self._node_name(node_id)
                    result["homepage_risk"].append(home)
                self._merge_security_overview(result, data)
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}安全概览]读取失败：{}".format(node_id, error))
                pass
        return public.return_data(True, result)

    def _get_local_security_overview(self):
        return public.return_data(True, {
            "protect_days": self._load_protect_days(),
            "waf": self._safe_load("WAF概览", self._load_waf_overview),
            "homepage_risk": self._safe_load("首页风险概览", self._load_homepage_overview),
            "website_scan": self._safe_load("网站扫描概览", self._load_website_scan_overview),
            "baseline": self._safe_load("基线检查概览", self._load_baseline_overview),
            "trojan": self._safe_load("木马检测概览", self._load_trojan_overview),
        })

    def _load_protect_days(self):
        """与安全云概览共用安装时间文件，按24小时取整，至少保护1天。"""
        try:
            if not os.path.exists(self.PROTECT_TIME_FILE):
                install_time = time.time()
                os.makedirs(os.path.dirname(self.PROTECT_TIME_FILE), exist_ok=True)
                with open(self.PROTECT_TIME_FILE, "w", encoding="utf-8") as file_object:
                    file_object.write(str(install_time))
            else:
                with open(self.PROTECT_TIME_FILE, encoding="utf-8") as file_object:
                    install_time = float(file_object.read())
            return max(int((time.time() - install_time) / 86400), 1)
        except Exception as error:
            # public.print_log("安全风险数据源[累计保护天数]读取失败：{}".format(error))
            return 1

    def _get_remote_security_overview(self, node_id):
        from mod.project.node.nodeutil import ServerNode
        node = ServerNode.new_by_id(node_id)
        if not node:
            return {}
        if getattr(node, "is_local", False):
            return self._get_local_security_overview()
        result, error = node._request("/mod/safe/com/get_security_overview", "", pdata={})
        return self._normalize_remote_safe_response(result) if not error and isinstance(result, dict) else {}

    @staticmethod
    def _merge_security_overview(target, data):
        if not isinstance(data, dict):
            return
        for key in ("today_blocked_request_count", "blocked_request_total"):
            try:
                target["waf"][key] += max(int(data.get("waf", {}).get(key, 0)), 0)
            except Exception:
                pass
        for name in ("website_scan", "baseline", "trojan"):
            source = data.get(name, {})
            if not isinstance(source, dict): continue
            for key in ("risk_count", "high_risk_count", "scanned_file_count"):
                if key in source:
                    try: target[name][key] += max(int(source.get(key, 0)), 0)
                    except Exception: pass
            if source.get("scan_time") and str(source["scan_time"]) > str(target[name].get("scan_time", "")):
                target[name]["scan_time"] = str(source["scan_time"])

    def get_protection_status(self, get):
        """获取面板各项安全防护功能的开启状态。"""
        raw_node_id = get.get("node_id", "")
        node_id, node_error = self._node_id(raw_node_id)
        if node_error:
            return public.return_data(False, {}, error_msg=node_error)
        if node_id > 0:
            if self._node_online(node_id) is False:
                return public.return_data(True, {
                    "firewall": False,
                    "ssh_protection": False,
                    "system_hardening": False,
                    "tamper_protection": False,
                    "intrusion_detection": False,
                    "auto_backup": False,
                })
            try:
                from mod.project.node.nodeutil import ServerNode
                node = ServerNode.new_by_id(node_id)
                if not node:
                    return public.return_data(False, {}, error_msg="节点不存在")
                if not getattr(node, "is_local", False):
                    result, error = node._request("/mod/safe/com/get_protection_status", "", pdata={})
                    if error:
                        return public.return_data(False, {}, error_msg=error)
                    return self._normalize_remote_safe_response(result) if isinstance(result, dict) else public.return_data(False, {}, error_msg="目标节点返回数据格式错误")
            except Exception as error:
                # public.print_log("安全风险数据源[节点{}防护状态]请求失败：{}".format(node_id, error))
                return public.return_data(False, {}, error_msg="请求目标节点失败")
        data = {
            "firewall": self._safe_load("系统防火墙", self._system_firewall_status),
            "ssh_protection": self._safe_load("SSH防护", self._ssh_protection_status),
            "system_hardening": self._safe_load("系统加固", self._system_hardening_status),
            "tamper_protection": self._safe_load("防篡改", self._tamper_protection_status),
            "intrusion_detection": self._safe_load("入侵检测", self._intrusion_detection_status),
            "auto_backup": self._safe_load("自动备份", self._auto_backup_status),
        }
        return public.return_data(True, data)

    @staticmethod
    def _system_firewall_status():
        try:
            return bool(public.get_firewall_status() == 1)
        except Exception:
            return False

    def _ssh_protection_status(self):
        try:
            from safeModel.sshModel import main as ssh_model
            data = ssh_model._get_ssh_fail2ban()
            return isinstance(data, dict) and data.get("status") == 1
        except Exception:
            return False

    def _system_hardening_status(self):
        plugin_path = "/www/server/panel/plugin/syssafe"
        try:
            config = self._read_json("{}/config.json".format(plugin_path))
        except Exception as error:
            # public.print_log("安全风险数据源[系统加固配置]读取失败：{}".format(error))
            return False
        if not isinstance(config, dict) or config.get("open") is not True:
            return False
        try:
            output = public.ExecShell("bash {}/init.sh status".format(plugin_path))[0]
        except Exception as error:
            # public.print_log("安全风险数据源[系统加固状态]读取失败：{}".format(error))
            return False
        if str(output).find("already running") == -1:
            return False
        return True

    def _tamper_protection_status(self):
        # 优先检查企业级防篡改状态。
        try:
            if os.path.exists("/www/server/panel/plugin/tamper_core"):
                import PluginLoader
                state = PluginLoader.plugin_run("tamper_core", "get_service_status", public.to_dict_obj({}))
                if isinstance(state, dict):
                    if state.get("kernel_module_status") and state.get("controller_status"):
                        if self._read_json("/www/server/tamper/tamper.conf").get("status", 0) == 1:
                            return True
        except Exception:
            pass
        try:
            resp = public.ExecShell("systemctl status tamper_proof.service | grep Active")
            # 检查服务状态中是否包含未运行或启动失败标记。
            if "inactive" in resp[0] or "failed" in resp[0]:
                return False
            path = "/www/server/panel/plugin/tamper_proof_refactored/tamper/config/config.json"
            data = self._read_json(path)
            if isinstance(data, dict):
                return data.get("open", False)
        except Exception:
            pass
        return False

    def _intrusion_detection_status(self):
        if not os.path.exists("/www/server/panel/plugin/bt_hids"):
            return False
        status_file = "/www/server/panel/data/hids_data/status.pl"
        try:
            if os.path.isfile(status_file) and str(open(status_file, encoding="utf-8").read()).strip().lower() == "true":
                return True
        except Exception:
            pass
        try:
            return bool(public.ExecShell("ps aux | grep '/bt_hids/load_hids.py' | grep -v grep")[0].strip())
        except Exception:
            return False

    def _auto_backup_status(self):
        try:
            rows = public.M("crontab").select()
            if not isinstance(rows, list):
                return False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name", "") or "").lower()
                if "备份" not in name and "backup" not in name:
                    continue
                status = row.get("status", row.get("enable", 1))
                if str(status).lower() in ("0", "false", "off", "disabled"):
                    continue
                return True
        except Exception:
            pass
        return False

    def _load_waf_overview(self):
        result = {"today_blocked_request_count": 0, "blocked_request_total": 0}
        try:
            start_time, end_time = self._waf_time_range(1)
            connection = self._open_waf_database()
            try:
                row = connection.execute(
                    "SELECT COUNT(*) AS total_count, "
                    "COALESCE(SUM(CASE WHEN time>=? AND time<? THEN 1 ELSE 0 END),0) AS today_count "
                    "FROM totla_log",
                    (start_time, end_time),
                ).fetchone()
            finally:
                connection.close()
            data = dict(row) if row else {}
            result["today_blocked_request_count"] = max(int(data.get("today_count", 0) or 0), 0)
            result["blocked_request_total"] = max(int(data.get("total_count", 0) or 0), 0)
        except Exception as error:
            # public.print_log("安全风险数据源[WAF概览]读取失败：{}".format(error))
            pass
        return result

    def _load_homepage_overview(self):
        data = self._read_json(self.WARNING_FILE)
        result = {"score": 0, "risk_count": 0,
                  "risk_counts": {"low": 0, "medium": 0, "high": 0, "serious": 0, "unknown": 0}}
        if not isinstance(data, dict):
            return result
        try:
            result["score"] = int(data.get("score", 0) or 0)
        except (TypeError, ValueError):
            result["score"] = 0
        for item in data.get("risk", []):
            if not isinstance(item, dict) or item.get("status", True) is not False:
                continue
            result["risk_count"] += 1
            level = self._standard_level(item.get("level"))
            key = {1: "low", 2: "medium", 3: "high", 4: "serious"}.get(level, "unknown")
            result["risk_counts"][key] += 1
        return result

    def _load_website_scan_overview(self):
        data = self._read_json(self.WEB_BASIC_SCAN_RESULT_FILE)
        if not isinstance(data, dict):
            return {"risk_count": 0, "scan_time": ""}
        counts = data.get("risk_count", {})
        total = 0
        if isinstance(counts, dict):
            for risk_name, value in counts.items():
                if str(risk_name).strip().lower() == "warning":
                    continue
                try:
                    total += max(int(value), 0)
                except (TypeError, ValueError):
                    continue
        else:
            try:
                total = max(int(counts), 0)
            except (TypeError, ValueError):
                total = 0
        scan_time, _ = self._normalize_time(data.get("scan_time", data.get("time")))
        return {"risk_count": total, "scan_time": scan_time}

    def _load_baseline_overview(self):
        data = self._read_json(self.SAFE_DETECT_FILE)
        if not isinstance(data, dict):
            return {"risk_count": 0, "scan_time": ""}
        counts = data.get("risk_count", {})
        total = 0
        if isinstance(counts, dict):
            for value in counts.values():
                try:
                    total += max(int(value), 0)
                except (TypeError, ValueError):
                    continue
        try:
            total = max(int(counts), 0)
        except (TypeError, ValueError):
            if not isinstance(counts, dict):
                total = 0
        scan_time, _ = self._normalize_time(data.get("time", data.get("scan_time")))
        return {"risk_count": total, "scan_time": scan_time}

    def _load_trojan_overview(self):
        items = self._load_malware_risks()
        result = {
            "high_risk_count": sum(1 for item in items if item.get("risk_level") == 3),
            "scan_time": "",
            "scanned_file_count": 0,
        }
        data = self._read_json(self.LAST_SCAN_FILE)
        if isinstance(data, dict):
            result["scan_time"], _ = self._normalize_time(
                data.get("scan_date", data.get("scan_time", data.get("scan_timestamp")))
            )
            try:
                result["scanned_file_count"] = max(int(data.get("total_files", 0) or 0), 0)
            except (TypeError, ValueError):
                result["scanned_file_count"] = 0
        return result

    def _get_remote_login_records(self, node_id):
        try:
            from mod.project.node.nodeutil import ServerNode
            node = ServerNode.new_by_id(node_id)
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}登录记录]信息读取失败：{}".format(node_id, error))
            return public.return_data(False, {}, error_msg="获取节点信息失败")
        if not node:
            return public.return_data(False, {}, error_msg="节点不存在")
        if getattr(node, "is_local", False):
            return public.return_data(True, {
                "panel": self._safe_load("面板登录", self._load_panel_login_records),
                "ssh": self._safe_load("SSH登录", self._load_ssh_login_records),
            })
        try:
            result, error = node._request(
                "/mod/safe/com/get_login_records", "", pdata={}
            )
        except Exception as request_error:
            # public.print_log("安全风险数据源[节点{}登录记录]请求失败：{}".format(node_id, request_error))
            return public.return_data(False, {}, error_msg="请求目标节点失败")
        if error:
            return public.return_data(False, {}, error_msg=error)
        return self._normalize_remote_safe_response(result) if isinstance(result, dict) else public.return_data(False, {}, error_msg="目标节点返回数据格式错误")

    def _load_panel_login_records(self):
        if not os.path.isfile(self.PANEL_LOGIN_DB_FILE):
            # public.print_log("安全风险数据源[面板登录]读取失败：数据库文件不存在")
            return []
        connection = sqlite3.connect("file:{}?mode=ro".format(os.path.abspath(self.PANEL_LOGIN_DB_FILE)), uri=True)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT remote_addr, remote_port, login_time, login_type, user_agent "
                "FROM client_info ORDER BY login_time DESC, id DESC LIMIT 5"
            ).fetchall()
        finally:
            connection.close()
        result = []
        for row in rows:
            try:
                item = dict(row)
                login_time, _ = self._normalize_time(item.get("login_time"))
                result.append({
                    "username": "",
                    "login_time": login_time,
                    "source_ip": self._valid_ip(item.get("remote_addr")) or "-",
                    "source_port": self._safe_port(item.get("remote_port")),
                    "login_type": "panel",
                    "browser_type": self._browser_type(item.get("user_agent")),
                    "status": "success" if str(item.get("login_type")) == "1" else "failure",
                })
            except Exception as error:
                # public.print_log("安全风险数据源[面板登录记录]解析失败：{}".format(error))
                pass
        return result

    def _load_ssh_login_records(self):
        try:
            from mod.project.ssh.comMod import main as ssh_main
            args = {"p": 1, "limit": 5, "search": "", "historyType": "ALL"}
            result = ssh_main().get_ssh_list(public.to_dict_obj(args))
        except Exception as error:
            # public.print_log("安全风险数据源[SSH登录]读取失败：{}".format(error))
            return []
        if isinstance(result, dict):
            result = result.get("data", [])
        if not isinstance(result, list):
            return []
        records = []
        for row in result[:5]:
            if not isinstance(row, dict):
                continue
            login_time, _ = self._normalize_time(row.get("time"))
            records.append({
                "username": self._first_text(row.get("user")),
                "login_time": login_time,
                "source_ip": self._valid_ip(row.get("address")) or "-",
                "source_port": self._safe_port(row.get("port")),
                "login_type": "ssh",
                "status": "success" if str(row.get("status", "0")) == "1" else "failure",
            })
        return records

    @staticmethod
    def _safe_port(value):
        try:
            port = int(value)
            return port if 0 <= port <= 65535 else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _browser_type(user_agent):
        """根据用户代理字符串识别面板登录使用的浏览器类型。"""
        text = str(user_agent or "")
        lower_text = text.lower()
        browser_rules = (
            (("micromessenger",), "微信浏览器"),
            (("edg/", "edge/", "edgios/", "edga/"), "Edge"),
            (("opr/", "opera/", "opios/"), "Opera"),
            (("firefox/", "fxios/"), "Firefox"),
            (("chrome/", "crios/", "chromium/"), "Chrome"),
            (("msie ", "trident/"), "IE"),
        )
        for keywords, browser_name in browser_rules:
            if any(keyword in lower_text for keyword in keywords):
                return browser_name
        if "safari/" in lower_text:
            return "Safari"
        return "未知"

    def _get_local_risk_list(self, page, limit, search, risk_type, risk_level):
        items = self._load_all_local_risks()
        metadata = self._load_risk_list_metadata()

        if risk_type:
            items = [item for item in items if item.get("risk_type") == risk_type]
        if risk_level is not None:
            items = [item for item in items if item.get("risk_level") == risk_level]
        if search:
            items = [item for item in items if self._matches_search(item, search)]

        risk_type_counts = self._count_risk_types(items)

        items.sort(
            key=lambda item: (item.get("risk_level", 0), item.get("_sort_time", 0)),
            reverse=True,
        )

        total = len(items)
        start = (page - 1) * limit
        result_items = [self._public_item(item) for item in items[start:start + limit]]

        return public.return_data(True, {
            "items": result_items,
            "total": total,
            "page": page,
            "limit": limit,
            "risk_type_counts": risk_type_counts,
            "virus_update_time": metadata["virus_update_time"],
            "risk_scan_time": metadata["risk_scan_time"],
        })

    def _load_risk_list_metadata(self):
        """读取风险列表需要展示的病毒库和扫描时间。"""
        result = {
            "virus_update_time": "",
            "risk_scan_time": "",
        }
        try:
            if not os.path.isdir(self.VIRUS_RULES_DIR):
                # public.print_log("安全风险数据源[病毒库更新时间]读取失败：规则目录不存在")
                pass
            else:
                result["virus_update_time"], _ = self._normalize_time(
                    os.path.getmtime(self.VIRUS_RULES_DIR)
                )
        except Exception as error:
            # public.print_log("安全风险数据源[病毒库更新时间]读取失败：{}".format(error))
            pass

        try:
            warning_data = self._read_json(self.WARNING_FILE)
            result["risk_scan_time"] = self._homepage_scan_time(warning_data)
        except Exception as error:
            # public.print_log("安全风险数据源[风险扫描时间]读取失败：{}".format(error))
            pass
        return result

    def _latest_time_text(self, *values):
        """返回多个时间中的最新有效时间。"""
        latest_text = ""
        latest_timestamp = 0
        for value in values:
            normalized, timestamp = self._normalize_time(value)
            if timestamp > latest_timestamp:
                latest_text = normalized
                latest_timestamp = timestamp
        return latest_text

    def _homepage_scan_time(self, data):
        """读取首页风险扫描时间。"""
        if not isinstance(data, dict):
            return ""
        normalized, _ = self._normalize_time(data.get("check_time"))
        return normalized

    @classmethod
    def _empty_risk_type_counts(cls):
        return {risk_type: 0 for risk_type in cls._RISK_TYPES}

    @classmethod
    def _count_risk_types(cls, items):
        counts = cls._empty_risk_type_counts()
        for item in items:
            if not isinstance(item, dict):
                continue
            risk_type = item.get("risk_type")
            if risk_type in counts:
                counts[risk_type] += 1
        return counts

    def _load_all_local_risks(self):
        items = []
        items.extend(self._safe_load("首页风险", self._load_homepage_risks))
        items.extend(self._safe_load("入侵检测", self._load_hids_risks))
        items.extend(self._safe_load("恶意文件", self._load_malware_risks))
        items.extend(self._safe_load("网站安全风险", self._load_website_risks))
        return items

    def _load_pending_risk_items(self):
        """加载未处理的风险记录。"""
        return [
            item for item in self._load_all_local_risks()
            if not item.get("_handled", False)
        ]

    def _load_homepage_risks(self):
        data = self._read_json(self.WARNING_FILE)
        if not isinstance(data, dict):
            return []

        default_time = data.get("check_time")
        autofix_names = self._autofix_names(data.get("is_autofix"))
        result = []
        for risk in data.get("risk", []):
            if not isinstance(risk, dict) or risk.get("status", True) is not False:
                continue

            behavior = self._first_text(risk.get("title"), risk.get("ps"), risk.get("msg"), "未知首页风险")
            level = self._standard_level(risk.get("level"))
            m_name = self._first_text(risk.get("m_name"))
            result.append(self._make_item(
                behavior,
                level,
                risk.get("check_time", default_time),
                "首页风险",
                "-",
                risk_info=risk,
                is_autofix=bool(m_name and m_name in autofix_names),
            ))
        return result

    @staticmethod
    def _autofix_names(value):
        """将首页风险自动修复配置转换为可匹配的名称集合。"""
        if not isinstance(value, list):
            return set()
        return {
            str(item).strip()
            for item in value
            if item is not None and str(item).strip()
        }

    def _load_hids_risks(self):
        if not os.path.isfile(self.HIDS_DB_FILE):
            # public.print_log("安全风险数据源[入侵检测]读取失败：数据库文件不存在")
            return []

        db_uri = Path(os.path.abspath(self.HIDS_DB_FILE)).as_uri() + "?mode=ro"
        connection = sqlite3.connect(db_uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT id, data_type, level, msg, repair, time, type, vulnname, other "
                "FROM risk ORDER BY id DESC"
            ).fetchall()
        finally:
            connection.close()

        result = []
        for row in rows:
            try:
                row_data = dict(row)
                behavior = self._first_text(
                    row_data.get("msg"),
                    row_data.get("vulnname"),
                    row_data.get("type"),
                    "未知入侵风险",
                )
                level = self._HIDS_LEVELS.get(str(row_data.get("level", "")).strip().lower(), 0)
                source_ip = self._extract_hids_source_ip(row_data.get("other"), row_data.get("msg"))
                result.append(self._make_item(
                    behavior,
                    level,
                    row_data.get("time"),
                    "入侵检测",
                    source_ip,
                    risk_info=row_data,
                ))
            except Exception as error:
                # public.print_log("安全风险数据源[入侵检测记录]解析失败：{}".format(error))
                pass
        return result

    def _load_malware_risks(self):
        if not os.path.isdir(self.MALWARE_LOG_DIR):
            # public.print_log("安全风险数据源[恶意文件]读取失败：日志目录不存在")
            return []

        result = []
        seen = set()
        for filename in sorted(os.listdir(self.MALWARE_LOG_DIR)):
            if not filename.endswith(".log"):
                continue
            log_file = os.path.join(self.MALWARE_LOG_DIR, filename)
            if not os.path.isfile(log_file):
                continue

            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as file_object:
                    for line_number, line in enumerate(file_object, 1):
                        parts = line.rstrip("\r\n").split("|")
                        if len(parts) < 9:
                            # if line.strip():
                                # public.print_log("安全风险数据源[恶意文件日志{}第{}行]解析失败：字段数量不正确".format(filename, line_number))
                            continue

                        _, filepath, threat_type, md5_value, raw_level, detect_time, _, _, handled = parts[:9]
                        deduplicate_key = (filepath, md5_value, detect_time, threat_type)
                        if deduplicate_key in seen:
                            continue
                        seen.add(deduplicate_key)

                        try:
                            level = self._MALWARE_LEVELS.get(int(raw_level), 0)
                        except (TypeError, ValueError):
                            level = 0

                        threat_text = self._first_text(threat_type, "未知威胁")
                        file_text = self._first_text(filepath, "未知文件")
                        item = self._make_item(
                            "发现{}：{}".format(threat_text, file_text),
                            level,
                            detect_time,
                            "恶意文件",
                            "-",
                            risk_info={
                                "filename": parts[0],
                                "filepath": filepath,
                                "threat_type": threat_type,
                                "md5": md5_value,
                                "level": raw_level,
                                "detect_time": detect_time,
                                "isolation": parts[6],
                                "rule": parts[7],
                                "handled": handled,
                                "raw": line.rstrip("\r\n"),
                            },
                        )
                        item["_handled"] = str(handled).strip().lower() in (
                            "1", "true", "yes", "handled", "processed",
                        )
                        result.append(item)
            except Exception as error:
                # public.print_log("安全风险数据源[恶意文件日志{}]读取失败：{}".format(filename, error))
                pass
        return result

    def _load_website_risks(self):
        data = self._read_json(self.WEB_BASIC_SCAN_RESULT_FILE)
        if not isinstance(data, dict):
            return []

        scan_time = data.get("scan_time", data.get("time"))
        details = data.get("details", {})
        if not isinstance(details, dict):
            return []

        result = []
        for detail_category, detail_items in details.items():
            if not isinstance(detail_items, list):
                continue
            for risk in detail_items:
                if not isinstance(risk, dict):
                    continue
                try:
                    if float(str(risk.get("dangerous")).strip()) == 0:
                        continue
                except (TypeError, ValueError):
                    pass
                behavior = self._first_text(
                    risk.get("name"),
                    risk.get("info"),
                    risk.get("type"),
                    "未知网站风险",
                )
                level = self._standard_level(risk.get("dangerous"))
                result.append(self._make_item(
                    behavior,
                    level,
                    risk.get("scan_time", scan_time),
                    "网站安全风险",
                    "-",
                    risk_info=risk,
                    risk_category=detail_category,
                ))
        return result

    def _safe_load(self, source, loader):
        try:
            return loader()
        except Exception as error:
            # public.print_log("安全风险数据源[{}]读取失败：{}".format(source, error))
            return []

    def _read_json(self, path):
        if not os.path.isfile(path):
            # public.print_log("安全风险数据源[JSON文件]读取失败：文件不存在：{}".format(path))
            return {}
        if os.path.getsize(path) == 0:
            # public.print_log("安全风险数据源[JSON文件]读取失败：文件为空：{}".format(path))
            return {}
        with open(path, "r", encoding="utf-8") as file_object:
            return json.load(file_object)

    def _make_item(
        self,
        behavior,
        level,
        time_value,
        risk_type,
        source_ip,
        risk_info=None,
        risk_category="",
        is_autofix=False,
    ):
        discovery_time, sort_time = self._normalize_time(time_value)
        return {
            "risk_behavior": str(behavior),
            "risk_level": level,
            "discovery_time": discovery_time,
            "risk_type": risk_type,
            "source_ip": source_ip or "-",
            "_risk_info": risk_info if risk_info is not None else {},
            "_risk_category": self._first_text(risk_category),
            "_is_autofix": self._handled_value(is_autofix),
            "_sort_time": sort_time,
        }

    def _public_item(self, item):
        result = {
            "risk_behavior": item.get("risk_behavior", ""),
            "risk_level": item.get("risk_level", 0),
            "discovery_time": item.get("discovery_time", ""),
            "risk_type": item.get("risk_type", ""),
            "source_ip": item.get("source_ip", "-"),
            "risk_info": self._normalize_risk_info(item),
            "is_autofix": self._handled_value(item.get("_is_autofix", False)),
        }
        if item.get("node_name"):
            result["node_name"] = item["node_name"]
        return result

    def _normalize_risk_info(self, item):
        """将所有风险来源的详情统一为固定字段，并保留原始记录。"""
        raw_value = item.get("_risk_info", {})
        raw_data = dict(raw_value) if isinstance(raw_value, dict) else {}

        risk_type = self._first_text(item.get("risk_type"))
        behavior = self._first_text(item.get("risk_behavior"))
        source_ip = self._first_text(item.get("source_ip"))
        handled = self._handled_value(item.get("_handled", raw_data.get("handled", False)))

        if risk_type == "首页风险":
            name = self._first_risk_info_text(raw_data.get("title"), raw_data.get("ps"), raw_data.get("msg"), behavior)
            description = self._first_risk_info_text(raw_data.get("msg"), raw_data.get("ps"), raw_data.get("remind"), behavior)
            target = self._first_risk_info_text(raw_data.get("path"), raw_data.get("site"), raw_data.get("filename"))
            category = self._first_risk_info_text(raw_data.get("type"), raw_data.get("category"), raw_data.get("m_name"))
            identifier = self._first_risk_info_text(raw_data.get("id"), raw_data.get("key"), raw_data.get("m_name"))
            solution = self._first_risk_info_text(
                raw_data.get("repair"),
                raw_data.get("solution"),
                raw_data.get("suggestion"),
                raw_data.get("tips"),
                raw_data.get("help"),
            )
        elif risk_type == "入侵检测":
            other_data = self._parse_hids_other(raw_data.get("other"))
            name = self._first_risk_info_text(raw_data.get("vulnname"), raw_data.get("msg"), raw_data.get("type"), behavior)
            description = self._first_risk_info_text(raw_data.get("msg"), raw_data.get("vulnname"), behavior)
            target = self._first_risk_info_text(
                source_ip if source_ip != "-" else "",
                other_data.get("run_path"),
                other_data.get("exe"),
            )
            category = self._first_risk_info_text(raw_data.get("type"), raw_data.get("data_type"))
            identifier = self._first_risk_info_text(raw_data.get("id"))
            solution = self._first_risk_info_text(raw_data.get("repair"), raw_data.get("solution"))
        elif risk_type == "恶意文件":
            name = self._first_risk_info_text(raw_data.get("threat_type"), raw_data.get("filename"), behavior)
            description = self._first_risk_info_text(raw_data.get("rule"), behavior)
            target = self._first_risk_info_text(raw_data.get("filepath"), raw_data.get("filename"))
            category = self._first_risk_info_text(raw_data.get("threat_type"))
            identifier = self._first_risk_info_text(raw_data.get("md5"))
            solution = self._first_risk_info_text(
                raw_data.get("repair"),
                raw_data.get("solution"),
                "删除指定风险文件",
            )
        else:
            name = self._first_risk_info_text(raw_data.get("name"), raw_data.get("ps"), raw_data.get("title"), behavior)
            description = self._first_risk_info_text(
                raw_data.get("info"),
                raw_data.get("ps"),
                raw_data.get("description"),
                raw_data.get("detail"),
                raw_data.get("name"),
            )
            target = self._first_risk_info_text(
                raw_data.get("file_path"),
                raw_data.get("url"),
                raw_data.get("site"),
                raw_data.get("path"),
                raw_data.get("name"),
            )
            category = self._first_risk_info_text(
                raw_data.get("type"),
                raw_data.get("category"),
                item.get("_risk_category"),
            )
            identifier = self._first_risk_info_text(raw_data.get("cve"), raw_data.get("cve_id"), raw_data.get("id"))
            solution = self._first_risk_info_text(raw_data.get("repair"), raw_data.get("solution"), raw_data.get("suggestion"))

        return {
            "name": name,
            "description": description,
            "target": target,
            "category": category,
            "identifier": identifier,
            "solution": solution,
            "handled": handled,
            "raw_data": raw_data,
        }

    @staticmethod
    def _risk_info_text(value):
        if value is None:
            return ""
        if isinstance(value, (list, tuple, set)):
            return "\n".join(str(item).strip() for item in value if str(item).strip())
        if isinstance(value, dict):
            try:
                return json.dumps(value, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                return str(value).strip()
        return str(value).strip()

    @classmethod
    def _first_risk_info_text(cls, *values):
        for value in values:
            text = cls._risk_info_text(value)
            if text:
                return text
        return ""

    @staticmethod
    def _handled_value(value):
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in (
            "1", "true", "yes", "handled", "processed",
        )

    @staticmethod
    def _matches_search(item, search):
        searchable_values = (
            item.get("risk_behavior", ""),
            item.get("risk_level", 0),
            item.get("discovery_time", ""),
            item.get("risk_type", ""),
            item.get("source_ip", "-"),
        )
        return any(search in str(value).casefold() for value in searchable_values)

    def _normalize_time(self, value):
        if value is None or isinstance(value, bool):
            return "", 0

        timestamp = None
        if isinstance(value, (int, float)):
            timestamp = int(value)
        else:
            text = str(value).strip()
            if not text:
                return "", 0
            try:
                timestamp = int(float(text))
            except (TypeError, ValueError):
                for time_format in self._TIME_FORMATS:
                    try:
                        timestamp = int(time.mktime(time.strptime(text, time_format)))
                        break
                    except (TypeError, ValueError, OverflowError):
                        continue

        if not timestamp or timestamp < 0:
            return "", 0
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp)), timestamp
        except (ValueError, OverflowError, OSError):
            return "", 0

    def _extract_hids_source_ip(self, other, message):
        other_data = self._parse_hids_other(other)
        for key in ("source_ip", "src_ip", "sip"):
            source_ip = self._valid_ip(other_data.get(key))
            if source_ip:
                return source_ip

        ssh_value = other_data.get("ssh")
        if ssh_value is not None:
            for token in re.split(r"\s+", str(ssh_value).strip()):
                source_ip = self._valid_ip(token)
                if source_ip:
                    return source_ip

        message_text = str(message or "")
        patterns = (
            r"攻击IP为\s*[:：]?\s*[【\[]?([^】\]\s]+)",
            r"来源IP\s*[:：]?\s*[【\[]?([^】\]\s]+)",
        )
        for pattern in patterns:
            match = re.search(pattern, message_text, re.IGNORECASE)
            if match:
                source_ip = self._valid_ip(match.group(1))
                if source_ip:
                    return source_ip
        return "-"

    @staticmethod
    def _parse_hids_other(other):
        if isinstance(other, bytes):
            other = other.decode("utf-8", errors="replace")
        if isinstance(other, str):
            try:
                other = json.loads(other)
            except (TypeError, ValueError):
                return {}

        if isinstance(other, dict):
            return other
        if isinstance(other, list):
            result = {}
            for item in other:
                if not isinstance(item, dict) or "key" not in item:
                    continue
                result[str(item.get("key"))] = item.get("value")
            return result
        return {}

    @staticmethod
    def _valid_ip(value):
        if value is None:
            return ""
        text = str(value).strip().strip("[](){}<>,;，；")
        if not text or text == "-1":
            return ""
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            return ""

    @classmethod
    def _standard_level(cls, value):
        if isinstance(value, str):
            text = value.strip().lower()
            if text in cls._HIDS_LEVELS:
                return cls._HIDS_LEVELS[text]
            value = text
        try:
            level = int(value)
        except (TypeError, ValueError):
            return 0
        return level if 1 <= level <= 4 else 0

    @staticmethod
    def _first_text(*values):
        for value in values:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return ""

    @staticmethod
    def _normalize_remote_safe_response(result):
        """将远程节点缺少safe模块的响应统一为版本不支持提示。"""
        if not isinstance(result, dict) or result.get("status") is not False:
            return result
        try:
            message = json.dumps(result, ensure_ascii=False).lower()
        except Exception:
            message = str(result).lower()
        if "没有在模型中找到指定模块" in message:
            return public.return_data(
                False,
                "module_not_found",
                error_msg="当前节点宝塔面板版本暂不支持此功能",
            )
        return result

    @staticmethod
    def _remote_safe_module_missing(response):
        """判断远程安全接口是否返回safe模块未安装标识。"""
        return isinstance(response, dict) and response.get("data") == "module_not_found"

    @staticmethod
    def _node_id(value):
        if value is None or value == "":
            return 0, ""
        if isinstance(value, bool):
            return 0, "节点ID格式错误"
        try:
            node_id = int(value)
        except (TypeError, ValueError):
            return 0, "节点ID格式错误"
        if node_id < 0:
            return 0, "节点ID格式错误"
        return node_id, ""

    @staticmethod
    def _sort_time_value(value):
        if not value:
            return 0
        try:
            return int(time.mktime(time.strptime(str(value), "%Y-%m-%d %H:%M:%S")))
        except (TypeError, ValueError, OverflowError, OSError):
            return 0

    def _all_node_ids(self, include_unavailable=False):
        """返回本机及远程节点ID，排除重复本机节点，可选择包含不可用节点。"""
        ids = [0]
        self._nodes_query_ok = False
        rows = None
        try:
            from mod.project.node.dbutil.node_db import ServerNodeDB
            with ServerNodeDB() as node_db:
                rows, error = node_db.get_node_list(limit=10000)
            if error:
                # public.print_log("安全风险数据源[节点列表]读取失败：{}".format(error))
                rows = None
        except Exception as error:
            # public.print_log("安全风险数据源[节点数据库]加载失败：{}".format(error))
            pass
        try:
            if rows is None:
                rows = public.M("node").field("id,api_key,app_key").select()
            if isinstance(rows, list):
                self._nodes_query_ok = True
                for row in rows:
                    try:
                        if isinstance(row, dict) and row.get("api_key") == "local" and row.get("app_key") == "local":
                            continue
                        node_id = int(row.get("id")) if isinstance(row, dict) else int(row)
                        if node_id > 0 and node_id not in ids and (include_unavailable or self._node_online(node_id)):
                            ids.append(node_id)
                    except (TypeError, ValueError):
                        continue
        except Exception as error:
            # public.print_log("安全风险数据源[节点列表]读取失败：{}".format(error))
            pass
        return ids

    @staticmethod
    def _node_online(node_id):
        """判断节点是否为在线宝塔API节点，节点不存在或状态未知时返回None。"""
        if node_id == 0:
            return True
        try:
            from mod.project.node.dbutil.node_db import ServerMonitorRepo, ServerNodeDB
            with ServerNodeDB() as node_db:
                node = node_db.get_node_by_id(node_id)
                if not isinstance(node, dict):
                    return None
            if node.get("api_key") == "local" and node.get("app_key") == "local":
                return True
            if str(node.get("lpver") or "").strip():
                return False
            if not node.get("api_key") and not node.get("app_key"):
                return False
            return bool(ServerMonitorRepo().get_server_status(node_id))
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}在线状态]读取失败：{}".format(node_id, error))
            return None

    def _node_name(self, node_id):
        if node_id == 0:
            return "本机"
        try:
            from mod.project.node.dbutil.node_db import ServerNodeDB
            with ServerNodeDB() as node_db:
                row = node_db.get_node_by_id(node_id)
            if isinstance(row, dict):
                return str(row.get("remarks") or row.get("name") or row.get("address") or "节点{}".format(node_id))
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}名称数据库]读取失败：{}".format(node_id, error))
            pass
        try:
            row = public.M("node").where("id = ?", (node_id,)).find()
            if isinstance(row, dict):
                return str(row.get("remarks") or row.get("name") or row.get("address") or "节点{}".format(node_id))
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}名称]读取失败：{}".format(node_id, error))
            pass
        return "节点{}".format(node_id)

    @staticmethod
    def _node_ip(node_id):
        try:
            if node_id == 0:
                return "127.0.0.1"
            from mod.project.node.nodeutil import ServerNode
            return str(ServerNode.get_node_ip(node_id) or "")
        except Exception as error:
            # public.print_log("安全风险数据源[节点{}IP地址]读取失败：{}".format(node_id, error))
            return ""
