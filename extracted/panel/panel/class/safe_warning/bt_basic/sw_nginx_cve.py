# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------

import os
import re
import shlex

import public


_title = '检测Nginx CVE-2026-15176安全版本'
_version = 1.0
_ps = (
    '检测低版本 Nginx 中 alias 与 rewrite 组合使用导致的堆溢出风险'
)
_level = 3
_date = '2026-10-24'
_ignore = os.path.exists(
    'data/warning/ignore/sw_nginx_cve_2026_15176.pl'
)
_tips = [
    'Nginx stable 版本请升级至 1.30.6 或更高版本',
    'Nginx mainline 版本请升级至 1.31.7 或更高版本',
    '升级前备份 Nginx 配置，升级后执行 nginx -t 检查配置',
    '检查使用 alias 与 rewrite 组合的站点，确认升级后相关跳转和静态资源访问正常',
]
_help = ''
_remind = (
    'CVE-2026-15176 仅在 Nginx 版本低于对应修复线，'
    '且配置中同时使用 alias 与 rewrite 时判定为高风险。'
    '仅使用 root 的配置不在本规则的明确触发条件内。'
)


FIXED_STABLE_VERSION = (1, 30, 6)
FIXED_MAINLINE_VERSION = (1, 31, 7)
NGINX_BIN = '/www/server/nginx/sbin/nginx'


def _parse_nginx_version(output):
    match = re.search(
        r'(?:nginx|openresty)/(\d+(?:\.\d+){1,3})',
        output or '',
        re.I,
    )
    if not match:
        return None
    return _version_to_tuple(match.group(1))


def _version_to_tuple(version):
    parts = []
    for item in version.split('.'):
        try:
            parts.append(int(item))
        except Exception:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def _format_version(version):
    return '.'.join(str(item) for item in version[:3])


def _is_vulnerable_version(version):
    if not version:
        return False
    if version >= (1, 31, 0):
        return version < FIXED_MAINLINE_VERSION
    return version < FIXED_STABLE_VERSION


def _strip_nginx_comments(config):
    lines = []
    for line in (config or '').splitlines():
        lines.append(line.split('#', 1)[0])
    return '\n'.join(lines)


def _has_alias_rewrite_combination(config):
    clean_config = _strip_nginx_comments(config)
    has_alias = bool(re.search(
        r'(?mi)(?:^|[;{}])\s*alias\s+\S+',
        clean_config,
    ))
    has_rewrite = bool(re.search(
        r'(?mi)(?:^|[;{}])\s*rewrite\s+\S+',
        clean_config,
    ))
    return has_alias and has_rewrite


def _get_nginx_version():
    commands = []
    if os.path.exists(NGINX_BIN):
        commands.append('{} -v 2>&1'.format(shlex.quote(NGINX_BIN)))
    commands.append('nginx -v 2>&1')

    for command in commands:
        output = public.ExecShell(command)[0]
        version = _parse_nginx_version(output)
        if version:
            return version, _format_version(version)
    return None, ''


def _get_nginx_config():
    if not os.path.exists(NGINX_BIN):
        return ''
    return public.ExecShell(
        '{} -T 2>/dev/null'.format(shlex.quote(NGINX_BIN))
    )[0]


def _build_check_result(version, version_text, config):
    if not version:
        return True, '未检测到 Nginx 版本信息'

    if not _is_vulnerable_version(version):
        return True, '当前 Nginx 版本【{}】已包含安全修复'.format(
            version_text
        )

    if not _has_alias_rewrite_combination(config):
        return True, (
            '当前 Nginx 版本【{}】低于修复版本，'
            '但未检测到 alias 与 rewrite 同时使用，'
            '不在 CVE-2026-15176 的明确触发条件内'
        ).format(version_text)

    fixed_text = (
        '1.30.6+ 或 1.31.7+'
    )
    return False, (
        '当前 Nginx 版本【{}】低于安全版本，'
        '并检测到 alias 与 rewrite 同时使用，'
        '存在 CVE-2026-15176 堆溢出风险。'
        '请升级至 {}，升级后执行 nginx -t 检查配置。'
    ).format(version_text, fixed_text)


def check_run():
    '''
    检测 Nginx CVE-2026-15176。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        version, version_text = _get_nginx_version()
        if not version:
            return True, '未检测到 Nginx 版本信息'

        if not _is_vulnerable_version(version):
            return True, '当前 Nginx 版本【{}】已包含安全修复'.format(
                version_text
            )

        config = _get_nginx_config()
        return _build_check_result(version, version_text, config)
    except Exception:
        return True, 'Nginx CVE-2026-15176 检测异常，暂不判定风险'
