# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------

import os
import re

import public


_title = '检测Linux内核IPv4 TCP UAF安全版本'
_version = 1.0
_ps = (
    '检测是否存在CVE-2026-98432漏洞'
)
_level = 3
_date = '2026-10-31'
_ignore = os.path.exists('data/warning/ignore/sw_linux_tcp_uaf.pl')
_tips = [
    '优先升级到发行版提供的内核安全版本并重启服务器',
    '宝塔面板支持快速加固，可执行 bt 16 即可一键加固',
]
_help = ''
VULNERABILITY_DESCRIPTION = (
    '该漏洞位于 Linux 内核 IPv4 TCP 三次握手中请求套接字 IP 选项的移交与释放路径，'
    '攻击者只需对默认配置下已监听的 IPv4 TCP 端口发送带 IP 选项的连接请求，'
    '即可到达缺陷处理逻辑；但必须在微秒级时间窗口内赢得竞态，才能触发UAF，'
    '触发条件较为苛刻，需多次尝试。'
)
_remind = VULNERABILITY_DESCRIPTION


FIXED_VERSIONS = {
    (5, 10): (5, 10, 272),
    (5, 15): (5, 15, 223),
    (6, 1): (6, 1, 190),
    (6, 6): (6, 6, 159),
    (6, 12): (6, 12, 113),
    (6, 18): (6, 18, 56),
    (7, 2): (7, 2, 10),
}
EOL_BRANCHES = {
    (4, 4), (4, 9), (4, 14), (4, 19), (5, 4),
}


def _parse_kernel_version(release):
    match = re.search(r'(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?', release or '')
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def _format_version(version):
    return '.'.join(str(item) for item in version)


def _classify_kernel(version, release=''):
    if not version:
        return 'unknown'
    if version < (4, 4, 0):
        return 'old'
    if version >= (7, 3, 0):
        if re.search(r'(?<!\d)7\.3(?:\.\d+)?-rc[1-6](?!\d)', release, re.I):
            return 'vulnerable'
        return 'safe'

    branch = version[:2]
    if branch in FIXED_VERSIONS:
        if version >= FIXED_VERSIONS[branch]:
            return 'safe'
        return 'vulnerable'
    if branch in EOL_BRANCHES:
        return 'eol'
    return 'unknown'


def _read_sysctl(path):
    try:
        with open(path, 'r') as sysctl_file:
            return int(sysctl_file.read().strip())
    except Exception:
        return None


def _collect_runtime():
    release = public.ExecShell('uname -r 2>/dev/null')[0].strip()
    kernel_version = _parse_kernel_version(release)
    return {
        'release': release,
        'kernel_version': kernel_version,
        'kernel_state': _classify_kernel(kernel_version, release),
        'mptcp_enabled': _read_sysctl(
            '/proc/sys/net/mptcp/enabled'
        ),
    }


def _build_check_result(runtime):
    release = runtime.get('release') or '未知'
    version = runtime.get('kernel_version')
    state = runtime.get('kernel_state', 'unknown')
    mptcp_enabled = runtime.get('mptcp_enabled')

    if state == 'safe':
        return True, '当前内核【{}】已达到上游修复版本'.format(release)
    if state == 'old':
        return True, '当前内核【{}】早于漏洞引入版本'.format(release)
    if mptcp_enabled != 1:
        return True, (
            '当前内核【{}】存在版本风险，但 net.mptcp.enabled={}，'
            'MPTCP 未开启，不判定风险'
        ).format(release, mptcp_enabled)

    if state == 'vulnerable':
        branch = version[:2]
        fixed = FIXED_VERSIONS.get(branch)
        kernel_detail = '内核【{}】低于上游修复版本【{}】'.format(
            release,
            _format_version(fixed) if fixed else '对应发行版修复版',
        )
    elif state == 'eol':
        kernel_detail = '内核【{}】属于停止维护分支，需检查发行版回移补丁'.format(
            release
        )
    else:
        kernel_detail = '内核【{}】无法映射到维护分支，需检查发行版补丁'.format(
            release
        )

    risk_message = (
        '检测到 CVE-2026-98432 高风险内核环境：{}，\n{}'
    ).format(kernel_detail, VULNERABILITY_DESCRIPTION)

    return False, risk_message


def check_run():
    '''
    检测 Linux IPv4 TCP UAF 风险。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        return _build_check_result(_collect_runtime())
    except Exception:
        return True, 'Linux内核TCP漏洞检测异常，暂不判定风险'
