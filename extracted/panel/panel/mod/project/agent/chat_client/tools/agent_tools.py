import glob
import io
import os
import re
import shutil
import stat
import sys
from typing import List, Optional

from . import register_tool
from .base import DEFAULT_CWD, _xml_response, require_absolute_path, display_path
from .read import BINARY_EXTENSIONS, IMAGE_EXTENSIONS, ReadTool
from .search_runtime import SearchBudget, SearchRegex
from ..alpha_runtime.file_safety import guarded_delete, guarded_write

sys.path.insert(0, '/www/server/panel/class/')
sys.path.insert(0, '/www/server/panel/')


# --- Tools ---

GREP_MAX_FILE_BYTES = 8 * 1024 * 1024
GREP_MAX_LINE_CHARS = 16000
GREP_MAX_MATCHES = 100
SEARCH_IGNORE_DIRS = frozenset({'node_modules', 'vendor', 'dist', 'build'})


def _search_candidates(path, pattern, budget=None):
    """Match glob components, pruning directories before descending into them.

    Literal directory components opt into ignored directories. Only the supplied
    root may be a directory link; links encountered below it are never traversed.
    Components use fnmatch with glob's explicit-dot rule for hidden names.
    """
    budget = budget or SearchBudget()
    if os.altsep:
        pattern = pattern.replace(os.altsep, os.sep)
    parts = pattern.split(os.sep)
    if not parts[-1]:  # A trailing separator only matches directories, not files.
        return
    pending = [(path, 0)]

    def can_descend(directory, explicit=False):
        return (not os.path.islink(directory)
                and not getattr(os.path, 'isjunction', lambda p: False)(directory)
                and (explicit or os.path.normcase(os.path.basename(directory)) not in SEARCH_IGNORE_DIRS))

    while pending:
        budget.check(1)
        directory, index = pending.pop()
        if index == len(parts):
            yield directory
            continue
        part = parts[index]
        last = index == len(parts) - 1
        next_steps = []
        if part == '**':
            if not last:
                next_steps.append((directory, index + 1))  # ** also matches zero directories.
            with os.scandir(directory) as entries:
                for entry in entries:
                    budget.check(1)
                    if entry.name.startswith('.'):
                        continue
                    if entry.is_dir():
                        if can_descend(entry.path):
                            next_steps.append((entry.path, index))
                    elif last and entry.is_file():
                        next_steps.append((entry.path, len(parts)))
        else:
            explicit = not glob.has_magic(part)
            # glob.iglob swallows scandir errors; match individual names here so
            # inaccessible directories cannot be reported as an empty search.
            if explicit:
                candidates = [os.path.join(directory, part)]
            else:
                candidates = []
                with os.scandir(directory) as entries:
                    for entry in entries:
                        budget.check(1)
                        if entry.name.startswith('.') and not part.startswith('.'):
                            continue
                        if glob.fnmatch.fnmatch(entry.name, part):
                            candidates.append(entry.path)
            for candidate in candidates:
                budget.check(1)
                try:
                    mode = os.stat(candidate).st_mode
                except FileNotFoundError:
                    continue
                if last:
                    if stat.S_ISREG(mode):
                        next_steps.append((candidate, len(parts)))
                elif stat.S_ISDIR(mode) and can_descend(candidate, explicit):
                    next_steps.append((candidate, index + 1))
        pending.extend(reversed(next_steps))


def _validate_search_pattern(pattern):
    if (pattern.startswith(("/", "\\")) or os.path.isabs(pattern) or os.path.splitdrive(pattern)[0]
            or ".." in pattern.replace("\\", "/").split("/")):
        raise ValueError("Search pattern must be relative to path and contain no '..' segments")

def _validate_search_path(path, directory_only=False):
    resolved = os.path.realpath(os.path.abspath(path))
    if os.path.dirname(resolved) == resolved:
        raise ValueError("Search path must not be a filesystem root")
    if not os.path.exists(path):
        raise ValueError(f"Path not found: {path}")
    if not os.path.isdir(path) and (directory_only or not os.path.isfile(path)):
        raise ValueError(f"Invalid search path: {path}")


