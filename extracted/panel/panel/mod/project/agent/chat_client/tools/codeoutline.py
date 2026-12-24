"""CodeOutline：只读的结构化代码导航。

只调用产品目录下已安装的固定版本 ast-grep outline：不下载、不安装、不写文件、
不缓存、不参与项目状态或文件保护。
"""

import os
import subprocess
import threading

from . import register_tool
from .base import _xml_response, require_absolute_path


# 固定版本与安装位置；升级需同步安装脚本里的版本号与哈希。
AST_GREP_VERSION = "0.45.3"
AST_GREP_DIR = "/var/lib/bt-ai-codeoutline"
AST_GREP_PATH = os.path.join(AST_GREP_DIR, "ast-grep")

OUTLINE_TIMEOUT = 15
# stdout 只保留此前缀；其余持续读取并丢弃，stderr 直接丢弃。
# 输出缓冲有界，同时保留进程最终退出状态和原有超时行为。
MAX_OUTPUT_BYTES = 64 * 1024

# 大纲用于定位，不需要长输出；超限即截断并提示缩小范围。
MAX_OUTLINE_CHARS = 6000

# 文件看细节，目录看模块地图。
FILE_VIEW = "expanded"
DIRECTORY_VIEW = "digest"

_FAILURE_TEXT = {
    "unavailable": "ast-grep is not available",
    "spawn": "ast-grep could not be started",
    "exit": "ast-grep exited with a non-zero status",
}

# 范围过大时的引导：目录还能缩小，单文件只能改为定向读取。
_DIRECTORY_HINT = (
    "\n\n... output truncated; narrow path to a subdirectory or a single file.")
_FILE_HINT = (
    "\n\n... output truncated; read the file in line ranges or use Grep to "
    "locate specific symbols.")


def _run_bounded(args, cwd=None):
    """限量保留 stdout，排空多余输出，并独立限制执行时间。"""
    output = bytearray()
    state = {"error": None}
    readers = []
    try:
        proc = subprocess.Popen(
            args, shell=False, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "spawn"

    def stop():
        try:
            proc.kill()
        except OSError:
            pass  # 进程可能已退出。

    def read_pipe():
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    return
                output.extend(chunk[:max(0, MAX_OUTPUT_BYTES - len(output))])
        except (OSError, ValueError):
            state["error"] = "spawn"
            stop()

    error = None
    try:
        reader = threading.Thread(target=read_pipe, daemon=True)
        reader.start()
        readers.append(reader)
        try:
            proc.wait(timeout=OUTLINE_TIMEOUT)
        except subprocess.TimeoutExpired:
            error = "timeout"
    except (OSError, subprocess.SubprocessError, RuntimeError):
        error = "spawn"
    finally:
        if proc.poll() is None:
            stop()
        proc.wait()
        for reader in readers:
            reader.join()
        proc.stdout.close()
    error = state["error"] or error
    if error:
        return None, error
    if proc.returncode != 0:
        return None, "exit"
    return bytes(output), None


def find_binary():
    """返回版本匹配的 ast-grep 路径；不可用时返回 None。

    供运行时判断 CodeOutline 是否就绪，不在工具执行路径上。
    """
    if not os.path.isfile(AST_GREP_PATH) or not os.access(AST_GREP_PATH, os.X_OK):
        return None
    raw, error = _run_bounded([AST_GREP_PATH, "--version"])
    output = (raw or b"").decode("utf-8", errors="replace").strip()
    if error or output != "ast-grep " + AST_GREP_VERSION:
        return None
    return AST_GREP_PATH


def _run_outline(binary, path, view):
    """对单个路径执行一次 outline；返回 ``(text, error)``。

    cwd 固定为二进制所在的产品目录，避免向上找到用户项目里的 ast-grep 配置。
    error 为 None 表示命令已成功执行（结果可能为空），否则是
    ``unavailable`` / ``timeout`` / ``spawn`` / ``exit``。
    """
    if not binary:
        return None, "unavailable"
    raw, error = _run_bounded(
        [binary, "outline", path,
         "--items", "structure", "--view", view,
         "--color", "never", "-j", "1"], cwd=AST_GREP_DIR)
    if error:
        return None, error
    text = raw.decode("utf-8", errors="replace")
    return text, None


def _error(reason):
    return _xml_response("CodeOutline", "error", reason)


def _truncate(text):
    """截断到行首，避免把一行符号从中间切开。"""
    cut = text.rfind("\n", 0, MAX_OUTLINE_CHARS)
    return text[:cut if cut > 0 else MAX_OUTLINE_CHARS]


# @register_tool(category="代码", name_cn="代码大纲", risk_level="low")
def CodeOutline(path) -> str:
    """
    在陌生项目中定位代码时使用；大文件中尚未确定目标函数、类或读取范围时，优先用 CodeOutline 定位，再用 Read 读取实现。
    文件返回符号层级、签名和行号；目录返回文件与主要符号清单。已知符号用 Grep，已知行范围用 Read。输出截断时缩小范围，失败或无结果时改用 Glob/Grep/Read。

    Args:
        path: 要查看的文件或目录的绝对路径。
    """
    try:
        target = require_absolute_path(path)
    except ValueError as error:
        return _error(str(error))
    if not os.path.exists(target):
        return _error("path does not exist: {}".format(target))

    binary = AST_GREP_PATH
    if not os.path.isfile(binary):
        return _error(_FAILURE_TEXT["unavailable"])

    is_file = os.path.isfile(target)
    text, error = _run_outline(
        binary, target, FILE_VIEW if is_file else DIRECTORY_VIEW)
    if error == "timeout":
        return _error(
            "ast-grep timed out; narrow path to a subdirectory or a single file")
    if error is not None:
        return _error(_FAILURE_TEXT.get(error, error))
    # 原生文本原样返回；只做最外层截断。
    text = text.strip()
    if len(text) > MAX_OUTLINE_CHARS:
        text = _truncate(text) + (_FILE_HINT if is_file else _DIRECTORY_HINT)
    return _xml_response("CodeOutline", "done", text)
