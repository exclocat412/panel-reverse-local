# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------
# Author: wzz <wzz@bt.cn>
# -------------------------------------------------------------------
import json
import shlex
import os
import re
# ------------------------------
# pm2项目功能模型
# ------------------------------
import sys
import datetime
import psutil
import pwd
from typing import Dict, List, Tuple

if "/www/server/panel/class" not in sys.path:
    sys.path.insert(0, "/www/server/panel/class")

os.chdir("/www/server/panel")
import public


def _check_run_user(name):
    try:
        return pwd.getpwnam(str(name)).pw_name
    except KeyError:
        return None

if "/www/server/panel" not in sys.path:
    sys.path.insert(0, "/www/server/panel")
from mod.project.nodejs.base import NodeJs
from mod.project.nodejs.utils import to_bool, to_int, parse_pm2_jlist

_PM2_CACHE_KEY = "pm2_jlist_aggregate_v1"
_PM2_CACHE_TTL = 5


class main(NodeJs):

    def __init__(self):
        super(main, self).__init__()

    # ---------------- PM2 跨用户聚合工具 ----------------
    def _cache(self):
        try:
            from BTPanel import cache
            return cache
        except Exception:
            return None

    def _iter_pm2_daemon_users(self):
        """枚举正在运行 PM2 God Daemon 的用户 -> {user: pm2_home}

        只对真实存在 God Daemon 进程的用户执行 pm2，避免 PM2_HOME 指向无 daemon 目录时
        pm2 自动拉起 root daemon 的副作用。
        """
        result = {}
        for proc in psutil.process_iter(['pid', 'username', 'cmdline']):
            try:
                cmdline = ' '.join(proc.info['cmdline'] or [])
            except Exception:
                continue
            if 'God Daemon' not in cmdline:
                continue
            try:
                uname = proc.username()
            except Exception:
                continue
            if not uname or uname in result:
                continue
            try:
                home = pwd.getpwnam(uname).pw_dir
            except KeyError:
                continue
            if not home or home in ('/', '/nonexistent') or not os.path.isdir(home):
                continue
            m = re.search(r'God Daemon \(([^)]+)\)', cmdline)
            pm2_home = m.group(1) if m else os.path.join(home, '.pm2')
            result[uname] = pm2_home
        return result

    def _pm2_env_for(self, user, pm2_home):
        """构造执行 pm2 命令的 env（整体替换，必须带 PATH 否则 pm2 shebang 找不到 node）"""
        if not pm2_home:
            try:
                pm2_home = os.path.join(pwd.getpwnam(user).pw_dir, '.pm2')
            except Exception:
                pm2_home = os.path.join('/', user, '.pm2')
        home = pm2_home[:-len('/.pm2')] if pm2_home.endswith('/.pm2') else os.path.dirname(pm2_home)
        node_bin = "{}/{}/bin".format(self.nodejs_path, getattr(self, 'nodejs_version', '') or '')
        return {
            'HOME': home,
            'PM2_HOME': pm2_home,
            'PATH': "{}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin".format(node_bin),
            'LANG': 'C.UTF-8',
        }

    def _get_pm2_entries(self, use_cache=True):
        """聚合所有 daemon 的 jlist -> [(item, owner_user), ...]（短 TTL 缓存，不污染单条 item 结构）"""
        cache = self._cache()
        if use_cache and cache:
            try:
                cached = cache.get(_PM2_CACHE_KEY)
                if cached is not None:
                    return cached
            except Exception:
                pass
        entries = []
        for user, pm2_home in self._iter_pm2_daemon_users().items():
            env = self._pm2_env_for(user, pm2_home)
            res = public.ExecShell("{} jlist".format(self.pm2_cmd), env=env, timeout=20)
            if res == "Timed out":
                continue
            stdout, stderr = res
            # 不能直接 json.loads(stdout): pm2 在 CLI 与内存中的 daemon 版本不一致时,
            # 会在 JSON 之前输出版本提示; 也不能因为 stderr 有内容(新版node的警告)就丢弃有效结果
            items = parse_pm2_jlist(stdout)
            if not items:
                continue
            for it in items:
                if isinstance(it, dict):
                    entries.append((it, user))
        if use_cache and cache:
            try:
                cache.set(_PM2_CACHE_KEY, entries, _PM2_CACHE_TTL)
            except Exception:
                pass
        return entries

    def _invalidate_pm2_cache(self):
        cache = self._cache()
        if cache:
            try:
                cache.delete(_PM2_CACHE_KEY)
            except Exception:
                pass

    def _owner_from_config(self, config_file):
        """从 ecosystem 配置文件推断 daemon 归属用户 -> (user, pm2_home) 或 (None, None)"""
        try:
            body = public.readFile(config_file) or ''
        except Exception:
            body = ''
        m = re.search(r'uid:\s*["\'](\w+)["\']', body) or re.search(r'user:\s*["\'](\w+)["\']', body)
        if m:
            user = m.group(1)
            homes = self._iter_pm2_daemon_users()
            if user in homes:
                return user, homes[user]
        return None, None

    def _root_env(self):
        return {
            'HOME': '/root',
            'PM2_HOME': '/root/.pm2',
            'PATH': os.environ.get('PATH', ''),
            'LANG': 'C.UTF-8',
        }

    def _resolve_owner(self, name=None, id=None):
        """按项目名/NODE_PROJECT_NAME 解析 daemon 归属 -> (owner_user, pm2_home, item)；找不到返回 (None,None,None)"""
        entries = self._get_pm2_entries()
        homes = self._iter_pm2_daemon_users()
        if name:
            for item, owner in entries:
                env_name = item.get('pm2_env', {}).get('NODE_PROJECT_NAME', '')
                if item.get('name') == name or env_name == name:
                    return owner, homes.get(owner), item
        if id is not None:
            try:
                id_int = int(id)
                for item, owner in entries:
                    if item.get('pm_id') == id_int:
                        return owner, homes.get(owner), item
            except Exception:
                pass
        return None, None, None

    # 2024/7/11 下午8:07 获取pm2的监控数据
    def get_pm2_monit(self, get):
        '''
            @name 获取pm2的监控数据
        '''
        try:
            self.set_project_model("pm2")
            get_jlist = self.projectModel.get_jlist()
            if len(get_jlist) == 0:
                return public.returnResult(True, '', data=[], code=0)

            import pwd
            data = []
            cluster_mode = {}

            for jl in get_jlist:
                if jl.get("name") in ("pm2-sysmonit", "pm2-logrotate"):
                    continue

                pm2_env = jl.get("pm2_env") or {}
                monit = jl.get("monit") or {}
                try:
                    user = pwd.getpwuid(pm2_env.get("uid")).pw_name
                except Exception:
                    user = pm2_env.get("USER") or 'unknown'

                tmp = {
                    "mode": pm2_env.get("exec_mode"),
                    "id": jl.get("pm_id"),
                    "pid": jl.get("pid"),
                    "name": jl.get("name"),
                    "user": user,
                    "restart": pm2_env.get("restart_time"),
                    "uptime": pm2_env.get("pm_uptime"),
                    "cpu": str(monit.get("cpu")),
                    "memory": monit.get("memory"),
                    "auto_restart": pm2_env.get("autorestart"),
                    "status": pm2_env.get("status"),
                    "pm2_env": pm2_env,
                }
                if pm2_env.get("exec_mode") == "fork_mode":
                    if len(cluster_mode) != 0:
                        data.append(cluster_mode)
                        cluster_mode = {}
                    data.append(tmp)
                elif pm2_env.get("exec_mode") == "cluster_mode":
                    if len(cluster_mode) == 0:
                        tmp["mode"] = "fork_mode"
                        cluster_mode["name"] = jl.get("name")
                        cluster_mode["user"] = user
                        cluster_mode["uptime"] = pm2_env.get("pm_uptime")
                        cluster_mode["mode"] = pm2_env.get("exec_mode")
                        cluster_mode["status"] = pm2_env.get("status")
                        cluster_mode["data"] = []
                        cluster_mode["data"].append(tmp)
                        continue

                    if cluster_mode.get("name") == jl.get("name") or pm2_env.get("NODE_PROJECT_NAME") == cluster_mode.get("name"):
                        tmp["mode"] = "fork_mode"
                        cluster_mode["data"].append(tmp)
                        if pm2_env.get("status") == "online" and cluster_mode["status"] != "online":
                            cluster_mode["status"] = "online"
                    else:
                        data.append(cluster_mode)
                        cluster_mode = {}
                        tmp["mode"] = "fork_mode"
                        cluster_mode["name"] = jl.get("name")
                        cluster_mode["user"] = user
                        cluster_mode["uptime"] = pm2_env.get("pm_uptime")
                        cluster_mode["mode"] = pm2_env.get("exec_mode")
                        cluster_mode["status"] = pm2_env.get("status")
                        cluster_mode["data"] = []
                        cluster_mode["data"].append(tmp)

            if len(cluster_mode) != 0:
                data.append(cluster_mode)

            return public.returnResult(True, '', data=data, code=0)
        except:
            return public.returnResult(False, '获取pm2监控数据失败', code=5)

    def get_pm2_cmd(self, version: str = None):
        if version is None:
            import PluginLoader
            nodejs_version = PluginLoader.plugin_run("nodejs", "get_default_env", None)
        else:
            nodejs_version = version
        if nodejs_version is None:
            return None
        self.nodejs_version = nodejs_version
        args = public.dict_obj()
        args.nodejs_version = nodejs_version
        self.set_pm2_cmd(args.nodejs_version)
        return self.pm2_cmd

    # 2024/7/9 下午12:07 获取pm2的所有进程列表
    def get_jlist(self, loop: bool = False):
        '''
            @name 获取pm2的所有进程列表
        '''
        try:
            self.get_pm2_cmd()
            if self.pm2_cmd is None:
                args = public.dict_obj()
                nodejs_versions = self.get_nodejs_version(args)
                if nodejs_versions:
                    nodejs_versions = sorted(nodejs_versions, key=self.version_key, reverse=True)
                    self.get_pm2_cmd(nodejs_versions[0])
                else:
                    return []

                if self.pm2_cmd is None:
                    return []

            entries = self._get_pm2_entries()
            return [item for item, _ in entries]
        except Exception:
            return []

    # 2024/7/11 下午5:38 获取指定pm2项目的日志
    def get_logs(self, mode: str = None, id: str = None, name: str = None, log_type: str = "all", *args, **kwargs):
        '''
            @name 获取指定pm2项目的日志
        '''
        if log_type != "all":
            log_type = "--{}".format(log_type)
        else:
            log_type = ""

        self.get_pm2_cmd()
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        if mode not in ("fork_mode", "cluster_mode"):
            return public.returnResult(False, 'mode参数错误', code=5)
        owner, pm2_home, item = self._resolve_owner(name, id)
        if owner is None:
            return public.returnResult(False, '未找到该项目对应的pm2进程，请刷新后重试', code=5)
        target = str(item['pm_id']) if mode == "fork_mode" else item['name']
        stdout, stderr = public.ExecShell(
            "{} logs {} --lines 100 {} --nostream".format(self.pm2_cmd, target, log_type),
            env=self._pm2_env_for(owner, pm2_home), timeout=20)
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, '', data=stdout, code=0)

    # 2024/7/11 下午5:55 重启pm2项目
    def restart(self, mode: str = None, id: str = None, name: str = None, project_name: str = None, *args, **kwargs):
        '''
            @name 重启pm2项目
        '''
        self.get_pm2_cmd()
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        if mode not in ("fork_mode", "cluster_mode"):
            return public.returnResult(False, 'mode参数错误', code=5)
        owner, pm2_home, item = self._resolve_owner(name, id)
        if owner is None:
            return public.returnResult(False, '未找到该项目对应的pm2进程，请刷新后重试', code=5)
        target = str(item['pm_id']) if mode == "fork_mode" else item['name']
        stdout, stderr = public.ExecShell("{} restart {}".format(self.pm2_cmd, target),
                                          env=self._pm2_env_for(owner, pm2_home), timeout=20)
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "重启成功", code=0)

    # 2024/7/11 下午5:56 停止pm2项目
    def stop(self, mode: str = None, id: str = None, name: str = None, project_name: str = None, *args, **kwargs):
        '''
            @name 停止pm2项目
        '''
        self.get_pm2_cmd()
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        if mode not in ("fork_mode", "cluster_mode"):
            return public.returnResult(False, 'mode参数错误', code=5)
        owner, pm2_home, item = self._resolve_owner(name, id)
        if owner is None:
            return public.returnResult(False, '未找到该项目对应的pm2进程，请刷新后重试', code=5)
        target = str(item['pm_id']) if mode == "fork_mode" else item['name']
        stdout, stderr = public.ExecShell("{} stop {}".format(self.pm2_cmd, target),
                                          env=self._pm2_env_for(owner, pm2_home), timeout=20)
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "停止成功", code=0)

    # 2024/7/11 下午5:56 启动pm2项目
    def start(self, mode: str = None, id: str = None, name: str = None, project_name: str = None, *args, **kwargs):
        '''
            @name 启动pm2项目（纯 pm2 进程级操作，与 stop/restart/delete 对称）
            @note set_pm2_status 只管理全局 pm2 进程，不依赖面板 DB 项目；
                  面板项目的启动/重启走 start_project / restart_project（create/modify/restart 流程）
        '''
        self.get_pm2_cmd()
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        if mode not in ("fork_mode", "cluster_mode"):
            return public.returnResult(False, 'mode参数错误', code=5)
        owner, pm2_home, item = self._resolve_owner(name, id)
        if owner is None:
            return public.returnResult(False, '未找到该项目对应的pm2进程，请刷新后重试', code=5)
        target = str(item['pm_id']) if mode == "fork_mode" else item['name']
        stdout, stderr = public.ExecShell("{} start {}".format(self.pm2_cmd, target),
                                          env=self._pm2_env_for(owner, pm2_home), timeout=20)
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "启动成功", code=0)

    # 2024/7/11 下午5:56 删除pm2项目
    def delete(self, mode: str = None, id: str = None, name: str = None, *args, **kwargs):
        '''
            @name 删除pm2项目
        '''
        self.get_pm2_cmd()
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        if mode not in ("fork_mode", "cluster_mode"):
            return public.returnResult(False, 'mode参数错误', code=5)
        owner, pm2_home, item = self._resolve_owner(name, id)
        if owner is None:
            # 进程本就不存在，幂等视为删除成功
            return public.returnResult(True, "删除成功", code=0)
        target = str(item['pm_id']) if mode == "fork_mode" else item['name']
        stdout, stderr = public.ExecShell("{} delete {}".format(self.pm2_cmd, target),
                                          env=self._pm2_env_for(owner, pm2_home), timeout=20)
        self._invalidate_pm2_cache()
        if stderr and "not found" not in stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "删除成功", code=0)

    # 2024/7/18 下午6:00 从指定ecosystem.config删除pm2
    def delete_for_ecosystem(self, nodejs_version, config_file, project_name=None):
        '''
            @name 从指定ecosystem.config删除pm2
            @param config_file: string 配置文件路径
            @param project_name: string 项目名称(用于定位daemon归属)
        '''
        self.set_pm2_cmd(nodejs_version)
        if not os.path.exists(config_file):
            return public.returnResult(False, '指定项目配置文件不存在', code=5)
        if not os.path.isfile(config_file):
            return public.returnResult(False, '指定项目配置文件不是一个文件', code=5)

        owner, pm2_home, _ = self._resolve_owner(name=project_name)
        if owner is None:
            owner, pm2_home = self._owner_from_config(config_file)
        env = self._pm2_env_for(owner, pm2_home) if owner else self._root_env()
        res = public.ExecShell("{} delete {}".format(self.pm2_cmd, config_file), env=env, timeout=20)
        if res == "Timed out":
            return public.returnResult(False, "处理超时", code=5)
        stdout, stderr = res
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "删除成功", code=0)

    # 2024/7/18 下午6:03 从指定ecosystem.config启动pm2
    def start_for_ecosystem(self, nodejs_version, config_file, project_name=None):
        '''
            @name 从指定ecosystem.config启动pm2
            @param config_file: string 配置文件路径
            @param project_name: string 项目名称(用于定位daemon归属)
        '''
        self.set_pm2_cmd(nodejs_version)
        if not os.path.exists(config_file):
            return public.returnResult(False, '指定项目配置文件不存在', code=5)
        if not os.path.isfile(config_file):
            return public.returnResult(False, '指定项目配置文件不是一个文件', code=5)

        owner, pm2_home, _ = self._resolve_owner(name=project_name)
        if owner is None:
            owner, pm2_home = self._owner_from_config(config_file)
        env = self._pm2_env_for(owner, pm2_home) if owner else self._root_env()
        res = public.ExecShell("{} start {}".format(self.pm2_cmd, config_file), env=env, timeout=20)
        if res == "Timed out":
            return public.returnResult(False, "操作超时", code=5)
        stdout, stderr = res
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, stderr, code=5)
        return public.returnResult(True, "启动成功", code=0)

    # 2024/7/11 下午2:44 创建项目
    def create_project(self, get):
        '''
            @name 创建项目
            @param get: dict_obj {}
                    get.project_type string 项目类型 nodejs/pm2/general 必传
                    get.project_name string 项目名称 my_project 必传
                    get.nodejs_version string node版本 v20.15.0 必传
                    get.project_file string 项目启动文件 /www/wwwroot/my_project/server.js 自定义添加时必传
                    get.project_cwd string 项目路径 /www/wwwroot/my_project 自定义添加时必传
                    get.cluster int 实例数量 1 必传，默认1
                    get.max_memory_limit int 最大内存限制 1024 必传，默认1024，mb
                    get.watch 自动重载 bool True/False 必传，默认False
                    get.pkg_manager string 包管理器 none/npm/yarn/pnpm/... 必传，默认none
                    get.not_install_pkg bool 是否安装依赖包 True/False 非必传
                    get.run_user string 运行用户 www/root/... 必传
                    get.config_file string 配置文件路径 /www/wwwroot/remix_app/ecosystem.config.cjs 配置文件方式添加时必传
                    get.config_body string 配置文件内容 非必传 可以单独传config_body，如果选了config_file，这里就是必传，也要传config_body
                    get.port string 端口 4001 非必传
                    get.release_firewall bool 是否放行防火墙 True/False 非必传
                    get.is_power_on bool 是否开机启动 True/False 非必传
                    get.bind_extranet bool 是否绑定外网 True/False 依赖于get.port 非必传
                    get.domains list 域名列表 ["www.bt.cn", "bt.cn", ...] 非必传
                    get.project_ps string 备注 ps 非必传
        '''
        self.set_self_get(get)
        self.set_def_name(get.def_name)
        get.config_file = get.get("config_file", "")
        get.config_body = get.get("config_body", "")
        get.project_cwd = get.get("project_cwd", "")
        get.project_file = get.get("project_file", "")
        get.add_type = get.get("add_type/d", 0)

        if get.config_file != "" or get.config_body != "":
            get.add_type = 1
            if get.config_file != "":
                if not os.path.exists(get.config_file):
                    self.ws_err_exit(False, '{} 指定项目配置文件不存在'.format(get.config_file), code=2)
                if not os.path.isfile(get.config_file):
                    self.ws_err_exit(False, '{} 指定项目配置文件不是一个文件'.format(get.config_file), code=2)
            if get.config_body == "":
                if get.config_file != "":
                    get.config_body = public.readFile(get.config_file)
                if get.config_body == "":
                    self.ws_err_exit(False, '{} 配置文件格式错误，请检查'.format(get.config_file), code=2)
                if not "module.exports" in get.config_body and not "apps:" in get.config_body:
                    self.ws_err_exit(False, '{} 配置文件格式错误，请检查'.format(get.config_file), code=2)
        else:
            if get.project_file == "":
                self.ws_err_exit(False, 'project_file参数不能为空', code=2)
            if not os.path.exists(get.project_file):
                self.ws_err_exit(False, '{} 指定项目启动文件不存在'.format(get.project_file), code=2)
            if not os.path.isfile(get.project_file):
                self.ws_err_exit(False, '{} 指定项目启动文件不是一个文件'.format(get.project_file), code=2)

        if get.project_cwd == "":
            self.ws_err_exit(False, 'project_cwd参数不能为空', code=2)
        if not os.path.exists(get.project_cwd):
            self.ws_err_exit(False, '{} 指定项目目录不存在'.format(get.project_cwd), code=2)
        if not os.path.isdir(get.project_cwd):
            self.ws_err_exit(False, '{} 指定项目目录不是一个目录'.format(get.project_cwd), code=2)

        get.project_name = get.get("project_name", None)
        get.pm2_name = get.project_name
        if get.project_name is None:
            self.ws_err_exit(False, 'project_name参数不能为空', code=2)
        get.project_name = public.xssencode2(get.project_name)
        get.project_type = get.get("project_type", None)
        if get.project_type is None:
            self.ws_err_exit(False, 'project_type参数不能为空', code=2)
        if get.project_type != "pm2":
            self.ws_err_exit(False, '此模型仅支持general项目', code=2)
        get.run_user = get.get("run_user", "www")
        get.project_args = get.get("project_args", "")
        get.env = get.get("env", "")
        if get.env != "":
            env = get.env.split("\n")
            for e in env:
                if not "=" in e:
                    self.ws_err_exit(False, "环境变量: {} 格式错误，请重新输入例如：key=value".format(e), code=2)

        self.set_pm2_cmd(get.nodejs_version)
        if self.pm2_cmd is None:
            self.ws_err_exit(False, "请先在【node {}】中安装pm2后再创建".format(get.nodejs_version), code=2)

        # 请求参数统一归一化: HTTP表单到达时是字符串, "false"/"0" 直接做真值判断会得到True
        get.not_install_pkg = to_bool(get.get("not_install_pkg", None), False)
        get.release_firewall = to_bool(get.get("release_firewall", None), False)
        get.is_power_on = 1 if to_bool(get.get("is_power_on", None), True) else 0
        get.max_memory_limit = to_int(get.get("max_memory_limit", None), 1024, minimum=1)
        get.max_memory_restart = "{}M".format(get.max_memory_limit)
        get.project_ps = get.get("project_ps", "")

        get.watch = to_bool(get.get("watch", None), False)
        get.cluster = to_int(get.get("cluster", None), 1, minimum=1)

        package_file = "{}/package.json".format(get.project_cwd)
        get.package_info = {}
        if os.path.exists(package_file):
            try:
                get.package_info = json.loads(public.readFile(package_file))
            except:
                pass

        if get.package_info:
            self.check_node_version(get)
            if not get.not_install_pkg:
                from mod.project.nodejs.packageManage import PackageManage
                PackageManage().install_package(get=get, manager=get.pkg_manager, path=get.project_cwd)

        if get.config_file != "" and get.config_body != "":
            # config_body = public.readFile(get.config_file)
            if not "module.exports" in get.config_body and not "apps:" in get.config_body:
                self.ws_err_exit(False, '{} 配置文件格式错误，请检查'.format(get.config_file), code=2)

            self.structure_ecosystem_for_config_body(get)
        else:
            # project_file 单一通道：内容检测区分"js入口 / pm2配置"，防止嵌套配置
            project_file_body = public.readFile(get.project_file) or ''
            if "module.exports" in project_file_body and "apps:" in project_file_body:
                # project_file 实际是 pm2 配置 → 按"配置文件方式"构造（以配置为基体注入，script 不指向配置）
                get.config_file = get.project_file
                get.config_body = project_file_body
                get.add_type = 1
                self.structure_ecosystem_for_config_body(get)
            else:
                # project_file 是 js 入口 → 生成 ecosystem（script=入口）
                get.add_type = 0
                self.structure_ecosystem(get)

        get._ws.send(json.dumps(self.wsResult(True, "正在构造启动脚本...", code=0)))
        self.structure_start_script(get)
        get._ws.send(json.dumps(self.wsResult(True, "启动脚本构造完成.", code=0)))
        get._ws.send(json.dumps(self.wsResult(True, "正在写入项目必要配置文件...", code=1)))
        project_id = self.create_site(get)
        if project_id is None:
            self.ws_err_exit(False, '创建网站失败，无法正常写入数据库，请尝试重新添加！', code=2)
        self.set_config(get.project_name)
        get._ws.send(json.dumps(self.wsResult(True, "配置文件写入完成.\r\n正在启动项目...", code=1)))
        start_result = self.start_project(get)
        if not start_result["status"]:
            self.ws_err_exit(False, start_result["msg"] if "msg" in start_result else start_result["error_msg"], code=5)
        get._ws.send(json.dumps(self.wsResult(True, "项目创建成功!", code=-1)))
        get._ws.close()

    # 2024/7/16 上午9:31 从config_body构造 ecosystem
    def structure_ecosystem_for_config_body(self, get):
        '''
            @name 从config_body构造 ecosystem
        '''
        run_user = _check_run_user(get.run_user)
        if run_user is None:
            raise ValueError('运行用户不存在')
        get.run_user = run_user
        log_path = os.path.join(self.pm2_logs_path, get.project_name)
        if not os.path.exists(log_path):
            os.makedirs(log_path, 493, True)
        out_file = os.path.join(str(log_path), "out.log")
        if os.path.exists(out_file) and os.path.isfile(out_file):
            public.writeFile(out_file, "")
        err_file = os.path.join(str(log_path), "err.log")
        if os.path.exists(err_file) and os.path.isfile(err_file):
            public.writeFile(err_file, "")

        public.ExecShell("chown -R {user}:{user} {project_cwd}".format(user=shlex.quote(get.run_user), project_cwd=shlex.quote(log_path)))
        public.ExecShell("chmod 755 -R {}".format(shlex.quote(log_path)))
        public.set_own(out_file, get.run_user, get.run_user)
        public.set_mode(out_file, 755)
        public.set_own(err_file, get.run_user, get.run_user)
        public.set_mode(err_file, 755)

        uid_field = "uid: '{}',".format(get.run_user)
        gid_field = "gid: '{}',".format(get.run_user)
        cwd_field = 'cwd: "{}",'.format(get.project_cwd)
        out_file_field = 'out_file: "{}",'.format(out_file)
        error_file_field = 'error_file: "{}",'.format(err_file)
        log_date_format_field = 'log_date_format: "YYYY-MM-DD HH:mm:ss",'
        merge_logs_field = 'merge_logs: true,'

        name_re = re.compile(r'name:\s*(.*?),')
        name_match = name_re.search(get.config_body)
        name = name_match.group(1).strip().replace("'", "").replace('"', "").replace(",", "").strip() if name_match else ''
        get.pm2_name = name if name else get.project_name

        user_re = re.compile(r'user:\s*.*?,')
        uid_re = re.compile(r'uid:.*?,')
        gid_re = re.compile(r'gid:.*?,')
        cwd_re = re.compile(r'cwd:.*?,')
        out_file_re = re.compile(r'out_file:.*?,')
        error_file_re = re.compile(r'error_file:.*?,')
        log_date_format_re = re.compile(r'log_date_format:.*?,')
        merge_logs_re = re.compile(r'merge_logs:.*?,')

        # 无效的 user 字段替换为 uid，再统一刷新 uid/gid，避免重复插入
        if user_re.search(get.config_body):
            get.config_body = self.replace_or_add_field(get.config_body, user_re, uid_field)
        get.config_body = self.replace_or_add_field(get.config_body, uid_re, uid_field)
        get.config_body = self.replace_or_add_field(get.config_body, gid_re, gid_field)
        get.config_body = self.replace_or_add_field(get.config_body, cwd_re, cwd_field)
        get.config_body = self.replace_or_add_field(get.config_body, out_file_re, out_file_field)
        get.config_body = self.replace_or_add_field(get.config_body, error_file_re, error_file_field)
        get.config_body = self.replace_or_add_field(get.config_body, log_date_format_re, log_date_format_field)
        get.ecosystem = self.replace_or_add_field(get.config_body, merge_logs_re, merge_logs_field)

        # ecosystem 落盘：保证 pm2 start 读到的就是带 uid/gid 的配置文件
        target = get.config_file if get.get("config_file", "") else os.path.join(
            self.pm2_config_path, "{}.config.js".format(get.project_name))
        public.writeFile(target, get.ecosystem)
        get.ecosystem_file = target

    # 2024/7/15 下午3:19 构造 ecosystem
    def structure_ecosystem(self, get):
        '''
            @name 构造 ecosystem
        '''
        run_user = _check_run_user(get.run_user)
        if run_user is None:
            raise ValueError('运行用户不存在')
        get.run_user = run_user
        log_path = os.path.join(self.pm2_logs_path, get.project_name)
        if not os.path.exists(log_path):
            os.makedirs(log_path, 493, True)
        out_file = os.path.join(str(log_path), "out.log")
        if os.path.exists(out_file) and os.path.isfile(out_file):
            public.writeFile(out_file, "")
        err_file = os.path.join(str(log_path), "err.log")
        if os.path.exists(err_file) and os.path.isfile(err_file):
            public.writeFile(err_file, "")

        public.ExecShell("chown -R {user}:{user} {project_cwd}".format(user=shlex.quote(get.run_user), project_cwd=shlex.quote(log_path)))
        public.ExecShell("chmod 755 -R {}".format(shlex.quote(log_path)))
        public.set_own(out_file, get.run_user, get.run_user)
        public.set_mode(out_file, 755)
        public.set_own(err_file, get.run_user, get.run_user)
        public.set_mode(err_file, 755)

        exec_mode = "\"fork\","
        instances = ""
        if get.cluster > 1:
            exec_mode = "\"cluster\","
            instances = "\n            instances: \"{instances}\",".format(instances=get.cluster)

        env = ""
        if get.env != "":
            env = "\n            env: {env},".format(env=json.dumps(dict([i.split("=") for i in get.env.split("\n")])))
        get.ecosystem = '''module.exports = {{
    apps: [
        {{
            name: "{project_name}",
            namespace: "{project_name}",
            max_memory_restart: "{max_memory_restart}",
            uid: "{run_user}",
            gid: "{run_user}",
            exec_mode: {exec_mode}{instances}{env}
            cwd: "{project_cwd}",
            script: "{project_file}",
            args: "{project_args}",
            watch: {watch},
            out_file: {out_file},
            error_file: {error_file},
            log_date_format: "YYYY-MM-DD HH:mm:ss",
            merge_logs: true,
            interpreter: "{project_node}",
        }}
    ]
}}'''.format(
            project_name=get.project_name,
            max_memory_restart=get.max_memory_restart,
            run_user=get.run_user,
            exec_mode=exec_mode,
            instances=instances,
            env=env,
            project_cwd=get.project_cwd,
            project_file=get.project_file,
            project_args=get.project_args,
            # 兜底再归一化一次: 即使调用方漏做转换, 字符串 "false" 也不会被判为真
            watch="true" if to_bool(get.watch, False) else "false",
            out_file="\"{}/out.log\"".format(log_path),
            error_file="\"{}/err.log\"".format(log_path),
            project_node="/www/server/nodejs/{}/bin/node".format(get.nodejs_version),
        )
        # ecosystem 落盘：pm2 start 读取该文件，uid/gid 才真正生效
        ecosystem_file = os.path.join(self.pm2_config_path, "{}.config.js".format(get.project_name))
        public.writeFile(ecosystem_file, get.ecosystem)
        get.ecosystem_file = ecosystem_file

    # 2024/7/13 上午10:21 构造传统项目的启动脚本
    def structure_start_script(self, get):
        '''
            @name 构造传统项目的启动脚本
        '''
        last_env = self.get_last_env(get.nodejs_version)
        ecosystem_config_file = get.get("ecosystem_file", get.project_file)
        command = '''{last_env}
export NODE_PROJECT_NAME="{project_name}"
export HOME=/root
cd {project_cwd}
{pm2_cmd} start {ecosystem_config_file}'''.format(
            last_env=last_env,
            project_name=get.project_name,
            project_cwd=get.project_cwd,
            ecosystem_config_file=ecosystem_config_file,
            pm2_cmd=self.pm2_cmd,
        )

        get.config_file = ecosystem_config_file
        get.config_body = get.ecosystem
        get.project_script = command

    # 2024/7/13 上午10:12 启动项目
    def start_project(self, get):
        '''
            @name 启动项目
        '''
        # 检测pm2项目已存在,则先停止
        self.stop_project(get)

        project_find = self.get_project_find(get.project_name)
        if not project_find: return public.returnResult(False, "项目不存在", code=5)

        project_find = self.get_project_find(get.project_name)
        if project_find['edate'] != "0000-00-00" and project_find['edate'] < datetime.datetime.today().strftime("%Y-%m-%d"):
            return public.returnResult(False, "当前项目已过期，请重新设置项目到期时间", code=5)

        self._update_project(get.project_name, project_find)
        if not os.path.exists(project_find['path']):
            error_msg = '启动失败，Nodejs项目{}，运行目录{}不存在!'.format(get.project_name, project_find['path'])
            public.WriteLog(self.log_name, error_msg)
            return public.returnResult(False, error_msg, code=5)

        # 前置准备
        project_script = project_find['project_config']['project_script'].strip().replace('  ', ' ')
        log_file = "{}/{}.log".format(project_find['project_config']["log_path"], project_find["name"])
        if not project_script: return public.returnResult(True, "未配置启动脚本")

        public.writeFile(log_file, '')
        public.ExecShell('chmod 777 {}'.format(log_file))
        # 生成启动脚本
        start_cmd = project_script
        script_file = "{}/{}.sh".format(self.node_run_scripts, get.project_name)
        public.writeFile(script_file, start_cmd)

        # 执行脚本文件（root 执行，daemon 归 root；进程用户由 ecosystem 的 uid/gid 指定）
        self._invalidate_pm2_cache()
        res = public.ExecShell("bash {}".format(script_file), env=os.environ.copy(), timeout=20)
        if res == "Timed out":
            return public.returnResult(False, "操作超时", code=5)
        stdout, stderr = res
        self._invalidate_pm2_cache()
        public.writeFile(log_file, stdout + stderr)

        if stderr:
            return public.returnResult(False, '启动失败: {}'.format(stderr), code=5)

        self.start_by_user(project_find["id"])
        return public.returnResult(True, '启动成功')

    # 2024/7/12 上午9:58 停止项目
    def stop_project(self, get):
        '''
            @name 停止项目
            @author hwliang<2021-08-09>
            @param get<dict_obj>{
                project_name: string<项目名称>
            }
            @return dict
        '''
        project_find = self.get_project_find(get.project_name)
        if not project_find: return public.returnResult(False, '项目不存在', code=5)
        if project_find['edate'] != "0000-00-00" and project_find['edate'] < datetime.datetime.today().strftime("%Y-%m-%d"):
            return public.returnResult(False, '当前项目已过期，请重新设置项目到期时间', code=5)
        nodejs_version = project_find['project_config'].get("nodejs_version", None)
        self.get_pm2_cmd(nodejs_version)
        if self.pm2_cmd is None:
            return public.returnResult(False, '未检测到pm2，请先安装pm2或切换node版本后再试', code=5)
        pm2_name = project_find['project_config'].get('pm2_name', get.project_name)
        owner, pm2_home, item = self._resolve_owner(name=pm2_name)
        if owner is None:
            return public.returnResult(True, '项目未启动')  # 幂等
        stdout, stderr = public.ExecShell("{} stop {}".format(self.pm2_cmd, item['name']),
                                          env=self._pm2_env_for(owner, pm2_home), timeout=20)
        self._invalidate_pm2_cache()
        if stderr:
            return public.returnResult(False, '停止失败: {}'.format(stderr), code=5)
        return public.returnResult(True, '停止成功')

    # 2024/7/17 上午11:09 重启项目
    def restart_project(self, get):
        '''
            @name 重启项目
            @author hwliang<2021-08-09>
            @param get<dict_obj>{
                project_name: string<项目名称>
            }
            @return
        '''
        project_find = self.get_project_find(get.project_name)
        if project_find:
            if project_find['edate'] != "0000-00-00" and project_find['edate'] < datetime.datetime.today().strftime("%Y-%m-%d"):
                return public.returnResult(False, '当前项目已过期，请重新设置项目到期时间', code=5)
        # 2024.9.8 修复: 项目未启动时 stop_project 会返回失败，此处忽略 stop 结果继续 start，
        # 使"未启动项目直接重启"等价于启动(与旧版 nodejsModel/java/python 语义一致)
        self.stop_project(get)
        res = self.start_project(get)
        if not res['status']: return res
        return public.returnResult(True, '重启成功')