def _expand_include(pattern, budget=None):
    """Expand comma alternatives such as *.{ts,tsx}; keep other braces literal."""
    if budget is not None:
        budget.check(1)
    match = re.search(r"\{([^{}]*,[^{}]*)\}", pattern)
    if match is None:
        yield pattern
        return
    for choice in match.group(1).split(","):
        yield from _expand_include(pattern[:match.start()] + choice + pattern[match.end():], budget)


@register_tool(category="Agent", name_cn="Glob查找", risk_level="low")
def Glob(pattern: str, path: Optional[str] = None) -> str:
    """按文件名或路径找文件时使用；搜内容用 Grep。结果按修改时间倒序，最多 100 项。
    默认跳过隐藏项及 node_modules/vendor/dist/build，显式指定可搜索；不遍历子目录链接。
    Args:
        pattern: 相对 glob，如 **/*.js；禁止根路径和 .. 段，不支持 {a,b}。字面 [、?、* 写为 [[]、[?]、[*]。
        path: 搜索目录，默认 /www/wwwroot；禁止整盘根目录。
    """
    if not path:
        path = DEFAULT_CWD

    try:
        _validate_search_path(path, directory_only=True)
        _validate_search_pattern(pattern)

        budget = SearchBudget()
        files = _search_candidates(path, pattern, budget)

        # Filter only files and sort by mtime (descending)
        file_stats = []
        for f in files:
            budget.check()
            mtime = os.path.getmtime(f)
            file_stats.append((f, mtime))

        file_stats.sort(key=lambda x: x[1], reverse=True)

        limit = 100
        truncated = False
        total_files = len(file_stats)
        if total_files > limit:
            file_stats = file_stats[:limit]
            truncated = True

        output = [display_path(f[0]) for f in file_stats]

        if not output:
            return _xml_response("Glob", "done", "No files found")

        result = "\n".join(output)
        if truncated:
            result += f"\n\n(Results are truncated: showing first {limit} of {total_files} files. Consider using a more specific path or pattern.)"

        return _xml_response("Glob", "done", result)
    except Exception as e:
        return _xml_response("Glob", "error", str(e))


