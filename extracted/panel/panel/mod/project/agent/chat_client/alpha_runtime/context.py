"""Coding Harness 的通用项目路径发现。"""

import ipaddress
import os
from typing import Dict, List, Optional

from .php_context import PHP_MARKER_HEADS, discover_php_markers, wordpress_component_path
from .site_source import _clean_path


def discover_project_guides(project_root, git_root=None):
    """git_root 须经 Resolver 校验站点归属；最多查 8 层、给 3 个路径。

    优先 AGENTS.md，无发现才查 CLAUDE.md。
    """
    root = _clean_path(project_root)
    if not root:
        return []
    boundary = _clean_path(git_root) or root
    try:
        if os.path.commonpath((root, boundary)) != boundary:
            boundary = root
    except ValueError:
        boundary = root
    directories = []
    current = root
    for _ in range(8):
        directories.append(current)
        if current == boundary:
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for name in ('AGENTS.md', 'CLAUDE.md'):
        paths = []
        for directory in directories:
            path = os.path.join(directory, name)
            try:
                if os.path.isfile(path):
                    paths.append(path)
                    if len(paths) == 3:
                        return paths
            except OSError:
                continue
        if paths:
            return paths
    return []


class ProjectContextResolver:
    """从真实绝对路径发现项目；不读取 UI 或站点状态。"""

    MANIFEST_TYPES = {
        "package.json": "node",
        "pyproject.toml": "python",
        "requirements.txt": "python",
        "composer.json": "php",
        "go.mod": "go",
        "Cargo.toml": "rust",
        "pom.xml": "java",
        "build.gradle": "gradle",
        "build.gradle.kts": "gradle",
        "settings.gradle": "gradle",
        "settings.gradle.kts": "gradle",
    }
    SOURCE_EXTENSIONS = frozenset({
        ".c", ".cc", ".cpp", ".cs", ".css", ".go", ".h", ".hpp",
        ".html", ".htm", ".java", ".js", ".jsx", ".kt", ".kts",
        ".lua", ".m", ".mm", ".php", ".phtml", ".inc", ".pl", ".py", ".rb", ".rs",
        ".scss", ".sh", ".sql", ".svelte", ".swift", ".ts", ".tsx",
        ".vue",
    })
    PANEL_PROJECT_TYPES = {
        "php": "php",
        "phpmod": "php",
        "wp2": "php",
        "wordpress": "php",
        "python": "python",
        "node": "node",
        "nodejs": "node",
        "java": "java",
        "go": "go",
        "html": "html",
        "static": "html",
        "net": "dotnet",
        "dotnet": "dotnet",
    }

    @staticmethod
    def _is_known_system_path(path: str) -> bool:
        """低置信度后缀发现不得把常见系统树提升为代码项目。"""
        absolute = os.path.normcase(os.path.abspath(path))
        roots = ["/bin", "/dev", "/etc", "/proc", "/run", "/sbin", "/sys", "/usr", "/var"]
        if os.name == "nt":
            roots = [
                os.environ.get("SystemRoot", r"C:\Windows"),
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            ]
        for root in roots:
            root = os.path.normcase(os.path.abspath(root))
            try:
                if os.path.commonpath([root, absolute]) == root:
                    return True
            except ValueError:
                continue
        return False

    def __init__(self, max_parent_levels: int = 16, site_source=None):
        self.max_parent_levels = max(1, int(max_parent_levels))
        self.site_source = site_source
        # begin_turn() 定义一个用户轮；轮内复用面板身份，避免每个文件工具
        # 都重复查询 sites 表，下一用户轮再按需刷新。
        self._site_snapshot = None

    def begin_turn(self):
        """开始新用户轮次；丢弃上轮站点快照，轮次内仍按需读取并复用。"""
        self._site_snapshot = None

    def _sites(self):
        """返回本用户轮内的可信面板站点快照；读取失败视为空。"""
        if self._site_snapshot is None:
            try:
                sites = self.site_source.list_sites() if self.site_source else []
            except Exception:
                sites = []
            self._site_snapshot = [
                item for item in (sites or []) if isinstance(item, dict)
            ]
        return self._site_snapshot

    @classmethod
    def _panel_project_type(cls, value):
        if not isinstance(value, str):
            return None
        return cls.PANEL_PROJECT_TYPES.get(value.strip().lower())

    def _matching_site(self, path):
        """按 canonical 最长前缀返回唯一面板站点；冲突或无匹配返回 None。"""
        canonical = self.canonical_path(path)
        if canonical is None:
            return None
        matched = []
        for site in self._sites():
            name = site.get("name")
            raw_root = site.get("site_root")
            if (not isinstance(name, str) or not name
                    or not isinstance(raw_root, str) or not raw_root):
                continue
            site_root = self.canonical_path(raw_root)
            if site_root is None:
                continue
            try:
                if os.path.commonpath([canonical, site_root]) != site_root:
                    continue
            except ValueError:
                continue
            matched.append((site, site_root))
        if not matched:
            return None
        matched.sort(key=lambda item: len(item[1]), reverse=True)
        best_len = len(matched[0][1])
        if len(matched) > 1 and len(matched[1][1]) == best_len:
            return None
        return matched[0]

    def resolve_site(self, project_root):
        """从本轮站点身份快照返回唯一匹配站点。"""
        matched = self._matching_site(project_root)
        return matched[0] if matched is not None else None

    @staticmethod
    def canonical_path(path: str) -> Optional[str]:
        if not isinstance(path, str) or not path or not os.path.isabs(path):
            return None
        try:
            return os.path.normcase(os.path.realpath(os.path.abspath(path)))
        except (OSError, ValueError):
            return None

    @classmethod
    def _manifest_names(cls, directory: str) -> List[str]:
        """已知文件名直查；目录无法枚举时作为不降覆盖能力的回退。"""
        found = []
        for name in cls.MANIFEST_TYPES:
            try:
                if os.path.isfile(os.path.join(directory, name)):
                    found.append(name)
            except OSError:
                continue
        return sorted(found)

    @staticmethod
    def _has_git_marker(directory: str) -> bool:
        marker = os.path.join(directory, ".git")
        try:
            return os.path.isdir(marker) or os.path.isfile(marker)
        except OSError:
            return False

    @classmethod
    def _directory_markers(cls, directory: str):
        """同层枚举最多 256 项；大目录/受限目录回退固定路径检查。"""
        manifests = []
        has_git = False
        php_names = set()
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= 256:
                        return (cls._manifest_names(directory), cls._has_git_marker(directory),
                                discover_php_markers(directory))
                    name = entry.name
                    if name in cls.MANIFEST_TYPES and entry.is_file():
                        manifests.append(name)
                    elif name == ".git" and (entry.is_dir() or entry.is_file()):
                        has_git = True
                    if name in PHP_MARKER_HEADS:
                        php_names.add(name)
            return sorted(manifests), has_git, discover_php_markers(directory, php_names)
        except OSError:
            # POSIX 目录可能允许按已知名称 stat，却不允许列目录；保持旧覆盖。
            return (cls._manifest_names(directory), cls._has_git_marker(directory),
                    discover_php_markers(directory))

    def resolve(self, path: str, source: str = "file") -> Optional[Dict]:
        """按项目事实确定置信度，cwd 来源不单独降级；无 coding 候选时返回 None。"""
        canonical = self.canonical_path(path)
        if canonical is None:
            return None

        # 项目归属使用调用者提供的词法路径；软链接目标不应把所属项目带出其父目录。
        lexical = os.path.normcase(os.path.abspath(path))

        try:
            is_directory = os.path.isdir(lexical)
        except OSError:
            is_directory = False
        start = lexical if is_directory else os.path.dirname(lexical)
        if not start:
            return None

        nearest_manifest_dir = None
        nearest_manifests = []
        manifest_level = self.max_parent_levels
        php_root = None
        php_level = self.max_parent_levels
        php_marker = None
        wordpress_root = None
        git_root = None
        git_level = self.max_parent_levels
        current = start

        def _within(candidate, parent):
            try:
                return os.path.commonpath([candidate, parent]) == parent
            except ValueError:
                return False

        for level in range(self.max_parent_levels):
            manifests, has_git, marker = self._directory_markers(current)
            # 标准 vendor 内依赖的 composer.json 属于外层项目；依赖自身有
            # 独立 Git 根时仍保留其项目边界。
            vendor_root = os.path.join(current, 'vendor')
            dependency_manifest = (
                nearest_manifest_dir is not None
                and 'composer.json' in nearest_manifests and 'composer.json' in manifests
                and _within(nearest_manifest_dir, vendor_root)
                and not (git_root and _within(git_root, vendor_root))
            )
            if manifests and (nearest_manifest_dir is None or dependency_manifest):
                nearest_manifest_dir = current
                nearest_manifests = manifests
                manifest_level = level
            bedrock_core = (
                marker and marker['framework'] == 'WordPress/Bedrock'
                and php_marker and php_marker['framework'] == 'WordPress'
                and _within(php_root, os.path.join(current, 'web', 'wp'))
                and not (git_root and _within(git_root, os.path.join(current, 'web', 'wp')))
            )
            if bedrock_core and nearest_manifest_dir and _within(nearest_manifest_dir, os.path.join(current, 'web', 'wp')):
                nearest_manifest_dir = current if manifests else None
                nearest_manifests = manifests
                manifest_level = level if manifests else self.max_parent_levels
            if marker and (php_root is None or bedrock_core):
                php_root, php_level, php_marker = current, level, marker
            if marker and (marker['framework'] == 'WordPress/Bedrock'
                           or marker['framework'] == 'WordPress' and wordpress_root is None):
                wordpress_root = current
            if has_git and git_root is None:
                git_root = current
                git_level = level
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent

        site_match = self._matching_site(lexical)
        panel_type = (
            self._panel_project_type(site_match[0].get("project_type"))
            if site_match else None
        )

        def _inside_managed_site(candidate):
            if site_match is None or panel_type is None:
                return True
            try:
                canonical = self.canonical_path(candidate)
                return (canonical is not None
                        and os.path.commonpath([site_match[1], canonical]) == site_match[1])
            except ValueError:
                return False

        manifest_is_local = (
            nearest_manifest_dir is not None
            and _inside_managed_site(nearest_manifest_dir)
        )
        git_is_local = git_root is not None and _inside_managed_site(git_root)
        php_is_local = php_root is not None and _inside_managed_site(php_root)

        if (php_is_local and git_is_local and git_level < php_level
                and (not manifest_is_local or git_level < manifest_level)):
            root = git_root
            manifests = self._manifest_names(root)
            fact_source = "git"
            confidence = "high"
        elif php_is_local and (not manifest_is_local or php_level <= manifest_level):
            root = php_root
            manifests = nearest_manifests if root == nearest_manifest_dir else self._manifest_names(root)
            fact_source = "php_markers"
            confidence = "high"
        elif manifest_is_local:
            root = nearest_manifest_dir
            manifests = nearest_manifests
            fact_source = "manifest"
            confidence = "high"
        elif git_is_local:
            root = git_root
            manifests = self._manifest_names(root)
            fact_source = "git"
            confidence = "high"
        elif site_match is not None and panel_type is not None:
            # 面板已登记的语言项目是可信事实；Manifest/Git 仍优先，以保留
            # 站点内嵌套子项目的更精确代码根。
            root = site_match[1]
            manifests = self._manifest_names(root)
            fact_source = "panel_site"
            confidence = "high"
        elif nearest_manifest_dir is not None:
            root = nearest_manifest_dir
            manifests = nearest_manifests
            fact_source = "manifest"
            confidence = "high"
        elif git_root is not None:
            root = git_root
            manifests = self._manifest_names(root)
            fact_source = "git"
            confidence = "high"
        else:
            basename = os.path.basename(lexical)
            extension = os.path.splitext(basename)[1].lower()
            is_manifest_target = basename in self.MANIFEST_TYPES
            if is_directory or (not is_manifest_target and extension not in self.SOURCE_EXTENSIONS):
                return None
            if not is_manifest_target and self._is_known_system_path(lexical):
                return None
            root = start
            manifests = [basename] if is_manifest_target else []
            fact_source = "source_file"
            confidence = "low"

        # 面板语言事实也可补全仅由 Git 确认、但没有 Manifest 的项目；若存在
        # Manifest，其更具体的语言事实继续覆盖面板类型。
        project_type = panel_type
        for manifest in manifests:
            project_type = self.MANIFEST_TYPES.get(manifest)
            if project_type:
                break

        # PHP 应用可同时含前端 package.json；面板站点根/成组 PHP 特征确认后
        # 不把整站误判成 Node，但独立嵌套前端项目仍沿用自己的 Manifest。
        component = wordpress_component_path(root, wordpress_root)
        component_root = component and component.count('/') == (3 if component.startswith('web/app/') else 2)
        if (root == php_root or 'composer.json' in manifests
                or (component_root and (not manifests or manifests == ['package.json']))
                or (panel_type == 'php' and site_match
                    and self.canonical_path(root) == site_match[1])):
            project_type = 'php'
        elif project_type is None and os.path.splitext(lexical)[1].lower() in ('.php', '.phtml', '.inc'):
            project_type = 'php'

        context = {
            "project_root": self.canonical_path(root),
            "git_root": self.canonical_path(git_root) if git_is_local else None,
            "project_type": project_type,
            "manifests": manifests,
            "source": fact_source,
            "confidence": confidence,
        }
        if root == php_root and php_marker:
            context['php_markers'] = php_marker['markers']
        if wordpress_root and self.canonical_path(root) != self.canonical_path(wordpress_root):
            context['wordpress_root'] = self.canonical_path(wordpress_root)
        return context

    def resolve_web_runtime(self, project_root):
        """返回高置信度 WebRuntimeContext 或 None；无站点映射/冲突/低置信度返回 None。

        按站点根目录对 project_root 做最长路径前缀匹配；站点目录必须完整覆盖
        项目路径（commonpath == site_root）。多个站点目录深度并列视为冲突，不武断
        选择。返回结构：
            {"site_root", "public_urls", "origin": {"host", "address", "scheme", "port"}}
        补充事实：{"ssl"}。origin 仅由本方法从可信站点事实生成，
        模型不能提供、覆盖或自造 Host。
        """
        if self.site_source is None:
            return None
        matched = self._matching_site(project_root)
        if matched is None:
            return None
        site, site_root = matched

        try:
            vhost = self.site_source.site_vhost(site['name'])
        except Exception:
            return None
        # 配置不可用时停止检查，避免猜用 HTTP 80 而命中其他站点。
        if not isinstance(vhost, dict) or not vhost:
            return None

        scheme_https = bool(vhost.get('ssl'))
        server_names = vhost.get('server_names') or []
        server_names = [
            host.strip() for host in server_names
            if isinstance(host, str) and host.strip()
            and host.strip() != "_"
            and not any(mark in host for mark in ("*", "$", "~", "/", "\\"))
        ]
        # IP 常被面板放在 server_name 首位，但不能作为域名证书的 SNI。
        # 同一 vhost 存在域名时优先域名；只有纯 IP 站点才保留 IP。
        domain_names = []
        for host in server_names:
            try:
                ipaddress.ip_address(host.strip("[]"))
            except ValueError:
                domain_names.append(host)
        primary_host = (
            domain_names[0] if domain_names else
            server_names[0] if server_names else site['name']
        )
        listen_port = int(vhost['listen_port']) if vhost.get('listen_port') else None

        def _public_url(scheme, host):
            if scheme == "https":
                # https 标准端口 443 不带；非 443（含 80 但站点是 ssl）必须带端口。
                if listen_port not in (None, 443):
                    return "https://{}:{}".format(host, listen_port)
                return "https://" + host
            # http 标准端口 80 不带；非 80 必须带端口（含 443）。
            if listen_port not in (None, 80):
                return "http://{}:{}".format(host, listen_port)
            return "http://" + host

        public_urls = []
        if scheme_https:
            public_urls.append(_public_url("https", primary_host))
            public_urls.append(_public_url("http", primary_host))
        else:
            public_urls.append(_public_url("http", primary_host))
        aliases = domain_names if domain_names else server_names
        for host in aliases:
            if host == primary_host:
                continue
            public_urls.append(_public_url("https" if scheme_https else "http", host))

        origin = {
            'host': primary_host,
            'address': '127.0.0.1',
            'scheme': 'https' if scheme_https else 'http',
            'port': listen_port or (443 if scheme_https else 80),
        }

        return {
            'site_root': site_root,
            'public_urls': public_urls,
            'origin': origin,
            'ssl': scheme_https,
        }
