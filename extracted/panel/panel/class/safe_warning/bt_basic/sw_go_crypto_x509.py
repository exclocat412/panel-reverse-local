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


_title = '检测Go crypto/x509证书信任安全版本'
_version = 1.1
_ps = '检测Go工具链是否存在CVE-2026-111943漏洞'
_level = 3
_date = '2026-10-26'
_ignore = os.path.exists('data/warning/ignore/sw_go_crypto_x509.pl')
_tips = [
    'Go 1.26.x 请升级至 1.26.10 或更高安全版本',
    'Go 1.27.0～1.27.2 请升级至 1.27.3 或更高安全版本',
    '升级 Go 工具链后必须使用新版本重新编译并部署相关程序',
    '更新操作系统和容器中的 CA 信任证书库，移除不再受信任的证书',
    '检查 HTTPS/TLS 证书验证日志，排查异常证书或可疑连接',
]
_help = ''
_remind = (
    '本规则仅检查当前服务器中可发现的 Go 工具链版本，'
    '已编译程序需要使用安全版本重新编译并部署。'
)


FIXED_VERSIONS = {
    (1, 26): (1, 26, 10),
    (1, 27): (1, 27, 3),
}
GO_TOOLCHAIN_PATHS = (
    '/usr/local/go/bin/go',
    '/usr/local/btgo/bin/go',
    '/usr/local/bin/go',
    '/usr/bin/go',
    '/bin/go',
    '/www/server/go/bin/go',
)


def _parse_go_version(output):
    matches = re.findall(
        r'(?<![A-Za-z0-9])go(\d+)\.(\d+)(?:\.(\d+))?',
        output or '',
        re.I,
    )
    if not matches:
        return None
    major, minor, patch = matches[-1]
    return (
        int(major),
        int(minor),
        int(patch or 0),
    )


def _format_version(version):
    return 'go{}.{}.{}'.format(*version)


def _classify_go_version(version):
    if not version:
        return 'unknown', None

    branch = version[:2]
    if branch in FIXED_VERSIONS:
        fixed = FIXED_VERSIONS[branch]
        if version >= fixed:
            return 'safe', fixed
        return 'vulnerable', fixed

    if version[0] == 1 and version[1] < 26:
        return 'eol', None

    return 'safe', None


def _find_go_toolchains():
    found = []
    current = public.ExecShell(
        'command -v go 2>/dev/null'
    )[0].strip()
    if current:
        found.append(current)
        goroot = public.ExecShell(
            '{} env GOROOT 2>/dev/null'.format(shlex.quote(current))
        )[0].strip()
        if goroot and os.path.isabs(goroot):
            found.append(os.path.join(goroot, 'bin', 'go'))

    found.extend(GO_TOOLCHAIN_PATHS)

    unique = []
    seen = set()
    for path in found:
        path = (path or '').strip()
        if not path or not os.path.isfile(path):
            continue
        identity = os.path.realpath(path)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(path)
    return unique


def _probe_go_toolchain(path):
    output = public.ExecShell(
        '{} version 2>/dev/null'.format(shlex.quote(path))
    )[0]
    return _parse_go_version(output)


def _collect_runtime():
    toolchains = []
    for path in _find_go_toolchains():
        version = _probe_go_toolchain(path)
        if version:
            toolchains.append({
                'path': path,
                'version': version,
            })
    return {'toolchains': toolchains}


def _build_check_result(toolchains=None):
    toolchains = toolchains or []
    vulnerabilities = []
    eol_toolchains = []

    for item in toolchains:
        status, fixed = _classify_go_version(item.get('version'))
        if status == 'vulnerable':
            vulnerabilities.append({
                'path': item.get('path', ''),
                'version': item['version'],
                'fixed': fixed,
            })
        elif status == 'eol':
            eol_toolchains.append(item)

    problems = []
    if vulnerabilities:
        details = [
            '{}：{}（升级至 {}）'.format(
                _format_version(item['version']),
                item['path'],
                _format_version(item['fixed']),
            )
            for item in vulnerabilities[:5]
        ]
        if len(vulnerabilities) > 5:
            details.append('另有 {} 个受影响工具链'.format(
                len(vulnerabilities) - 5
            ))
        problems.append('受影响的 Go 工具链：{}'.format('；'.join(details)))

    if eol_toolchains:
        details = [
            '{}：{}'.format(
                _format_version(item['version']),
                item.get('path', ''),
            )
            for item in eol_toolchains[:5]
        ]
        problems.append(
            '已停止维护的 Go 工具链：{}'.format('；'.join(details))
        )

    if problems:
        return False, (
            '检测到 Go CVE-2026-111943 / GO-2026-6809 风险。{}。'
            '请升级 Go 工具链，并使用安全版本重新编译部署程序。'
            '同时更新 CA 信任库并检查异常 TLS 证书验证日志。'
        ).format('；'.join(problems))

    if not toolchains:
        return True, '未检测到 Go 工具链'
    return True, '未检测到受影响的 Go 工具链'


def check_run():
    '''
    检测 Go crypto/x509 证书信任风险。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        runtime = _collect_runtime()
        return _build_check_result(runtime.get('toolchains') or [])
    except Exception:
        return True, 'Go crypto/x509 检测异常，暂不判定风险'