@register_tool(
    category="Agent", name_cn="Grep搜索", risk_level="low",
    parameter_constraints={
        "output_mode": {"enum": ["files_with_matches", "content"]},
        "head_limit": {"minimum": 1, "maximum": GREP_MAX_MATCHES},
    },
)
def Grep(pattern: str, include: Optional[str] = None, path: Optional[str] = None,
         output_mode: str = "files_with_matches", head_limit: int = 100, **kwargs) -> str:
    r"""
    搜索 UTF-8 文本（含 BOM），按修改时间倒序返回。找文件用默认模式；看匹配代码直接用 content，无需先查文件模式。
    按文件名找用 Glob；读实现用 Read。少量结果用 head_limit；content 单行最多展示 2000 字符。
    文件模式首次命中即转向下一文件，不验证余下内容。
    默认跳过隐藏项和 node_modules/vendor/dist/build，显式指定可搜索；不遍历子目录链接。
    跳过二进制、超过 8 MiB 的文件及超过 16000 字符的行；跳过、失败、提前停止均注明。
    Args:
        pattern: Python 正则；(?i) 忽略大小写，空串匹配每行。
        include: 文件模式，如 *.js、*.{ts,tsx}；无目录则递归匹配文件名，否则相对 path。禁止根路径和 .. 段。
        path: 搜索目录或单个文件，默认 /www/wwwroot；禁止整盘根目录。
        output_mode: files_with_matches：每个命中文件的路径；content：匹配代码及行号。
        head_limit: 全局返回上限；文件模式按文件计，content 按命中行计。
    """
    regex = None
    if not path:
        path = DEFAULT_CWD

    try:
        if output_mode not in ("files_with_matches", "content"):
            raise ValueError("output_mode must be files_with_matches or content")
        if (isinstance(head_limit, bool) or not isinstance(head_limit, int)
                or not 1 <= head_limit <= GREP_MAX_MATCHES):
            raise ValueError("head_limit must be an integer from 1 to {}".format(GREP_MAX_MATCHES))
        limit = head_limit
        files_only = output_mode == "files_with_matches"
        unit = "files" if files_only else "matches"
        _validate_search_path(path)
        if include:
            _validate_search_pattern(include)
        re.compile(pattern)  # Validate before starting traversal or a worker.
        budget = SearchBudget()
        regex = SearchRegex(pattern, budget)

        # 1. Find files
        files_to_search = []
        if os.path.isfile(path):
            files_to_search = [path]
        else:
            search_glob = include if include else "**/*"
            candidates = []
            for expanded in _expand_include(search_glob, budget):
                _validate_search_pattern(expanded)
                if not os.path.dirname(expanded):
                    expanded = os.path.join("**", expanded)
                candidates.extend(_search_candidates(path, expanded, budget))
            files_to_search = [f for f in dict.fromkeys(candidates) if os.path.isfile(f)]

        matches = []
        MAX_LINE_LENGTH = 2000
        failures = 0
        failure_examples = []
        skipped_binary = 0
        skipped_large = 0
        skipped_lines = 0
        searched = 0
        ranked_files = []
        for file_path in files_to_search:
            budget.check()
            try:
                ranked_files.append((os.path.getmtime(file_path), file_path))
            except OSError as exc:
                failures += 1
                if len(failure_examples) < 3:
                    failure_examples.append(f"{file_path}: {exc}")
        ranked_files.sort(key=lambda item: (-item[0], item[1]))

        for mtime, file_path in ranked_files:
            budget.check()
            try:
                reader = ReadTool(file_path)
                with reader._open_regular_file('rb') as raw:
                    if os.fstat(raw.fileno()).st_size > GREP_MAX_FILE_BYTES:
                        skipped_large += 1
                        continue
                    sample = raw.read(8192)
                    ext = os.path.splitext(file_path)[1].lower()
                    if (ext in BINARY_EXTENSIONS or ext in IMAGE_EXTENSIONS or ext == '.pdf'
                            or ReadTool._sniff_image_mime(sample)
                            or sample.startswith(b'%PDF-') or ReadTool._looks_binary_bytes(sample)):
                        skipped_binary += 1
                        continue
                    raw.seek(0)
                    f = io.TextIOWrapper(raw, encoding='utf-8-sig', errors='strict', newline=None)
                    consumed = 0
                    line_number = 0
                    while len(matches) <= limit:
                        budget.check()
                        line = f.readline(GREP_MAX_LINE_CHARS + 2)
                        if not line:
                            break
                        consumed += len(line)
                        line_number += 1
                        if consumed > GREP_MAX_FILE_BYTES:
                            skipped_large += 1
                            break
                        if len(line.rstrip('\n')) > GREP_MAX_LINE_CHARS:
                            skipped_lines += 1
                            while not line.endswith('\n') and consumed <= GREP_MAX_FILE_BYTES:
                                budget.check()
                                line = f.readline(GREP_MAX_LINE_CHARS + 2)
                                consumed += len(line)
                                if not line:
                                    break
                            if consumed > GREP_MAX_FILE_BYTES:
                                skipped_large += 1
                                break
                            continue
                        if regex.search(line):
                            if files_only:
                                matches.append({"path": file_path, "mtime": mtime})
                                break
                            matches.append({
                                "path": file_path,
                                "lineNum": line_number,
                                "lineText": line.rstrip()[:MAX_LINE_LENGTH] + ('...' if len(line.rstrip()) > MAX_LINE_LENGTH else ''),
                                "mtime": mtime
                            })
                    f.detach()
                    searched += 1
            except (OSError, ValueError) as exc:
                failures += 1
                if len(failure_examples) < 3:
                    reason = "Unsupported text encoding: expected UTF-8; convert the file explicitly before searching" if isinstance(exc, UnicodeDecodeError) else str(exc)
                    failure_examples.append(f"{display_path(file_path)}: {reason}")
            if len(matches) > limit:
                break

        # Sort by mtime desc
        matches.sort(key=lambda x: x["mtime"], reverse=True)

        truncated = len(matches) > limit
        final_matches = matches[:limit] if truncated else matches

        output_lines = ([f"Found at least {len(matches)} {unit} (showing first {limit})"] if truncated
                        else [f"Found {len(matches)} {unit}" if matches else "No matches found in searched text"])

        current_file = ""
        for match in final_matches:
            if files_only:
                output_lines.append(display_path(match["path"]))
                continue
            if current_file != match["path"]:
                if current_file != "":
                    output_lines.append("")
                current_file = match["path"]
                output_lines.append(f"{display_path(match['path'])}:")

            line_text = match["lineText"]
            if len(line_text) > MAX_LINE_LENGTH:
                line_text = line_text[:MAX_LINE_LENGTH] + "..."
            output_lines.append(f"  Line {match['lineNum']}: {line_text}")

        if truncated:
            output_lines.append("")
            output_lines.append(
                f"(Search stopped after finding more than {limit} {unit}; total unknown. Use a more specific path or pattern.)")

        if failures or skipped_binary or skipped_large or skipped_lines:
            output_lines.append(
                f"Search incomplete: {failures} file errors; skipped {skipped_binary} binary files, "
                f"{skipped_large} oversized/growing files, {skipped_lines} overlong lines.")
            output_lines.extend(failure_examples)

        return _xml_response("Grep", "error" if failures and not matches and not searched else "done", "\n".join(output_lines))

    except Exception as e:
        return _xml_response("Grep", "error", str(e))
    finally:
        if regex is not None:
            regex.close()


