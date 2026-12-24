"""只读面板站点事实读取：sites 表 + vhost 配置。

PanelSiteSource 按需加载 public；SiteSource 隔离数据读取实现。只读，
不启动/重载/清缓存/改配置。
"""

import json
import os
import re
from typing import Dict, List, Optional


_TEXT_CONTROL = re.compile(r'[\x00-\x1f\x7f]')
_SITE_TYPES = {
    'php': 'PHP', 'phpmod': 'PHP', 'wp2': 'PHP', 'wordpress': 'PHP',
    'html': 'HTML', 'static': 'HTML', 'node': 'Node', 'nodejs': 'Node',
    'python': 'Python', 'java': 'Java', 'go': 'Go',
}


def _clean_text(value, limit=128, pattern=None):
    if not isinstance(value, str):
        return None
    if _TEXT_CONTROL.search(value):
        return None
    value = value.strip()
    if not value or len(value) > limit:
        return None
    if pattern and re.fullmatch(pattern, value) is None:
        return None
    return value


def _clean_path(value):
    value = _clean_text(value, 512)
    if value is None or not os.path.isabs(value) or '$' in value or '%' in value:
        return None
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(value)))
    except (OSError, ValueError):
        return None


def _clean_port(value):
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, str)):
        return None
    if isinstance(value, str) and not value.isdigit():
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _site_type(value):
    if not isinstance(value, str):
        return None
    return _SITE_TYPES.get(value.strip().lower())


