"""Protect 模式下普通项目文件的原子提交上下文。"""

import codecs
import contextvars
import hashlib
import os
import stat
import uuid


_ACTIVE_POLICY = contextvars.ContextVar("coding_file_safety", default=None)


class FileSafetyError(Exception):
    """目标在安全检查后发生变化，或无法保持文件语义。"""


def bind_file_safety(targets):
    return _ACTIVE_POLICY.set(targets if isinstance(targets, dict) else {})


def unbind_file_safety(token):
    _ACTIVE_POLICY.reset(token)


def _target_policy(path):
    policies = _ACTIVE_POLICY.get()
    if not isinstance(policies, dict):
        return None
    return policies.get(os.path.normcase(os.path.abspath(path)))


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _snapshot(path):
    absolute = os.path.abspath(path)
    try:
        info = os.lstat(absolute)
    except OSError:
        return {"exists": False, "special": False, "hash": None}
    special = stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
    return {
        "exists": True,
        "special": special,
        "hash": None if special else _hash_file(absolute),
        "mode": stat.S_IMODE(info.st_mode),
        "uid": getattr(info, "st_uid", None),
        "gid": getattr(info, "st_gid", None),
    }


def _assert_snapshot(path, expected):
    current = _snapshot(path)
    if not isinstance(expected, dict):
        raise FileSafetyError("缺少文件安全快照")
    if (current.get("exists") != expected.get("exists")
            or current.get("special") != expected.get("special")
            or current.get("hash") != expected.get("hash")
            or any(
                key in expected and current.get(key) != expected.get(key)
                for key in ("mode", "uid", "gid")
            )):
        raise FileSafetyError("文件在安全检查后发生变化，请重新读取后重试")
    return current


def _assert_observed(path, policy):
    """纵使上层遗漏 pre-block，也不允许覆盖/删除未读或已过期版本。"""
    expected = policy.get("observed")
    if policy.get("require_observed") and not isinstance(expected, dict):
        raise FileSafetyError("目标文件尚未读取，请读取后重试")
    if isinstance(expected, dict):
        _assert_snapshot(path, expected)


def _decode_utf8(raw):
    has_bom = raw.startswith(codecs.BOM_UTF8)
    payload = raw[len(codecs.BOM_UTF8):] if has_bom else raw
    try:
        return payload.decode("utf-8"), has_bom
    except UnicodeDecodeError:
        raise FileSafetyError("当前文件不是可安全保持的 UTF-8 文本")


def _newline_style(text):
    crlf = text.count("\r\n")
    remainder = text.replace("\r\n", "")
    lf = remainder.count("\n")
    cr = remainder.count("\r")
    styles = sum(bool(value) for value in (crlf, lf, cr))
    if styles > 1:
        raise FileSafetyError("当前文件包含混合换行，无法安全保持换行风格")
    if crlf:
        return "\r\n"
    if cr:
        return "\r"
    return "\n"


def _encode_text(content, newline, has_bom):
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if newline != "\n":
        normalized = normalized.replace("\n", newline)
    encoded = normalized.encode("utf-8")
    return codecs.BOM_UTF8 + encoded if has_bom else encoded


def _open_temp(directory):
    for _ in range(10):
        path = os.path.join(directory, ".agent-write-{}.tmp".format(uuid.uuid4().hex))
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            return fd, path
        except FileExistsError:
            continue
    raise FileSafetyError("无法创建同目录临时文件")


def _atomic_replace(path, content, expected):
    absolute = os.path.abspath(path)
    directory = os.path.dirname(absolute)
    if not os.path.isdir(directory):
        raise FileSafetyError("目标目录不存在")

    metadata = None
    newline = "\n"
    has_bom = False
    commit_expected = _assert_snapshot(absolute, expected)
    if expected.get("exists"):
        if commit_expected.get("special"):
            raise FileSafetyError("特殊文件不进入原子替换")
        with open(absolute, "rb") as handle:
            old_text, has_bom = _decode_utf8(handle.read())
        newline = _newline_style(old_text)
        metadata = {
            "mode": commit_expected["mode"],
            "uid": commit_expected.get("uid"),
            "gid": commit_expected.get("gid"),
        }

    payload = _encode_text(content, newline, has_bom)
    fd = None
    temp_path = None
    try:
        fd, temp_path = _open_temp(directory)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if metadata is not None:
            os.chmod(temp_path, metadata["mode"])
            if hasattr(os, "chown"):
                temp_info = os.stat(temp_path)
                uid = metadata["uid"]
                gid = metadata["gid"]
                if uid is not None and gid is not None and (
                        temp_info.st_uid != uid or temp_info.st_gid != gid):
                    os.chown(temp_path, uid, gid)
        _assert_snapshot(absolute, commit_expected)
        os.replace(temp_path, absolute)
        temp_path = None
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except FileSafetyError:
        raise
    except Exception as error:
        raise FileSafetyError(str(error))
    finally:
        if fd is not None:
            os.close(fd)
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def guarded_write(path, content):
    policy = _target_policy(path)
    if not isinstance(policy, dict) or policy.get("eligible") is not True:
        return None
    _assert_observed(path, policy)
    _atomic_replace(path, content, policy.get("before") or {})
    return True


def guarded_edit(path, transform):
    policy = _target_policy(path)
    if not isinstance(policy, dict) or policy.get("eligible") is not True:
        return None
    before = _snapshot(path)
    if not before.get("exists") or before.get("special"):
        raise FileSafetyError("普通文件安全编辑目标无效")
    with open(path, "rb") as handle:
        content, _has_bom = _decode_utf8(handle.read())
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    new_content = transform(content)
    _atomic_replace(path, new_content, before)
    return content, new_content


def guarded_delete(path):
    policy = _target_policy(path)
    if not isinstance(policy, dict) or policy.get("eligible") is not True:
        return None
    _assert_observed(path, policy)
    expected = policy.get("before") or {}
    _assert_snapshot(path, expected)
    os.remove(path)
    return True