@register_tool(category="Agent", name_cn="列出目录", risk_level="low")
def LS(path: Optional[str] = None, ignore: Optional[List[str]] = None) -> str:
    """了解目录结构时使用；按文件名找用 Glob，搜内容用 Grep。
    展示目录及下一层内容，各子目录最多 100 项；截断后直接查看该子目录。
    默认忽略依赖、构建、缓存等目录，未列出不代表不存在。
    Args:
        path: 目录绝对路径；省略时使用当前工作区目录。
        ignore: 额外忽略的 glob 列表，匹配条目名称。
    """
    if not path:
        path = DEFAULT_CWD

    try:
        if not os.path.exists(path):
            return _xml_response("LS", "error", "Path not found")

        DEFAULT_IGNORE = [
            "node_modules", "__pycache__", ".git", "dist", "build", "target",
            "vendor", "bin", "obj", ".idea", ".vscode", ".zig-cache", "zig-out",
            "coverage", "tmp", "temp", ".cache", "logs",
            ".venv", "venv", "env"
        ]

        ignore_patterns = DEFAULT_IGNORE + (ignore if ignore else [])

        LIMIT = 100

        def should_ignore(name):
            return name in ignore_patterns or any(glob.fnmatch.fnmatch(name, p) for p in ignore_patterns)

        try:
            entries = os.listdir(path)
        except PermissionError:
            return _xml_response("LS", "error", f"Permission denied: {path}")

        dirs = []
        files = []
        for entry in entries:
            if should_ignore(entry):
                continue
            full_path = os.path.join(path, entry)
            if os.path.isdir(full_path):
                dirs.append(entry)
            else:
                files.append(entry)

        dirs.sort()
        files.sort()

        output_lines = [f"{path}/"]

        for d in dirs:
            subdir_path = os.path.join(path, d)
            output_lines.append(f"  {d}/")

            try:
                sub_entries = os.listdir(subdir_path)
            except PermissionError:
                continue

            sub_dirs = []
            sub_files = []
            for entry in sub_entries:
                if should_ignore(entry):
                    continue
                entry_path = os.path.join(subdir_path, entry)
                if os.path.isdir(entry_path):
                    sub_dirs.append(entry)
                else:
                    sub_files.append(entry)

            sub_dirs.sort()
            sub_files.sort()

            count = 0
            truncated = False
            for sub_d in sub_dirs:
                if count >= LIMIT:
                    truncated = True
                    break
                output_lines.append(f"    {sub_d}/")
                count += 1

            for sub_f in sub_files:
                if count >= LIMIT:
                    truncated = True
                    break
                output_lines.append(f"    {sub_f}")
                count += 1

            if truncated:
                output_lines.append(f"    ... (当前目录仅展示{LIMIT}条，若需要更多请再次使用LS工具查看该目录)")

        for f in files:
            output_lines.append(f"  {f}")

        result_content = "\n".join(output_lines)
        # 清理文件名中可能包含的代理字符（Windows上os.listdir可能产生）
        result_content = result_content.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
        return _xml_response("LS", "done", result_content)
    except Exception as e:
        return _xml_response("LS", "error", str(e))


