"""项目配置快照与动态文件保护提示。"""

from html import escape

from .site_source import _clean_path, _clean_text


MAX_SNAPSHOT_CHARS = 600
MAX_SNAPSHOT_ITEMS = 6


def build_project_snapshot(project_root, project, facts=None, coding_facts=None, guide_paths=None):
    """格式化首次发现的项目配置；未知字段不进入模型上下文。"""
    root = _clean_path(project_root)
    if not root:
        return None
    facts = facts if isinstance(facts, dict) else {}
    coding = coding_facts if isinstance(coding_facts, dict) else {}
    context = project.get('context', {}) if isinstance(project, dict) else {}
    context = context if isinstance(context, dict) else {}
    project_type = _clean_text(context.get('project_type'), 32, r'[A-Za-z0-9._-]+')
    hosting_type = _clean_text(facts.get('site_type'), 32, r'[A-Za-z0-9._-]+')
    site_type = project_type or hosting_type
    name = _clean_text(facts.get('site_name'), 253, r'[A-Za-z0-9._:-]+')
    identity = '({})'.format(site_type) if site_type else ''
    label = root + (' ' + identity if identity else '')
    if name:
        label += '；站点 ' + name
    lines = [
        '这是项目首次被发现时的配置快照，可能已过时。',
        '- 项目: ' + label,
    ]
    ending = '仅作上下文参考；如需依赖请先核实当前配置。'

    def render(items):
        return '<runtime_context root="{}">\n{}\n</runtime_context>'.format(
            escape(root, quote=True), escape('\n'.join(items + [ending]), quote=False))

    # 对最终转义后的完整消息计量；保留完整 XML 和完整字段。
    if len(render(lines)) > MAX_SNAPSHOT_CHARS:
        # root 属性保留完整路径；先移除正文重复路径，再退让其他基础信息。
        compact = identity + ('；站点 ' + name if name else '')
        lines[1:] = ['- 项目: ' + compact] if compact else []
        if len(render(lines)) > MAX_SNAPSHOT_CHARS and name:
            lines[1:] = ['- 项目: ' + identity] if identity else []
        if len(render(lines)) > MAX_SNAPSHOT_CHARS:
            lines[0] = '首次发现快照，配置可能已过时。'
            ending = '依赖前请核实当前配置。'
        if len(render(lines)) > MAX_SNAPSHOT_CHARS:
            lines[1:] = []
        if len(render(lines)) > MAX_SNAPSHOT_CHARS:
            return None

    def add(title, value):
        if len(lines) - 1 >= MAX_SNAPSHOT_ITEMS:
            return False
        value = _clean_text(value, 512)
        if value:
            line = '- {}: {}'.format(title, value)
            if len(render(lines + [line])) <= MAX_SNAPSHOT_CHARS:
                lines.append(line)
                return True
        return False

    def add_items(title, values, limit=3):
        if not isinstance(values, list):
            return False
        clean = []
        for value in values[:limit]:
            value = _clean_text(value, 160)
            if value:
                clean.append(value)
        while clean:
            if add(title, ', '.join(clean)):
                return True
            clean.pop()
        return False

    if isinstance(guide_paths, list):
        guides = [_clean_text(path, 512) for path in guide_paths[:3]]
        guides = [path for path in guides if path]
        while guides:
            if add('项目指南（按需 Read）', ', '.join(guides)):
                break
            guides.pop()

    git_root = _clean_path(context.get('git_root'))
    if git_root and git_root != root:
        add('仓库根', git_root)
    frameworks = coding.get('frameworks')
    version = _clean_text(coding.get('wordpress_version'), 32, r'[A-Za-z0-9._-]+')
    if version and isinstance(frameworks, list):
        frameworks = [value + '; 文件版本 ' + version for value in frameworks if isinstance(value, str)]
    add_items('框架', frameworks, limit=1)
    config = facts.get('project_config')
    config = config if isinstance(config, dict) else {}
    # 嵌套前端等子项目使用自己的语言类型，父站点的 PHP 配置不当作其运行时。
    family = {'gradle': 'java', 'nodejs': 'node'}
    if project_type and hosting_type:
        project_family = family.get(project_type.lower(), project_type.lower())
        hosting_family = family.get(hosting_type.lower(), hosting_type.lower())
        if project_family != hosting_family:
            config = {}
    php_parts = []
    requirement = _clean_text(coding.get('php_requirement'), 80)
    minimum = _clean_text(coding.get('wordpress_php_requirement'), 32)
    if requirement:
        php_parts.append('声明要求 ' + requirement)
    elif minimum:
        php_parts.append('WordPress 要求 >=' + minimum)
    candidate = None
    if site_type and site_type.lower() == 'php':
        panel_version = _clean_text(config.get('runtime_version'), 64)
        if panel_version:
            php_parts.append('面板配置版本 ' + panel_version)
        candidate = _clean_path(config.get('runtime_path'))
    scripts = coding.get('scripts')
    entries = []
    if isinstance(scripts, list):
        entries = [_clean_text(value, 48, r'[A-Za-z][A-Za-z0-9_.:-]*') for value in scripts[:3]]
        entries = [name for name in entries if name]
    available = {'scripts'} if entries else set()
    for key in ('check_entries', 'check_configs'):
        values = coding.get(key)
        if isinstance(values, list) and any(_clean_text(value, 160) for value in values[:3]):
            available.add(key)

    def add_verification(cli):
        if cli:
            added = add_items('Composer run 脚本（项目根，用上述 CLI）', entries)
            if entries:
                return added
        else:
            added = add_items('验证入口（项目根）', ['composer run ' + name for name in entries])
        if not added:
            title = '验证文件（项目根，用上述 CLI）' if cli else '已存在验证工具'
            added = add_items(title, coding.get('check_entries'))
            if cli and 'check_entries' in available:
                return added
        return added or add_items('验证配置', coding.get('check_configs'))

    variants = [('; '.join(php_parts), None)]
    if candidate:
        value = '; '.join(php_parts + ['CLI ' + candidate])
        if entries:
            variants = [
                (value + '；验证用此 CLI；Composer 先确认 PHP 入口，再用此 CLI 启动，子脚本 PATH 优先其目录', candidate),
                (value + '；Composer 确认 PHP 入口后用此 CLI 启动；子脚本 PATH 优先其目录', candidate),
            ] + variants
        else:
            variants = [(value + '；验证用此 CLI', candidate)] + variants
    # 在同一预算内尝试完整提示、精简提示、仅版本；不让 CLI 提示挤掉验证入口。
    before_php = lines[:]
    best_php = None
    php_cli = None
    verification_added = False
    for value, cli in variants:
        lines[:] = before_php
        php_added = add('PHP', value)
        if cli and not php_added:
            continue
        php_cli = cli if php_added else None
        verification_added = add_verification(php_cli)
        if php_added and (best_php is None or len(render(lines)) < len(render(best_php[0]))):
            best_php = (lines[:], php_cli)
        if verification_added or not available or php_cli is None:
            break
    # 验证入口优先；空回退未提供验证信息时，恢复最短的成功 PHP 变体。
    if not php_added and not verification_added and best_php is not None:
        lines[:] = best_php[0]
        php_cli = best_php[1]
        php_added = True
    wp_root = _clean_path(coding.get('wordpress_root'))
    component = _clean_text(coding.get('wordpress_component'), 160)
    if wp_root and component:
        add('WordPress 子项目', component + '; 所属站点 ' + wp_root)
    add_items('源码目录', coding.get('source_dirs'))
    add_items('CLI 入口文件', coding.get('cli_entries'), limit=2)
    add_items('HTTP 入口文件', coding.get('web_entries'), limit=2)
    groups = (
        (('work_dir', '工作目录'),),
        (('serve_root', '服务目录'),),
        (('runtime', '运行时'), ('runtime_version', '版本'), ('runtime_path', '运行时路径')),
        (('manager', '管理器'), ('run_user', '运行用户')),
        (('start_target', '启动目标'), ('app_port', '应用端口')),
    )
    for group in groups:
        if php_added and group[0][0] == 'runtime':
            continue
        parts = []
        for key, title in group:
            value = config.get(key)
            if key in ('work_dir', 'serve_root') and value == root:
                continue
            if isinstance(value, int) and not isinstance(value, bool) and key == 'app_port':
                value = str(value) if 1 <= value <= 65535 else None
            value = _clean_text(value, 512)
            if value:
                parts.append('{}: {}'.format(title, value))
        if parts:
            line = '- ' + '; '.join(parts)
            if len(lines) - 1 < MAX_SNAPSHOT_ITEMS and len(render(lines + [line])) <= MAX_SNAPSHOT_CHARS:
                lines.append(line)
    return render(lines)


def build_coding_meta(project):
    """只返回当前仍需处理的文件保护提示。"""
    if not isinstance(project, dict):
        return None
    lines = []
    conflict = project.get("conflict")
    if isinstance(conflict, dict) and isinstance(conflict.get("path"), str):
        needs_reread = (conflict.get("conflict") is True
                        or conflict.get("need_read") is True)
        special = conflict.get("special_file") is True
        if needs_reread or special:
            action = "requires reread" if needs_reread else "requires review"
            if special:
                action += " (special file)"
            lines.append("Pending file safety: {} {}".format(
                conflict["path"], action))
    return "\n".join(lines) or None
