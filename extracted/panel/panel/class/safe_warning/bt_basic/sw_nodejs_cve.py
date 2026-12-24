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


_title = '检测Node.js 22.x、24.x、26.x安全版本'
_version = 1.0
_ps = (
    '检测 Node.js 是否存在CVE-2026-111497漏洞'
)
_level = 3
_date = '2026-10-24'
_ignore = os.path.exists(
    'data/warning/ignore/sw_nodejs_cve_2026_111497.pl'
)
_tips = [
    'Node.js 22.x 请升级至 22.23.4 或更高版本',
    'Node.js 24.x 请升级至 24.22.1 或更高版本',
    'Node.js 26.x 请升级至 26.12.1 或更高版本',
    '已停止维护的 Node.js 版本线无修复，请升级至受支持的 LTS 版本',
    '升级后重启 PM2、Node.js 项目及所有依赖该运行时的服务',
]
_help = ''
_remind = (
    'CVE-2026-111497 为 Brotli 解码器越界写入风险，可能导致远程代码执行。'
    '该问题位于 Node.js 运行时，不依赖普通 npm 的 brotli 包。'
    '同一服务器可能安装多个 Node.js 版本，应逐项检查并升级所有受影响运行时。'
)


FIXED_VERSIONS = {
    22: (22, 23, 4),
    24: (24, 22, 1),
    26: (26, 12, 1),
}
EOL_VERSION_LINES = (20, 21, 23, 25)
NODE_SCAN_ROOTS = (
    '/www/server/nodejs',
    '/root/.nvm',
    '/home',
    '/opt',
    '/usr/local/bin',
    '/usr/bin',
)


def _parse_node_version(output):
    match = re.search(r'(?:^|\s)v?(\d+)\.(\d+)\.(\d+)', output or '')
    if not match:
        return None
    return tuple(int(item) for item in match.groups())


def _classify_node_version(version):
    major = version[0]
    if major in FIXED_VERSIONS:
        fixed = FIXED_VERSIONS[major]
        if version >= fixed:
            return 'safe', fixed
        return 'vulnerable', fixed

    if major < 22 or major in EOL_VERSION_LINES:
        return 'eol', None

    return 'safe', None


def _get_node_binaries():
    current = public.ExecShell(
        'command -v node 2>/dev/null'
    )[0].strip()
    roots = [path for path in NODE_SCAN_ROOTS if os.path.exists(path)]

    found = [current] if current else []
    if roots:
        command = (
            "find {} -maxdepth 8 "
            "-path '*/node_modules' -prune -o "
            "-path '*/cache' -prune -o "
            "-path '*/.npm' -prune -o "
            "-type f -name node -print "
            '2>/dev/null'
        ).format(' '.join(shlex.quote(path) for path in roots))
        output = public.ExecShell(command)[0]
        found.extend(
            line.strip() for line in (output or '').splitlines()
            if line.strip()
        )

    unique = []
    seen = set()
    for path in found:
        if not path or not os.path.isfile(path):
            continue
        identity = os.path.realpath(path)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(path)
    return unique


def _probe_node_version(binary):
    output = public.ExecShell(
        '{} -v 2>/dev/null'.format(shlex.quote(binary))
    )[0]
    return _parse_node_version(output)


def _collect_runtime():
    runtimes = []
    unreadable = []

    for binary in _get_node_binaries():
        version = _probe_node_version(binary)
        if not version:
            unreadable.append(binary)
            continue
        runtimes.append({
            'path': binary,
            'version': version,
        })
    return {
        'runtimes': runtimes,
        'unreadable': unreadable,
    }


def _format_version(version):
    return '.'.join(str(item) for item in version)


def _build_check_result(runtimes, unreadable=None):
    unreadable = unreadable or []
    vulnerable = []
    eol = []
    safe = []

    for runtime in runtimes:
        version = runtime.get('version')
        if not version:
            unreadable.append(runtime.get('path', '未知路径'))
            continue
        status, fixed = _classify_node_version(version)
        item = {
            'path': runtime.get('path', '未知路径'),
            'version': version,
            'fixed': fixed,
        }
        if status == 'vulnerable':
            vulnerable.append(item)
        elif status == 'eol':
            eol.append(item)
        else:
            safe.append(item)

    problems = []
    if vulnerable:
        details = []
        for item in vulnerable[:5]:
            details.append(
                'v{}：{}（升级至 {}）'.format(
                    _format_version(item['version']),
                    item['path'],
                    _format_version(item['fixed']),
                )
            )
        if len(vulnerable) > 5:
            details.append(
                '另有 {} 个受影响运行时'.format(len(vulnerable) - 5)
            )
        problems.append(
            '受影响的 Node.js 运行时：{}'.format('；'.join(details))
        )

    if eol:
        details = [
            'v{}：{}'.format(
                _format_version(item['version']),
                item['path'],
            )
            for item in eol[:5]
        ]
        if len(eol) > 5:
            details.append('另有 {} 个 EOL 运行时'.format(len(eol) - 5))
        problems.append(
            '已停止维护的 Node.js 运行时：{}'.format('；'.join(details))
        )

    if problems:
        if unreadable:
            problems.append(
                '另有 {} 个 Node.js 版本无法识别'.format(len(unreadable))
            )
        return False, (
            '检测到 Node.js 高危漏洞风险。{}。'
            'CVE-2026-111497 可能导致远程代码执行，'
            '请升级后重启相关 Node.js 项目和 PM2 服务。'
        ).format('；'.join(problems))

    if not runtimes and not unreadable:
        return True, '未检测到 Node.js'

    if unreadable and not safe:
        return True, '发现 {} 个 Node.js 运行时，但无法识别版本'.format(
            len(unreadable)
        )

    return True, 'Node.js 运行时均已达到对应版本线的安全版本'


def check_run():
    '''
    检测 Node.js 受影响版本。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        runtime = _collect_runtime()
        return _build_check_result(
            runtime.get('runtimes') or [],
            runtime.get('unreadable') or [],
        )
    except Exception:
        return True, 'Node.js 漏洞检测异常，暂不判定风险'