@register_tool(category="Agent", name_cn="写入文件", risk_level="high", parallel_safe=False)
def Write(file_path: str, content: str) -> str:
    """新建或整体重写文件时使用，存在则完整覆盖；局部修改用 Edit。
    写入不创建目录，须先确认父目录存在；覆盖前必须 Read 当前版本，新建无需读取。
    Args:
        file_path: 文件的绝对路径。
        content: 完整 UTF-8 文本。
    """
    try:
        require_absolute_path(file_path, "file_path")
        parent = os.path.dirname(file_path)
        if not os.path.isdir(parent):
            return _xml_response(
                "Write", "error",
                "Parent directory does not exist: {0}. "
                "Write does not create directories.".format(parent))
        existed = os.path.exists(file_path)  # 写前状态，用于返回新建/覆盖
        guarded = guarded_write(file_path, content)
        if guarded is None:
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(content)
        if not os.path.isfile(file_path):
            raise OSError("written file is unavailable")
        verb = "Created" if not existed else "Overwritten"
        return _xml_response(
            "Write", "done",
            "{0} file: {1}".format(verb, file_path),
        )
    except Exception as e:
        return _xml_response("Write", "error", str(e))


def _is_fs_root(path: str) -> bool:
    """目标解析后是否为文件系统根；不存在或解析失败不算。"""
    absolute = os.path.abspath(path)
    if not os.path.exists(absolute):
        return False
    try:
        resolved = os.path.normcase(os.path.realpath(absolute))
    except OSError:
        return False
    _drive, tail = os.path.splitdrive(resolved)
    return tail.strip(os.sep + "/") == ""


@register_tool(category="Agent", name_cn="删除文件", risk_level="high", parallel_safe=False)
def DeleteFile(file_paths: List[str]) -> str:
    """删除文件或递归删除目录，不经过回收站。
    删除普通文件前必须 Read 各目标当前版本，可并行读取后批量删除；目录先用 LS 或 Glob 确认内容和范围。
    逐项执行并分别返回成功项与错误；失败不回滚已完成的删除。
    Args:
        file_paths: 非空的文件或目录绝对路径列表，禁止文件系统根目录。
    """
    if not file_paths:
        return _xml_response("DeleteFile", "error", "file_paths must not be empty.")
    try:
        # 先校验整批目标，避免列表中后出现相对路径或根路径时产生部分删除。
        for path in file_paths:
            require_absolute_path(path, "file_paths item")
            if _is_fs_root(path):
                raise ValueError(
                    "Refusing to delete the filesystem root: {0}.".format(path))
    except ValueError as e:
        return _xml_response("DeleteFile", "error", str(e))

    deleted = []
    errors = []
    for path in file_paths:
        try:
            guarded = guarded_delete(path)
            if guarded is True:
                pass
            elif os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            deleted.append(path)
        except Exception as e:
            errors.append(f"{path}: {str(e)}")

    result = "<file_changes>\nDeleted in this toolcall:\n<deleted_files>\n"
    for p in deleted:
        result += f"  - {p}\n"
    result += "</deleted_files>\n</file_changes>"

    if errors:
        result += f"\nErrors:\n" + "\n".join(errors)

    # 全成功或部分成功返回 done；一个都没删成（含全部被安全拒绝）返回 error，
    # 未读/过期等安全原因原样出现在 Errors 中，模型可直接据提示先 Read 再重试。
    return _xml_response("DeleteFile", "done" if deleted else "error", result)
