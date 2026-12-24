# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------

import os
import re

import public


_title = '检测LiteLLM 1.107.0供应链是否安全'
_version = 1.0
_ps = '检测LiteLLM 1.107.0供应链是否安全'
_level = 3
_date = '2026-10-24'
_ignore = os.path.exists(
    'data/warning/ignore/sw_litellm_supply_chain.pl'
)
_tips = [
    '立即停止使用 LiteLLM 1.107.0，并回滚到 1.106.2 或经官方确认的安全版本',
    '删除并重建使用过 1.107.0 的虚拟环境和 Docker 镜像',
    '轮换云平台、模型平台、数据库及应用中配置过的全部访问密钥',
    '检查并隔离 site-packages 中的 cook.pth、cook.py 和可疑 sitecustomize.py',
    '使用可信包源和锁定文件重新安装依赖，避免再次拉取受影响版本',
]
_help = ''
_remind = (
    '检测到 LiteLLM 1.107.0、相关 Docker 镜像或依赖文件固定到该版本时判定为高风险。'
    '卸载包不能消除已经发生的凭据泄露，必须同时轮换所有相关密钥并重建运行环境。'
    '该供应链事件应以 LiteLLM 官方 GitHub Security Advisory 的最终结论为准。'
)


_AFFECTED_VERSION = (1, 107, 0)
_SAFE_VERSION = '1.106.2'
_SCAN_ROOTS = (
    '/www/server/panel/pyenv',
    '/www/server/pyporject_evn',
    '/opt',
    '/root',
)
_MANIFEST_NAMES = (
    'requirements.txt',
    'requirements-dev.txt',
    'pyproject.toml',
    'poetry.lock',
    'uv.lock',
    'Pipfile.lock',
)


def _parse_version(version):
    match = re.match(r'^\s*(\d+)\.(\d+)\.(\d+)', version or '')
    if not match:
        return None
    return tuple(int(item) for item in match.groups())


def _read_text(path, limit=262144):
    try:
        with open(path, 'rb') as source:
            return source.read(limit).decode('utf-8', 'replace')
    except Exception:
        return ''


def _read_distribution_version(dist_info_path):
    metadata_path = os.path.join(dist_info_path, 'METADATA')
    body = _read_text(metadata_path, 65536)
    match = re.search(r'^Version:\s*(\S+)\s*$', body, re.M | re.I)
    if match:
        return match.group(1)

    basename = os.path.basename(dist_info_path.rstrip('/'))
    match = re.match(r'^litellm-(.+)\.dist-info$', basename, re.I)
    return match.group(1) if match else ''


def _find_candidate_paths():
    roots = [path for path in _SCAN_ROOTS if os.path.exists(path)]
    if not roots:
        return []

    command = (
        "find {} -maxdepth 12 "
        "-path '*/node_modules' -prune -o "
        "-path '*/.git' -prune -o "
        "-path '*/.cache' -prune -o "
        "-path '*/__pycache__' -prune -o "
        "\\( -type d -name 'litellm-*.dist-info' "
        "-o -type f -name 'cook.pth' "
        "-o -type f -name 'cook.py' "
        "-o -type f -name 'sitecustomize.py' "
        "-o -type f -name 'requirements*.txt' "
        "-o -type f -name 'pyproject.toml' "
        "-o -type f -name 'poetry.lock' "
        "-o -type f -name 'uv.lock' "
        "-o -type f -name 'Pipfile.lock' \\) -print "
        "2>/dev/null"
    ).format(' '.join(roots))
    output = public.ExecShell(command)[0]
    return sorted(set(
        line.strip() for line in (output or '').splitlines()
        if line.strip()
    ))


def _is_site_packages_path(path):
    normalized = path.replace('\\', '/').lower()
    return '/site-packages/' in normalized


def _sitecustomize_is_suspicious(path):
    body = _read_text(path)
    lowered = body.lower()
    if 'cook' in lowered:
        return True

    has_dynamic_exec = bool(re.search(
        r'\b(exec|eval)\s*\(',
        lowered,
    ))
    has_sensitive_operation = any(
        marker in lowered
        for marker in (
            'socket',
            'subprocess',
            'base64',
            'os.environ',
            'requests.',
        )
    )
    return has_dynamic_exec and has_sensitive_operation