def _parse_config(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or len(value) > 1024 * 1024:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_path(config, *keys):
    for key in keys:
        value = _clean_path(config.get(key))
        if value:
            return value
    return None


def _first_text(config, keys, limit=128, pattern=r'[A-Za-z0-9._:+-]+'):
    for key in keys:
        value = _clean_text(config.get(key), limit, pattern)
        if value:
            return value
    return None


def _map_project_config(site_type, config):
    """按项目类型映射固定白名单；未知字段和命令字符串均不传播。"""
    result = {}
    runtime = {
        'PHP': 'php', 'HTML': 'static', 'Node': 'node', 'Python': 'python',
        'Java': 'java', 'Go': 'go',
    }.get(site_type)
    if runtime:
        result['runtime'] = runtime

    if site_type == 'HTML':
        result['work_dir'] = _first_path(config, 'path')
    elif site_type == 'Node':
        result.update({
            'work_dir': _first_path(config, 'project_cwd', 'path'),
            'run_user': _first_text(config, ('run_user',)),
            'runtime_version': _first_text(config, ('nodejs_version',), pattern=r'[A-Za-z0-9._+ -]+'),
            'manager': _first_text(config, ('project_type',)),
            'start_target': _first_path(config, 'project_file'),
            'app_port': _clean_port(config.get('port')),
        })
    elif site_type == 'Python':
        result.update({
            'work_dir': _first_path(config, 'path', 'project_path'),
            'run_user': _first_text(config, ('user', 'run_user')),
            'runtime_version': _first_text(config, ('version',), pattern=r'[A-Za-z0-9._+ -]+'),
            'runtime_path': _first_path(config, 'python_bin', 'vpath'),
            'manager': _first_text(config, ('stype',)),
            'start_target': _first_path(config, 'rfile'),
            'app_port': _clean_port(config.get('port')),
        })
    elif site_type == 'Java':
        result.update({
            'run_user': _first_text(config, ('run_user', 'user')),
            'runtime_path': _first_path(config, 'project_jdk'),
            'manager': 'panel_service',
            'start_target': _first_path(config, 'project_jar'),
            'app_port': _clean_port(config.get('port')),
        })
    elif site_type == 'Go':
        result.update({
            'run_user': _first_text(config, ('run_user', 'user')),
            'manager': 'panel_service',
            'start_target': _first_path(config, 'project_exe'),
            'app_port': _clean_port(config.get('port')),
        })
    return {key: value for key, value in result.items() if value is not None}


class SiteSource:
    """Resolver 使用的只读站点数据源接口。"""

    def list_sites(self) -> List[Dict]:
        """所有站点的身份字段；失败返回 []。"""
        raise NotImplementedError

    def site_vhost(self, name: str) -> Optional[Dict]:
        """站点的 {listen_port, ssl, server_names}；无则 None。"""
        raise NotImplementedError

    def project_facts(self, site, project_root):
        """站点的公开配置快照；无可用配置时返回空事实。"""
        return {}


# vhost 配置文件名前缀；标准 PHP 站点为 {name}.conf，项目站点带类型前缀。
_VHOST_PREFIXES = ("", "node_", "java_", "go_", "python_", "other_",
                   "net_", "html_", "ai_")


class PanelSiteSource(SiteSource):
    """从面板 sites 表与 vhost 配置只读站点事实。

    import public 或查询失败一律降级为空，不抛给调用方；不触发任何服务操作。
    """

    def __init__(self, setup_path=None):
        # 未指定 setup_path 时从 public.get_setup_path() 获取。
        self._setup_path = setup_path

    def _public(self):
        import public
        return public

    def _webserver(self, public):
        try:
            return public.get_webserver()
        except Exception:
            return "nginx"

    def list_sites(self):
        try:
            public = self._public()
            rows = public.M('sites').field('id,name,path,project_type,status').select()
        except Exception:
            return []
        result = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            name = row.get('name')
            path = row.get('path')
            if not name or not path:
                continue
            result.append({
                'site_id': row.get('id'),
                'name': name,
                'site_root': os.path.normcase(os.path.abspath(path)),
                'project_type': row.get('project_type') or '',
                'status': row.get('status'),
            })
        return result

    def project_facts(self, site, project_root):
        """读取一次站点配置并返回可公开的项目事实；失败时返回空事实。"""
        if not isinstance(site, dict) or site.get('site_id') is None:
            return {}
        root = _clean_path(project_root)
        if root is None:
            return {}
        try:
            public = self._public()
            row = public.M('sites').where('id=?', (site['site_id'],)).field(
                'name,path,project_type,project_config').find()
        except Exception:
            return {}
        if not isinstance(row, dict) or not row:
            return {}

        site_type = _site_type(row.get('project_type') or site.get('project_type'))
        name = _clean_text(row.get('name') or site.get('name'), 253, r'[A-Za-z0-9._:-]+')
        config = dict(_parse_config(row.get('project_config')))
        row_path = _clean_path(row.get('path'))
        if row_path and not _clean_path(config.get('path')):
            config['path'] = row_path
        facts = {
            'project_root': root,
            'site_name': name,
            'site_type': site_type,
            'project_config': _map_project_config(site_type, config),
        }
        vhost = self._project_vhost(name, site_type) if name else {}
        facts['project_config'].update({
            key: value for key, value in vhost.items()
            if key not in facts['project_config']
        })
        return facts

    def _project_vhost(self, name, site_type):
        """只提取 vhost 中明确且唯一的项目事实，不使用 WebCheck 默认值。"""
        try:
            public = self._public()
            webserver = public.get_webserver()
            setup = self._setup_path or public.get_setup_path()
        except Exception:
            return {}
        if webserver not in ('nginx', 'apache', 'openlitespeed'):
            return {}
        prefixes = ('',) if site_type in ('PHP', 'HTML', 'Python') else {
            'Node': ('node_',),
            'Java': ('java_',),
            'Go': ('go_',),
        }.get(site_type, ())
        conf = None
        for prefix in prefixes:
            candidate = os.path.join(setup, 'panel', 'vhost', webserver, prefix + name + '.conf')
            try:
                if os.path.isfile(candidate):
                    conf = public.readFile(candidate)
                    break
            except Exception:
                continue
        if not isinstance(conf, str) or not conf:
            return {}
        clean = re.sub(r'(?m)^[ \t]*#.*$', '', conf)
        roots = []
        if webserver == 'nginx':
            roots = re.findall(r'(?m)^\s*root\s+([^;]+);', clean)
        elif webserver == 'apache':
            roots = re.findall(r'''(?im)^[ \t]*DocumentRoot[ \t]+("[^"\r\n]+"|'[^'\r\n]+'|[^\s#]+)''', clean)
        roots = {_clean_path(value.strip().strip('"\'')) for value in roots}
        result = {'manager': webserver}
        if len(roots) == 1 and None not in roots:
            result['serve_root'] = roots.pop()
        if site_type == 'PHP':
            versions = re.findall(r'(?m)^\s*include\s+[^;\r\n]*enable-php-([0-9]{2,3})\.conf\s*;', clean)
            versions += re.findall(r'(?im)^\s*SetHandler\s+[^\r\n]*php-cgi-([0-9]{2,3})\.sock', clean)
            versions = set(versions)
            if len(versions) == 1:
                version = versions.pop()
                result['runtime_version'] = version[0] + '.' + version[1:]
                # 只检查站点对应版本的固定 CLI 路径，不枚举安装目录或执行 PHP。
                cli = _clean_path(os.path.join(setup, 'php', version, 'bin', 'php'))
                if cli:
                    try:
                        if os.path.isfile(cli) and os.access(cli, os.X_OK):
                            result['runtime_path'] = cli
                    except OSError:
                        pass
        return result

    def site_vhost(self, name):
        try:
            public = self._public()
            webserver = self._webserver(public)
            setup = self._setup_path or public.get_setup_path()
        except Exception:
            return None
        vhost_dir = os.path.join(setup, 'panel', 'vhost', webserver)
        conf = None
        for prefix in _VHOST_PREFIXES:
            candidate = os.path.join(vhost_dir, prefix + name + '.conf')
            try:
                if os.path.isfile(candidate):
                    conf = public.readFile(candidate)
                    break
            except Exception:
                continue
        if not conf:
            return None
        if webserver == 'nginx':
            return self._parse_nginx(conf)
        if webserver == 'apache':
            return self._parse_apache(conf)
        # openlitespeed：监听端口在全局 httpd_config、域名在 virtualhost 名，最小闭环不展开。
        return {'listen_port': 80, 'ssl': False, 'server_names': []}

    def _parse_nginx(self, conf):
        is_ssl = bool(re.search(r'ssl_certificate\s+', conf))
        listen_ports = re.findall(r'listen\s+([0-9]+)', conf)
        # SSL vhost 常含 `listen 80;` + `listen 443 ssl;`，优先取带 ssl 的端口。
        if is_ssl:
            ssl_port = re.search(r'listen\s+([0-9]+)\s+ssl\b', conf)
            if ssl_port:
                listen_ports = [ssl_port.group(1)]
        server_names = []
        match = re.search(r'server_name\s+([^;]+);', conf)
        if match:
            server_names = [s.strip() for s in match.group(1).split() if s.strip()]
        return {
            'listen_port': int(listen_ports[0]) if listen_ports else 80,
            'ssl': is_ssl,
            'server_names': server_names,
        }

    def _parse_apache(self, conf):
        is_ssl = bool(re.search(r'SSLCertificateFile\s+', conf))
        vhost_ports = re.findall(
            r'<VirtualHost\s+[^>\n]*:([0-9]+)\s*>', conf, re.IGNORECASE)
        listen_ports = re.findall(r'^\s*Listen\s+([0-9]+)\b', conf, re.MULTILINE)
        ports = vhost_ports or listen_ports
        if is_ssl:
            ports = [port for port in ports if port != '80'] or ['443']
        server_names = []
        match = re.search(r'ServerName\s+([^\n]+)', conf)
        if match:
            server_names = [match.group(1).strip()]
        return {
            'listen_port': int(ports[0]) if ports else 80,
            'ssl': is_ssl,
            'server_names': server_names,
        }
