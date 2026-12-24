# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------

import glob
import json
import os
import re
import shlex

import public


_title = '检测PHP CVE-2026-115560会话配置风险'
_version = 1.0
_ps = (
    '检测PHP CVE-2026-115560会话配置风险'
)
_level = 3
_date = '2026-10-30'
_ignore = os.path.exists(
    'data/warning/ignore/sw_php_cve_115560.pl'
)
_tips = [
    '在对应 PHP 的 php.ini 中设置 session.upload_progress.enabled = 0',
    '修改后重启对应 PHP-FPM 及所有 PHP 工作进程',
    '检查站点 .user.ini、PHP-FPM 池配置和运行时 ini_set 是否覆盖会话配置',
    '应用如果可以动态切换 session.serialize_handler，应优先升级 PHP 官方修复版本',
]
_help = ''
_remind = (
    'CVE-2026-115560 的触发条件较窄：'
    'session.serialize_handler 为 php_binary 或 php_serialize，'
    'session.upload_progress.enabled 开启，且应用可能切换为 php 处理器。'
    '关闭 session.upload_progress 是官方建议的配置加固措施，'
    '但不替代后续 PHP 版本修复。'
)


RISKY_SERIALIZE_HANDLERS = ('php_binary', 'php_serialize')
PHP_ROOT = '/www/server/php'


def _is_enabled(value):
    return str(value or '').strip().lower() in (
        '1', 'on', 'yes', 'true'
    )


def _probe_php_runtime(php_bin, php_ini):
    php_code = (
        'echo "BT_SESSION_STATE:" . json_encode(array('
        '"version" => PHP_VERSION,'
        '"handler" => ini_get("session.serialize_handler"),'
        '"upload" => ini_get("session.upload_progress.enabled")'
        ')) . ":BT_SESSION_STATE_END";'
    )
    command = '{} -c {} -d display_errors=0 -r {}'.format(
        shlex.quote(php_bin),
        shlex.quote(php_ini),
        shlex.quote(php_code),
    )
    output = public.ExecShell(command)[0]
    match = re.search(
        r'BT_SESSION_STATE:(.+?):BT_SESSION_STATE_END',
        output or '',
        re.S,
    )
    if not match:
        return None
    try:
        state = json.loads(match.group(1))
    except Exception:
        return None
    if not isinstance(state, dict):
        return None
    return state


def _get_php_runtimes():
    runtimes = []
    unreadable = []
    patterns = (
        os.path.join(PHP_ROOT, '*', 'bin', 'php'),
    )
    binaries = []
    for pattern in patterns:
        binaries.extend(glob.glob(pattern))

    for php_bin in sorted(set(binaries)):
        version_dir = os.path.basename(
            os.path.dirname(os.path.dirname(php_bin))
        )
        php_ini = os.path.join(
            os.path.dirname(os.path.dirname(php_bin)),
            'etc',
            'php.ini',
        )
        if not os.path.isfile(php_ini):
            unreadable.append(version_dir)
            continue
        state = _probe_php_runtime(php_bin, php_ini)
        if not state:
            unreadable.append(version_dir)
            continue
        runtimes.append({
            'version_dir': version_dir,
            'version': state.get('version') or version_dir,
            'handler': state.get('handler') or '',
            'upload': state.get('upload') or '',
            'php_bin': php_bin,
            'php_ini': php_ini,
        })
    return runtimes, unreadable


def _is_risky_config(handler, upload_progress):
    return (
        str(handler or '').strip().lower()
        in RISKY_SERIALIZE_HANDLERS
        and _is_enabled(upload_progress)
    )


def _build_check_result(runtimes=None, unreadable=None):
    runtimes = runtimes or []
    unreadable = unreadable or []
    risky = [
        item for item in runtimes
        if _is_risky_config(item.get('handler'), item.get('upload'))
    ]

    if risky:
        details = []
        for item in risky[:8]:
            details.append(
                'PHP {}（{}，serialize_handler={}，upload_progress=On）'.format(
                    item.get('version', '未知'),
                    item.get('version_dir', '未知'),
                    item.get('handler', '未知'),
                )
            )
        if len(risky) > 8:
            details.append('另有 {} 个PHP版本'.format(len(risky) - 8))
        message = (
            '检测到 CVE-2026-115560 的高危配置组合：{}。'
            '请关闭 session.upload_progress.enabled，'
            '并重启对应 PHP-FPM。应用是否在运行时切换处理器仍需核查。'
        ).format('；'.join(details))
        if unreadable:
            message += '；另有 {} 个PHP版本无法识别'.format(
                len(unreadable)
            )
        return False, message

    if not runtimes and not unreadable:
        return True, '未安装PHP'

    if unreadable and not runtimes:
        return True, '发现PHP版本 {}，但无法识别会话配置'.format(
            '、'.join(str(item) for item in unreadable)
        )

    message = '已安装PHP未发现 CVE-2026-115560 的危险会话配置组合'
    if unreadable:
        message += '；以下PHP版本无法识别：{}'.format(
            '、'.join(str(item) for item in unreadable)
        )
    return True, message


def _disable_upload_progress(php_ini):
    pattern = re.compile(
        r'(?mi)^[ \t]*session\.upload_progress\.enabled'
        r'[ \t]*=[ \t]*([^\r\n;]*)([ \t]*)(\r?\n|$)'
    )
    active_lines = pattern.findall(php_ini or '')
    changed = bool(active_lines)
    if changed:
        php_ini = pattern.sub(
            'session.upload_progress.enabled = 0\\3',
            php_ini,
        )
    else:
        if php_ini and not php_ini.endswith(('\n', '\r')):
            php_ini += '\n'
        php_ini += 'session.upload_progress.enabled = 0\n'
    return php_ini, changed


def check_run():
    '''
    检测 PHP CVE-2026-115560 风险配置。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        runtimes, unreadable = _get_php_runtimes()
        return _build_check_result(runtimes, unreadable)
    except Exception:
        return True, 'PHP会话配置检测异常，暂不判定风险'