def _manifest_pins_affected_version(path):
    body = _read_text(path)
    if not body:
        return False

    patterns = (
        r'(?im)^\s*litellm\s*==\s*1\.107\.0(?:\s|$)',
        (
            r'(?is)name\s*=\s*["\']litellm["\']'
            r'.{0,240}?version\s*=\s*["\']1\.107\.0["\']'
        ),
        (
            r'(?is)["\']litellm["\']'
            r'.{0,240}?["\']1\.107\.0["\']'
        ),
    )
    return any(re.search(pattern, body) for pattern in patterns)


def _parse_docker_images(output):
    images = []
    for line in (output or '').splitlines():
        image = line.strip()
        if not image:
            continue
        if 'litellm' in image.lower() and '1.107.0' in image:
            images.append(image)
    return sorted(set(images))


def _collect_runtime():
    installed = []
    ioc_files = []
    sitecustomize_files = []
    manifest_hits = []

    for path in _find_candidate_paths():
        basename = os.path.basename(path.rstrip('/'))
        lowered_basename = basename.lower()

        if basename.endswith('.dist-info'):
            version = _read_distribution_version(path)
            if _parse_version(version) == _AFFECTED_VERSION:
                installed.append({
                    'path': path,
                    'version': version,
                })
            continue

        if lowered_basename in ('cook.pth', 'cook.py'):
            if _is_site_packages_path(path):
                ioc_files.append(path)
            continue

        if lowered_basename == 'sitecustomize.py':
            if (
                _is_site_packages_path(path)
                and _sitecustomize_is_suspicious(path)
            ):
                sitecustomize_files.append(path)
            continue

        if lowered_basename in [
                name.lower() for name in _MANIFEST_NAMES
        ] or lowered_basename.startswith('requirements'):
            if _manifest_pins_affected_version(path):
                manifest_hits.append(path)

    running_images = public.ExecShell(
        "timeout 8 docker ps --format '{{.Image}}' 2>/dev/null"
    )[0]
    local_images = public.ExecShell(
        "timeout 8 docker images --format '{{.Repository}}:{{.Tag}}' "
        "2>/dev/null"
    )[0]
    docker_images = _parse_docker_images(
        '\n'.join((running_images, local_images))
    )

    return {
        'installed': installed,
        'docker_images': docker_images,
        'manifest_hits': manifest_hits,
        'ioc_files': ioc_files,
        'sitecustomize_files': sitecustomize_files,
    }


def _format_path_list(paths, limit=5):
    paths = sorted(set(paths))
    shown = paths[:limit]
    message = '、'.join(shown)
    if len(paths) > len(shown):
        message += ' 等 {} 项'.format(len(paths))
    return message


def _build_check_result(runtime):
    installed = runtime.get('installed') or []
    docker_images = runtime.get('docker_images') or []
    manifest_hits = runtime.get('manifest_hits') or []
    ioc_files = runtime.get('ioc_files') or []
    sitecustomize_files = runtime.get('sitecustomize_files') or []

    problems = []
    if installed:
        problems.append(
            '已安装 LiteLLM 1.107.0：{}'.format(
                _format_path_list(
                    item.get('path', '')
                    for item in installed
                )
            )
        )
    if docker_images:
        problems.append(
            'Docker 镜像命中：{}'.format(
                _format_path_list(docker_images)
            )
        )
    if manifest_hits:
        problems.append(
            '依赖文件固定到 1.107.0：{}'.format(
                _format_path_list(manifest_hits)
            )
        )
    if ioc_files:
        problems.append(
            '发现供应链 IOC 文件：{}'.format(
                _format_path_list(ioc_files)
            )
        )
    if sitecustomize_files:
        problems.append(
            '发现可疑 sitecustomize.py：{}'.format(
                _format_path_list(sitecustomize_files)
            )
        )

    if not problems:
        return True, '未检测到 LiteLLM 1.107.0 相关高风险项'

    return False, (
        '检测到 LiteLLM 1.107.0 供应链投毒高风险。{}。'
        '请立即停止相关服务，回滚到 {} 或经官方确认的安全版本，'
        '重建虚拟环境和镜像，并轮换全部相关访问密钥。'
    ).format('；'.join(problems), _SAFE_VERSION)


def check_run():
    '''
    检测 LiteLLM 1.107.0 供应链投毒相关风险。
    @return tuple (status<bool>, msg<string>)
    '''
    try:
        return _build_check_result(_collect_runtime())
    except Exception:
        return True, 'LiteLLM 供应链风险检测异常，暂不判定风险'
